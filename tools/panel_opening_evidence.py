"""Post-call waveform evidence for one scheduled opening split by real speech endpoints."""

from hashlib import sha256

import soundfile as sf

from battery.audio.pcm import PCM, resample
from battery.grader.voice_evidence import active_ms
from tools.duplex_evidence_review import at, validate_segment
from tools.live_receipt_stages import bind_occurrence


def joined_opening(folder, plan, browser, speech, trace, audit):
    # The caller sends exactly one opening before it hears the first agent response.
    # No other caller WAV, affirmative, OTP or later clarification may use this rule.
    endpoints = speech["matches"]
    if (len(endpoints) < 2 or not browser["inputs"] or browser["inputs"][0]["source_id"] != "opening"
            or endpoints[0].get("source_id") == "opening"):
        return None
    sends = browser["inputs"]
    if len(sends) > 1 and not any(sends[0]["end_frame"] <= e["frame"] < sends[1]["start_frame"]
                                 for e in at(browser["events"], "assistant_played")):
        return None
    first_agent = min((e["t_ms"] for e in at(trace, "assistant_start")), default=float("inf"))
    before_reply = [e for e in at(trace, "caller_transcript", final=True) if e["t_ms"] < first_agent]
    count = len(before_reply)
    if count not in (2, 3) or len(endpoints) < count:
        return None
    parts = endpoints[:count]
    occurrences = list(range(1, count + 1))
    if ([e.get("source_occurrence") for e in before_reply] != occurrences or
            [p.get("source_occurrence") for p in parts] != occurrences):
        return None

    uplink, rate = sf.read(folder / "uplink.flac", dtype="int16")
    if rate != 16000 or uplink.ndim != 1:
        return None
    fragments = []
    previous_end = parts[0]["start_sample"]
    for part in parts:
        validate_segment(part, uplink)
        start, end = part["start_sample"], part["end_sample"]
        if not 0 <= start - previous_end <= rate // 2 or active_ms(uplink[previous_end:start], rate)["active_ms"]:
            return None
        previous_end = end
        bank, source, provider, bound = bind_occurrence(speech, part, trace, audit, uplink, rate)
        if not bound or bank.get("intent") != "other" or bank.get("proposal_id"):
            return None
        fragments.append({"source_occurrence": part["source_occurrence"], "start_sample": start, "end_sample": end,
                          "pcm_sha256": part["pcm_sha256"], "live_stt_segment_ids": provider,
                          "input_turn_id": source["input_turn_id"], "bank_caller_seq": bank["seq"],
                          "recognized_text": source["text"]})
    seqs = [f["bank_caller_seq"] for f in fragments]
    turns = [f["input_turn_id"] for f in fragments]
    if seqs != sorted(set(seqs)) or turns != sorted(set(turns)):
        return None

    from tools.receipt_browser_speech import compare_clip, fingerprint

    start, end = parts[0]["start_sample"], parts[-1]["end_sample"]
    templates = {}
    for meta in plan["caller_inputs"]:
        key = meta["source_id"]
        wav = (folder / "caller" / (key + ".wav")).read_bytes()
        if sha256(wav).hexdigest() != meta["source_sha256"]:
            raise ValueError("Caller template differs from the admitted WAV")
        templates[key] = fingerprint(resample(PCM.from_wav(wav), rate))
    pcm = PCM.from_samples(uplink[start:end], rate)
    selected, _ = compare_clip(pcm, templates)
    if selected != "opening":
        return None
    combined = {"start_sample": start, "end_sample": end, "pcm_sha256": sha256(pcm.data).hexdigest(),
                "source_id": "opening", "source_occurrence": occurrences[-1]}
    return combined, fragments
