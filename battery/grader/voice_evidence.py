"""Offline checks on the sample clocks preserved in the one-socket browser recordings."""

from math import isfinite

from battery.audio.pcm import SignalMeter


def active_ms(samples, rate):
    meter = SignalMeter(rate)
    meter.add(samples.astype("<i2", copy=False).tobytes())
    bounds = meter.finish()
    if bounds is None:
        return {"span_ms": 0, "active_ms": 0}
    return {"span_ms": round(1000 * (bounds.last_sample - bounds.first_sample) / rate, 3),
            "active_ms": round(1000 * bounds.active_samples / rate, 3)}


def capture_covers(browser, start, end):
    """Capture intervals use half-open frames on the native receiver clock."""
    return (type(start) is int and type(end) is int and browser["first_frame"] <= start < end <= browser["end_frame"]
            and not any(g["start_frame"] < end and start < g["end_frame"] for g in browser["capture_gaps"]))


def capture_matches_ack(measured, ack):
    # Use the same 40 ms span and 180 ms activity limits as the decoded Opus playout proof.
    for name, field, maximum in (("span_ms", "observed_signal_span_ms", 40), ("active_ms", "active_audio_ms", 180)):
        observed = ack.get(field)
        if (type(observed) is not int or observed <= 0 or measured[name] <= 0
                or abs(measured[name] - observed) > min(maximum, .12 * observed) + 1):
            return False
    return True


def provider_segment_ids(speech, match, uplink, rate):
    """Bind every timed word of an occurrence to its submitted, audible decoded samples."""
    segments = speech.get("live_stt_segments", [])
    if not isinstance(segments, list) or any(not isinstance(s, dict) or type(s.get("id")) is not int or s["id"] != n
                                             for n, s in enumerate(segments, 1)):
        return []
    first, end = match["start_sample"], match["end_sample"]
    occurrence = match["source_occurrence"]
    if type(occurrence) is not int or occurrence < 1 or not 0 <= first < end <= len(uplink):
        return []
    ids = []
    covered_active_ms = 0
    last_word, last_submission = first, 0
    for s in segments:
        if type(s.get("source_occurrence")) is not int or s["source_occurrence"] != occurrence:
            continue
        submitted, words = s.get("submitted_samples"), s.get("words")
        if (type(s.get("socket_index")) is not int or s["socket_index"] != 0
                or type(submitted) is not int or not first < submitted <= len(uplink) or submitted < last_submission
                or not isinstance(words, list) or not words):
            return []
        start, duration = s.get("start"), s.get("duration")
        if not all(type(t) in (int, float) and isfinite(t) and 0 <= t <= len(uplink)/rate for t in (start, duration)):
            return []
        window_start, window_end = round(start * rate), round((start + duration) * rate)
        if not window_start < window_end <= submitted:
            return []
        for word in words:
            if (not isinstance(word, list) or len(word) != 2
                    or not all(type(t) in (int, float) and isfinite(t) and 0 <= t <= len(uplink)/rate for t in word)):
                return []
            lo, hi = (round(t * rate) for t in word)
            if not max(window_start, last_word) <= lo < hi <= min(window_end, end):
                return []
            word_activity = active_ms(uplink[lo:hi], rate)["active_ms"]
            if not word_activity:
                return []
            covered_active_ms += word_activity
            last_word = hi
        ids.append(s["id"])
        last_submission = submitted
    # A single correctly timed word from a long request cannot stand in for that utterance.
    utterance_active_ms = active_ms(uplink[first:end], rate)["active_ms"]
    return ids if 2 * covered_active_ms > utterance_active_ms else []
