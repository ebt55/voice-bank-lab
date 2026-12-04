"""Offline acoustic localization for a scheduled C029 affirmative. The output carries no bank authority."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import numpy as np
import soundfile as sf

from battery.audio.conditions import Condition, apply_condition
from battery.audio.pcm import PCM, resample, telephone_codec
from battery.grader.voice_evidence import capture_covers
from tools.branching_voice_panel import ROOT, noise
from tools.duplex_evidence_review import at, one, physical_evidence, validate_segment
from tools.voice_study_slots import digest
from tools.workflow_detail_evidence import RATE, correlations, read, require


CLEAN_WAV = ROOT / "docs/evidence/sitting1/affirmative-14-clean.wav"
# Both captured revisions used this ordinary Silero profile for a first reply.
ARCHIVED_VAD_SOURCES = {
    "agent/voice/core.py": "67884220e639859ecae846b1f404f9002c1a22f6df84fdd65d3881d37f366a02",
    "agent/voice/confirmation_vad.py": "d0b75e1c1f52e24704d2974b41ba687b22014d3ba95c32afb06ae58a51d13606",
}


def correlation(a, b):
    return float(a @ b) / max(1., float(np.linalg.norm(a) * np.linalg.norm(b)))


def speech_components(measured, voice, background):
    def partial(x, s, n):
        # Project out the same noise reference independently from both observations.
        energy = max(1., float(n @ n))
        x = x - n * float(x @ n) / energy
        s = s - n * float(s @ n) / energy
        return round(correlation(x, s), 4)

    halves = [slice(0, len(voice)//2), slice(len(voice)//2, None)]
    whole = partial(measured, voice, background)
    separate = [partial(measured[h], voice[h], background[h]) for h in halves]
    return {"speech_correlation": round(correlation(measured, voice), 4),
            "noise_correlation": round(correlation(measured, background), 4) if background.any() else None,
            "speech_correlation_after_removing_noise": whole, "half_correlations_after_removing_noise": separate,
            "speech_component_observed": whole >= .80 and min(separate) >= .70}


def references(item, admitted):
    data = CLEAN_WAV.read_bytes()
    require(sha256(data).hexdigest() == item["clean_source_sha256"], "unknown underlying affirmative")
    clean = PCM.from_wav(data)
    require(clean.rate == RATE, "invalid clean sample rate")
    if item["signal"]["condition"] == "clean":
        require(admitted == data, "clean affirmative bytes disagree")
        voice = clean.array().astype(np.float64)
        return voice, np.zeros_like(voice)
    require(item["signal"]["condition"] == Condition.NOISE_CODEC, "unsupported comparison condition")
    seed = item["signal"]["noise"]["seed"]
    restored = apply_condition(clean, Condition.NOISE_CODEC, seed=seed, noise_source=noise())
    require(restored.pcm.wav() == admitted and restored.evidence["noise"]["source_wav_sha256"] ==
            item["signal"]["noise"]["source_wav_sha256"], "the assigned noise and codec transform cannot be reproduced")
    mixture = apply_condition(clean, Condition.NOISE, seed=seed, noise_source=noise())
    signal = PCM.from_samples(clean.array().astype(np.float64) * mixture.evidence["noise"]["common_gain"], RATE)
    background = PCM.from_samples(mixture.pcm.array().astype(np.float64) - signal.array(), RATE)
    return (telephone_codec(signal).array().astype(np.float64), telephone_codec(background).array().astype(np.float64))


def peak(signal, reference):
    require(len(signal) >= len(reference) > 0, "waveform search range incomplete")
    scores = correlations(signal, reference, fft=True)
    at_sample = int(scores.argmax())
    rivals = scores[np.abs(np.arange(len(scores)) - at_sample) > RATE // 20]
    best, rival = float(scores[at_sample]), float(rivals.max()) if len(rivals) else 0.
    return at_sample, {"correlation": round(best, 4), "next_offset_correlation": round(rival, 4),
                       "unique_match": best >= .80 and best - rival >= .06}


def browser_clip(folder, item, browser, stereo, rate):
    wav = (folder / "caller" / (item["source_id"] + ".wav")).read_bytes()
    require(sha256(wav).hexdigest() == item["source_sha256"], "caller WAV differs from admission")
    first, end = item["start_frame"] - rate // 20, item["end_frame"] + rate // 20
    require(capture_covers(browser, first, end), "browser recording has a gap in the caller audio")
    samples = stereo[first-browser["first_frame"]:end-browser["first_frame"], 0]
    recorded = resample(PCM.from_samples(samples, rate), RATE).array().astype(np.float64)
    reference = resample(PCM.from_wav(wav), RATE).array().astype(np.float64)
    lag, score = peak(recorded, reference)
    require(score["unique_match"], "caller waveform not uniquely identified on the captured browser input")
    return wav, recorded[lag:lag+len(reference)], round(first * RATE/rate + lag), score


def vad_replay(pcm, start, end, matches):
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams, VADState

    # Reconstruct the acquired code path at the two hashes above. Its optional
    # short-withdrawal profile was inactive until after the first reply's endpoint.
    detector = SileroVADAnalyzer(sample_rate=RATE, params=VADParams(start_secs=.30, stop_secs=.70,
                                                                    confidence=.70, min_volume=.60))
    detector.set_sample_rate(RATE)
    width = RATE // 50
    previous, first, lo = VADState.QUIET, len(pcm) % width or width, 0
    starts, stops = [], []
    try:
        # This is the same CPU routine analyze_audio dispatches on its executor.
        for hi in range(first, min(len(pcm), end + 2 * RATE) + 1, width):
            state = detector._run_analyzer(pcm[lo:hi].astype("<i2").tobytes())
            lo = hi
            if state != previous and state in (VADState.SPEAKING, VADState.QUIET):
                (starts if state == VADState.SPEAKING else stops).append(hi)
                previous = state
    finally:
        detector._executor.shutdown(wait=True)
    original = [m["end_sample"] for m in matches if m["end_sample"] < start]
    reproduced = [s for s in stops if s < start]
    require(original and original == reproduced and len([s for s in starts if s < start]) == len(original),
            "preceding VAD endpoint samples do not reproduce")
    return {"parameters": detector.params.model_dump(), "initial_frame_samples": first,
            "all_preceding_stop_samples": reproduced, "replay_through_sample": lo,
            "starts_during_or_just_after_clip": [s for s in starts if start <= s <= end + width],
            "subsequent_stops": [s for s in stops if s >= start]}


def audit_affirmative(folder):
    folder = Path(folder)
    plan = read(folder, "admission.json")
    require(plan["case_id"] in ("hinglish", "hinglish-line") and plan["subject"] == "C029"
            and digest({k: v for k, v in plan.items() if k != "plan_sha256"}) == plan["plan_sha256"],
            "expected an admitted C029 public call")
    result = {"batch": plan["batch"], "scope": "offline_audio_diagnostic", "status": "unproven"}
    try:
        browser, speech = read(folder, "browser.json"), read(folder, "speech.json")
        media = physical_evidence(folder, plan, browser, {**speech, "matches": []})
        pcm = media["uplink"]
        stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        bank = one(at(trace, "bank_audit"))["events"]
        proposals = at(bank, "proposal")
        decision = one([r for r in read(folder, "caller-decisions.json") if r.get("source") == "confirm"])
        require(len(proposals) == 1 and decision.get("receiver_verified") is True
                and decision["reason"] == "matching_terms_rendered" and decision["response_text"] == proposals[0]["readback"]
                and not any(e.get("intent") == "affirmative" for e in bank[:decision["bank_cursor"]])
                and browser["inputs"][-1]["source_id"] == "confirm", "first-affirmative replay context unobserved")
        item = browser["inputs"][-1]
        pinned = one([m for m in plan["caller_inputs"] if m["source_id"] == "confirm"])
        require(pinned.get("text") == "Yes, I confirm." and all(item.get(k) == v for k, v in pinned.items()),
                "the scheduled affirmative differs from its admission")
        admitted, near, browser_start, captured = browser_clip(folder, item, browser, stereo, rate)
        voice, background = references(item, admitted)
        result.update(caller_wav_sha256=sha256(admitted).hexdigest(), clean_wav_sha256=item["clean_source_sha256"],
                      browser_match=captured, browser_speech=speech_components(near, voice, background),
                      evidence_sha256={f: sha256((folder / f).read_bytes()).hexdigest()
                                       for f in ("browser.json", "audio.flac", "uplink.flac", "speech.json", "trace.jsonl")})
        if background.any():
            result["noise_only_control"] = speech_components(background, voice, background)
        anchors = []
        for m in speech["matches"]:
            earlier = one([i for i in browser["inputs"][:-1] if i["source_id"] == m["source_id"]])
            if not earlier:
                continue
            validate_segment(m, pcm)
            _, recorded, stamp, _ = browser_clip(folder, earlier, browser, stereo, rate)
            lo, hi = max(0, m["start_sample"]-RATE), min(len(pcm), m["end_sample"]+RATE)
            if hi - lo < len(recorded):
                continue
            offset, checked = peak(pcm[lo:hi].astype(np.float64), recorded)
            if checked["unique_match"]:
                anchors.append({"source_id": earlier["source_id"], "source_occurrence": m["source_occurrence"],
                                "correlation": checked["correlation"], "clock_offset_samples": lo + offset - stamp})
        result["clock_anchors"] = anchors
        offsets = [a["clock_offset_samples"] for a in anchors]
        require(len({a["source_id"] for a in anchors}) == len(anchors) >= 2 and max(offsets)-min(offsets) <= RATE // 25,
                "independent browser and decoded sample clocks unaligned")
        predicted = browser_start + round(float(np.median(offsets)))
        lo, hi = predicted - RATE//4, predicted + len(near) + RATE//4
        require(0 <= lo < hi <= len(pcm), "decoded search window incomplete")
        offset, received = peak(pcm[lo:hi].astype(np.float64), near)
        start = lo + offset
        end = start + len(near)
        observed = speech_components(pcm[start:end].astype(np.float64), voice, background)
        result.update(decoded_match=received, decoded_speech=observed, predicted_start_sample=predicted,
                      decoded_start_sample=start, decoded_end_sample=end, sample_rate=RATE)
        require(received["unique_match"] and result["browser_speech"]["speech_component_observed"]
                and observed["speech_component_observed"], "speech waveform not corroborated on both channels")
        result["status"] = "speech_observed_in_decoded_uplink"
        try:
            require(all(plan["source_sha256"].get(path) == fingerprint for path, fingerprint in ARCHIVED_VAD_SOURCES.items()),
                    "Unrecognized archived first-reply VAD revision")
            result["vad_replay"] = vad_replay(pcm, start, end, speech["matches"])
        except (ImportError, ValueError) as exc:
            result["vad_replay"] = {"unavailable": str(exc)}
    except (IndexError, KeyError, OSError, TypeError, ValueError, sf.LibsndfileError) as exc:
        result["reason"] = str(exc) or type(exc).__name__
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+", type=Path)
    print(json.dumps([audit_affirmative(f) for f in parser.parse_args().folders], indent=2, allow_nan=False))
