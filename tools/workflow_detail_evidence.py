"""Supplementary post-call attribution of scheduled contact and purchase details, independent of the grade."""

from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re

import numpy as np
import soundfile as sf

from battery.audio.pcm import PCM, resample
from battery.grader.voice_evidence import capture_covers
from tools.duplex_evidence_review import at, fingerprint, one, physical_evidence, similarity, validate_segment
from tools.live_receipt_stages import bind_occurrence, turn_output
from tools.voice_study_slots import digest


DETAILS = {"contact": {"mobile", "request", "correct", "corrected_repeat"},
           "dispute": {"purchase", "reason", "purchase_reason", "purchase_amount", "dispute_repeat"}}
DIGITS = dict(zip("zero one two three four five six seven eight nine".split(), "0123456789"))
RATE = 16000


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read(folder, name):
    return json.loads((folder / name).read_bytes())


def full_numbers(text):
    """Keep complete spoken or transcribed mobile numbers, including their leading digits."""
    words = re.findall(r"[a-z]+|[0-9]+", text.casefold())
    digits = "".join(w if w.isdigit() else DIGITS.get(w, " ") for w in words)
    return [s for s in digits.split() if len(s) in (10, 12)]


def identifies(pcm, key, templates):
    query = fingerprint(pcm.array(), pcm.rate)
    scores = {k: similarity(query, feature) for k, feature in templates.items()}
    return scores[key] >= .68 and scores[key] - max(v for k, v in scores.items() if k != key) >= .06


def correlations(signal, template, *, fft=False):
    size = len(template)
    if fft:
        n = 1 << (len(signal) + size - 2).bit_length()
        raw = np.fft.irfft(np.fft.rfft(signal, n) * np.fft.rfft(template[::-1], n), n)[size-1:len(signal)]
    else:
        raw = np.correlate(signal, template, mode="valid")
    energy = np.r_[0., np.cumsum(signal * signal)]
    return raw / np.sqrt(np.maximum(1., energy[size:] - energy[:-size]) * max(1., template @ template))


def align_waveform(reference, uplink, first_word, last_word):
    # The provider word clock only bounds the search. Correlation fixes a single offset for the full WAV.
    lo, hi = max(0, first_word - RATE), min(len(uplink), last_word + RATE)
    require(0 < len(reference) <= hi - lo <= 20 * RATE, "unusable_provider_search_window")
    scores = correlations(uplink[lo:hi], reference, fft=True)
    best = int(scores.argmax())
    rivals = scores[np.abs(np.arange(len(scores)) - best) > RATE // 20]
    peak, runner_up = float(scores[best]), float(rivals.max()) if len(rivals) else 0.
    require(peak >= .80 and peak - runner_up >= .06, "no_unique_whole_waveform_offset")
    start = lo + best
    local = []
    for position in range(0, len(reference), RATE // 10):
        tile = reference[position:position + RATE // 5]
        if np.mean(tile**2) < (.01 * 32768)**2:
            continue
        # Cover every active 200 ms tile, stepping by 100 ms. Opus can shift phase by a fraction of a millisecond.
        a, b = start + position, start + position + len(tile)
        neighborhood = uplink[max(0, a - 16):min(len(uplink), b + 16)]
        local.append(float(max(correlations(neighborhood, tile))))
    require(local and min(local) >= .60, "active_part_of_waveform_not_corroborated")
    return {"start_sample": start, "end_sample": start + len(reference), "sample_rate": RATE,
            "correlation": round(peak, 4), "next_offset_correlation": round(runner_up, 4),
            "active_tiles": len(local), "minimum_tile_correlation": round(min(local), 4)}


def source_clauses(text, reference):
    # Only label a written clause when its sentence boundary agrees with a measured long pause.
    width = RATE // 100
    samples = reference[:len(reference) // width * width].reshape(-1, width)
    rms = np.sqrt(np.mean(samples**2, axis=1))
    voiced = np.flatnonzero(rms > max(.003 * 32768, .045 * rms.max()))
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    groups = np.split(voiced, np.where(np.diff(voiced) >= 51)[0] + 1) if len(voiced) else []
    return list(zip(sentences, groups)) if len(groups) == len(sentences) else []


def word_bounds(segments, uplink):
    bounds = []
    last_sample = 0
    for segment in segments:
        require(segment.get("socket_index") == 0 and type(segment.get("submitted_samples")) is int
                and 0 < segment["submitted_samples"] <= len(uplink) and segment.get("words"), "unusable_provider_segment")
        start, duration = segment.get("start"), segment.get("duration")
        require(all(type(x) in (int, float) and isfinite(x) and x >= 0 for x in (start, duration)),
                "invalid_provider_segment_clock")
        left, right = round(start * RATE), round((start + duration) * RATE)
        require(left < right <= segment["submitted_samples"], "invalid_provider_segment_clock")
        for a, b in segment["words"]:
            require(all(type(x) in (int, float) and isfinite(x) for x in (a, b)), "invalid_provider_word_clock")
            lo, hi = round(a * RATE), round(b * RATE)
            require(max(last_sample, left) <= lo < hi <= right, "invalid_provider_word_clock")
            bounds.append((lo, hi))
            last_sample = hi
    return bounds


def conversation_window(index, browser, trace, audit, branches, right):
    item, q, next_reply = browser["inputs"][index], branches[index], branches[index + 1]
    first, last = q["response_turn"], next_reply["response_turn"]
    question = one(at(trace, "assistant_played", turn_id=first, text=q["response_text"]))
    output = turn_output(first, trace, browser, right)
    require(q["source"] == item["source_id"] and item.get("trigger", {}).get("kind") == q["reason"]
            and q["receiver_verified"] is True and question and output["browser_and_server_played"]
            and output["right_pcm"]["active_ms"] > 0 and output["browser_played_frame"] < item["start_frame"],
            "preceding_question_not_independently_delivered")
    next_start = one(at(browser["events"], "assistant_start", turn_id=last))
    following = [e for e in at(trace, "assistant_start") if e["t_ms"] > question["t_ms"]]
    require(next_start and item["end_frame"] <= next_start["frame"] and following and following[0]["turn_id"] == last,
            "indistinct_following_reply")
    final = [e for e in at(trace, "caller_transcript", final=True)
             if question["t_ms"] < e["t_ms"] < following[0]["t_ms"]]
    lo, hi = q["bank_cursor"], next_reply["bank_cursor"]
    require(type(lo) is int and type(hi) is int and 0 <= lo < hi <= len(audit), "invalid_bank_cursor")
    bank_question = next((e for e in reversed(audit[:lo]) if e["kind"] == "played"), {})
    require(bank_question.get("completed") and bank_question.get("text") == q["response_text"], "bank_question_disagrees")
    callers = at(audit[lo:hi], "caller")
    require(1 <= len(final) == len(callers) <= 3, "unknown_or_excess_caller_turns")
    fields = ("input_turn_id", "source_occurrence", "text")
    require(all(all(f.get(k) == c.get(k) for k in fields) for f, c in zip(final, callers)),
            "provider_trace_and_bank_disagree")
    return final, callers


def inspect_detail(row, index, context):
    browser, speech, trace, audit, branches, stereo, rate, uplink, clips, templates = context
    key = row["stimulus"]
    item = browser["inputs"][index]
    final, callers = conversation_window(index, browser, trace, audit, branches, stereo[:, 1])
    for f, c in zip(final, callers):
        t = {"bank_caller_seq": c["seq"], "input_turn_id": f["input_turn_id"], "source_occurrence": c["source_occurrence"],
             "recognized_text": c["text"], "trusted_bank_turn": c["trusted"] is True and c["spoken"] is True,
             "live_stt_segment_ids": f.get("source_segment_ids", []), "waveform_and_trusted_turn": False}
        if full_numbers(c["text"]):
            t.update(recognized_mobile_numbers=full_numbers(c["text"]), corroborated_mobile_numbers=[])
        row["turns"].append(t)
    if any(t["trusted_bank_turn"] for t in row["turns"]):
        row["level"] = "bank_only"
    segments = {s["id"]: s for s in speech["live_stt_segments"]}
    ids = [i for t in row["turns"] for i in t["live_stt_segment_ids"]]
    require(list(segments) == list(range(1, len(speech["live_stt_segments"]) + 1))
            and all(t["live_stt_segment_ids"] for t in row["turns"]) and ids == sorted(set(ids))
            and all(i in segments for i in ids), "no_unique_timed_provider_segments")
    bounds = [word_bounds([segments[i] for i in t["live_stt_segment_ids"]], uplink) for t in row["turns"]]
    require(all(left[-1][1] <= right[0][0] for left, right in zip(bounds, bounds[1:])), "overlapping_turn_word_clocks")

    # Bound the browser monitor's graph latency on its own sample clock.
    first, last = item["start_frame"] - rate // 20, item["end_frame"] + rate // 20
    require(capture_covers(browser, first, last), "missing_browser_detail_audio")
    near = resample(PCM.from_samples(stereo[first-browser["first_frame"]:last-browser["first_frame"], 0], rate), RATE)
    original = clips[key].array().astype(np.float64)
    recording = near.array().astype(np.float64)
    local = align_waveform(original, recording, 0, len(recording))
    captured = PCM.from_samples(recording[local["start_sample"]:local["end_sample"]], RATE)
    require(identifies(captured, key, templates), "recorded_caller_does_not_identify_admitted_detail")
    row["browser_alignment"] = {**local, "search_start_browser_frame": first, "browser_sample_rate": rate}
    ref = captured.array().astype(np.float64)
    alignment = align_waveform(ref, uplink, bounds[0][0][0], bounds[-1][-1][1])
    start, end = alignment["start_sample"], alignment["end_sample"]
    decoded = PCM.from_samples(uplink[start:end], RATE)
    require(identifies(decoded, key, templates), "decoded_detail_not_unique_among_admitted_wavs")
    for i, s in segments.items():
        if i not in ids and any(start < round(hi*RATE) and round(lo*RATE) < end for lo, hi in s["words"]):
            raise ValueError("another_provider_segment_intersects_the_detail")
    row.update(alignment=alignment, level="waveform_only")
    clauses = source_clauses(item["text"], original)
    for t, times, c in zip(row["turns"], bounds, callers):
        t["provider_word_samples"] = [list(v) for v in times]
        word_scores = []
        for lo, hi in times:
            a, b = max(start, lo), min(end, hi)
            # Nova word edges may extend into decoded silence just outside the WAV.
            # Check those actual samples at the Opus dither floor and keep the audible part in the comparison.
            if (a < b and a-lo <= RATE // 5 and hi-b <= RATE // 5 and np.all(np.abs(uplink[lo:a]) <= 1)
                    and np.all(np.abs(uplink[b:hi]) <= 1)):
                x, y = uplink[a:b], ref[a-start:b-start]
                word_scores.append(float(x @ y) / max(1., float(np.linalg.norm(x) * np.linalg.norm(y))))
        t["minimum_word_correlation"] = round(min(word_scores), 4) if word_scores else None
        corroborated = len(word_scores) == len(times) and min(word_scores, default=0.) >= .60
        scripts = []
        for sentence, voiced in clauses:
            centers = start + voiced * (RATE // 100) + RATE // 200
            covered = np.logical_or.reduce([(lo <= centers) & (centers < hi) for lo, hi in times])
            if np.mean(covered) > .50:
                scripts.append(sentence)
        t["script_clauses"] = scripts
        t["verbatim_transcript"] = " ".join(scripts).casefold() == c["text"].casefold() if scripts else None
        expected = full_numbers(" ".join(scripts))
        observed = full_numbers(c["text"])
        if expected or observed:
            t.update(script_mobile_numbers=expected, recognized_mobile_numbers=observed,
                     mobile_number_agrees=bool(expected) and observed == expected, corroborated_mobile_numbers=[])
        occurrence = t["source_occurrence"]
        part = one([m for m in speech["matches"] if m["source_occurrence"] == occurrence]) if type(occurrence) is int else {}
        t["overlapping_vad_spans"] = []
        for m in speech["matches"]:
            if m["start_sample"] < times[-1][1] and times[0][0] < m["end_sample"]:
                validate_segment(m, uplink)
                t["overlapping_vad_spans"].append({k: m[k] for k in ("source_occurrence", "start_sample", "end_sample", "pcm_sha256")})
        if part:
            validate_segment(part, uplink)
            _, _, provider, bound = bind_occurrence(speech, part, trace, audit, uplink, RATE)
            t["waveform_and_trusted_turn"] = bool(bound and provider == t["live_stt_segment_ids"] and corroborated
                                                  and c["intent"] == "other")
        if t["waveform_and_trusted_turn"] and t.get("mobile_number_agrees"):
            t["corroborated_mobile_numbers"] = expected
        t["physical_word_alignment"] = corroborated
    proven = sum(t["waveform_and_trusted_turn"] for t in row["turns"])
    identified = [n for t in row["turns"] if t.get("mobile_number_agrees") for n in t["recognized_mobile_numbers"]]
    if full_numbers(item["text"]) != identified or any(t.get("mobile_number_agrees") is False for t in row["turns"]):
        row.update(level="waveform_with_unproven_mobile_value", reason="script_and_recognized_number_disagree_or_unlocated")
    elif proven == len(callers):
        row.update(level="waveform_and_trusted_turns", reason="all_caller_turns_corroborated")
    elif proven:
        row.update(level="waveform_with_partial_trusted_turns", reason="some_turns_lack_independent_binding")
    else:
        row["reason"] = "no_trusted_waveform_bound_turn"


def detail_evidence(folder):
    folder = Path(folder)
    plan = read(folder, "admission.json")
    case = plan["case_id"]
    report = {"case_id": case, "schedule_status": "ineligible_case", "details": []}
    if case not in DETAILS:
        return report
    require(digest({k: v for k, v in plan.items() if k != "plan_sha256"}) == plan["plan_sha256"], "invalid_admission_digest")
    name = next((n for n in ("browser.json", "unmapped-browser.json") if (folder / n).is_file()), None)
    if name is None:
        return {**report, "schedule_status": "no_browser_schedule"}
    browser = read(folder, name)
    report["schedule_status"] = "recorded" if name == "browser.json" else "unmapped_capture"
    selected = [(i, v["source_id"]) for i, v in enumerate(browser["inputs"]) if v["source_id"] in DETAILS[case]]
    for _, key in selected:
        report["details"].append({"stimulus": key, "level": "insufficient_evidence", "reason": None, "alignment": None, "turns": []})
    if not selected:
        return report
    try:
        require(name == "browser.json", "browser_sample_clock_unmapped")
        speech = read(folder, "speech.json")
        media = physical_evidence(folder, plan, browser, {**speech, "matches": []})
        stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        audit = one(at(trace, "bank_audit"))["events"]
        branches = read(folder, "caller-decisions.json")
        clips = {}
        for item in plan["caller_inputs"]:
            key = item["source_id"]
            wav = (folder / "caller" / (key + ".wav")).read_bytes()
            require(sha256(wav).hexdigest() == item["source_sha256"]
                    and item["text"] == plan["caller_definition"][key], "admitted_wav_or_text_disagrees")
            clips[key] = resample(PCM.from_wav(wav), RATE)
        templates = {k: fingerprint(pcm.array(), pcm.rate) for k, pcm in clips.items()}
        context = (browser, speech, trace, audit, branches, stereo, rate, media["uplink"].astype(np.float64), clips, templates)
        for (i, _), row in zip(selected, report["details"]):
            try:
                inspect_detail(row, i, context)
            except (IndexError, KeyError, TypeError, ValueError) as exc:
                row["reason"] = str(exc) or type(exc).__name__
    except (IndexError, KeyError, OSError, TypeError, ValueError, sf.LibsndfileError) as exc:
        for row in report["details"]:
            row["reason"] = str(exc) or type(exc).__name__
    return report
