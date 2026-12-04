"""Measure public receipt-harness turns using PCM and bounded local clock observations."""

from __future__ import annotations

from collections import Counter
import math
from time import perf_counter

import numpy as np
import soundfile as sf

from tools.live_receipt_funding import read
from tools.voice_workflow_evidence import receiver_turn_latency


STAGES = {
    "first_audio_ms": "Last audible opening frame to first verified reply frame in stereo receiver PCM",
    "recognition_ms": "Last audible opening frame to the final transcript driving the first reply, including uplink and endpointing",
    "decision_ms": "Final transcript driving the first reply to completed model and bank decision",
    "synthesis_ms": "Completed decision to first synthesized PCM on the server",
    "playout_ms": "First synthesized PCM on the server to first verified reply frame in Chrome",
    "server_endpoint_to_final_ms": "Server speech endpoint to bound final transcript",
}
STAGE_KEYS = tuple(STAGES)


async def sample_clock(page, session):
    """Bound the offset of Chromium performance.now() from the server session clock."""
    probes = []
    for _ in range(8):
        before = 1000 * (perf_counter() - session.created)
        client = await page.evaluate("performance.now()")
        after = 1000 * (perf_counter() - session.created)
        probes.append({"earliest_offset_ms": before - client, "latest_offset_ms": after - client})
    return min(probes, key=lambda p: p["latest_offset_ms"] - p["earliest_offset_ms"])


def clock_offset(bridges):
    if set(bridges) != {"before", "after"}:
        return None
    # Allow room for reduced client timer precision and audio-render quantum phase.
    lo = max(sample["earliest_offset_ms"] - 5 for sample in bridges.values())
    hi = min(sample["latest_offset_ms"] + 5 for sample in bridges.values())
    if 0 <= hi - lo <= 30:
        return (lo + hi) / 2, (hi - lo) / 2
    return None


def all_of(trace, kind, **fields):
    return [row for row in trace if row.get("kind") == kind and all(row.get(k) == v for k, v in fields.items())]


def caller_last_frame(browser, audio, rate, opening):
    width = rate // 100
    base = browser["first_frame"]
    lo, hi = opening["start_frame"] - base, opening["end_frame"] - base
    if not 0 <= lo < hi <= len(audio) or any(g["start_frame"] < opening["end_frame"]
             and g["end_frame"] > opening["start_frame"] for g in browser["capture_gaps"]):
        return None
    frames = audio[lo:lo + (hi - lo) // width * width, 0].reshape(-1, width)
    audible = np.flatnonzero(np.sqrt(np.mean(frames ** 2, axis=1)) > 10 ** (-45 / 20))
    return opening["start_frame"] + (int(audible[-1]) + 1) * width if len(audible) else None


def opening_timing(folder, trace, opening_key):
    result = {k: None for k in STAGE_KEYS} | {"timing_status": "capture_unavailable", "censor_at_ms": None,
              "stage_clock_uncertainty_ms": None, "opening_final_count": None}
    if not all((folder / name).is_file() for name in ("browser.json", "audio.flac")):
        return result
    browser = read(folder / "browser.json")
    audio, rate = sf.read(folder / "audio.flac", always_2d=True)
    inputs = browser["inputs"]
    if not inputs or inputs[0].get("source_id") != opening_key:
        return {**result, "timing_status": "opening_not_sent"}
    opening = inputs[0]
    if rate != browser["sample_rate"] or audio.shape != (browser["end_frame"] - browser["first_frame"], 2):
        return {**result, "timing_status": "invalid_capture"}
    replies = all_of(trace, "agent_text")
    first_turn = replies[0].get("turn_id") if replies else None
    if first_turn is None or not any(r["turn_id"] == first_turn for r in browser["render_onsets"]):
        caller_stop = caller_last_frame(browser, audio, rate, opening)
        observation_end = browser["end_frame"] if len(inputs) == 1 else inputs[1]["start_frame"]
        if caller_stop is None or observation_end <= caller_stop or any(
                gap["start_frame"] < observation_end and caller_stop < gap["end_frame"] for gap in browser["capture_gaps"]):
            return {**result, "timing_status": "opening_without_usable_capture"}
        width = rate // 100
        samples = audio[caller_stop - browser["first_frame"]:observation_end - browser["first_frame"], 1]
        remote = samples[:len(samples) // width * width].reshape(-1, width)
        if np.any(np.sqrt(np.mean(remote ** 2, axis=1)) >= .004):
            return {**result, "timing_status": "unattributed_receiver_audio"}
        return {**result, "timing_status": "right_censored_no_observed_reply",
                "censor_at_ms": round(1000 * (observation_end - caller_stop) / rate, 2)}
    try:
        measured = receiver_turn_latency(browser, audio, rate, opening, first_turn)
    except (KeyError, ValueError, TypeError):
        return {**result, "timing_status": "invalid_receiver_onset"}
    total = measured["caller_stop_to_first_reply_ms"]
    result.update(first_audio_ms=total, timing_status="receiver_verified_stages_unavailable")
    if not (folder / "clock-bridge.json").is_file():
        return result
    clock = clock_offset(read(folder / "clock-bridge.json"))
    if clock is None:
        return result
    try:
        # Only the fixed opening could supply these finals because the driver waits for
        # the reply before scheduling another clip. A single opening can have several ASR endpoints.
        if len(inputs) > 1 and inputs[1]["start_frame"] <= measured["receiver_reply_onset_frame"]:
            return result
        received = all_of(trace[:trace.index(replies[0])], "caller_transcript", final=True)
        final, = (row for row in received if row["input_turn_id"] == replies[0]["input_turn_id"])
        if final is not received[-1]:
            return result
        result["opening_final_count"] = len(received)
        done, = all_of(trace[trace.index(final):trace.index(replies[0])], "llm_done")
        first, = all_of(trace, "tts_first_audio", turn_id=first_turn)
        start, = (r for r in browser["events"] if r["type"] == "assistant_start" and r["turn_id"] == first_turn)
        server_to_browser, uncertainty = clock
        onset = start["performance_ms"] + server_to_browser + 1000 * (measured["receiver_reply_onset_frame"] - start["frame"]) / rate
        recognition = final["t_ms"] - (onset - total)
        decision = done["t_ms"] - final["t_ms"]
        synthesis = first["t_ms"] - done["t_ms"]
        playout = onset - first["t_ms"]
        if min(recognition, decision, synthesis, playout) < 0:
            return result
        ends = all_of(trace[:trace.index(final)], "speech_ended")
        result.update(timing_status="receiver_and_stages_verified", recognition_ms=round(recognition, 2),
                      decision_ms=round(decision, 2), synthesis_ms=round(synthesis, 2), playout_ms=round(playout, 2),
                      stage_clock_uncertainty_ms=round(uncertainty, 2),
                      server_endpoint_to_final_ms=round(final["t_ms"] - ends[-1]["t_ms"], 2) if ends else None)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return result


def distribution(values):
    """Nearest-rank summaries over measured observations only."""
    present = sorted(n for n in values if n is not None)
    return {"n": len(present), **{f"p{int(p * 100)}": present[math.ceil(p * len(present)) - 1] if present else None
                                 for p in (0.5, 0.95)}}


def timing_summary(rows):
    return {"assigned": len(rows), "observation_status": dict(Counter(row["timing_status"] for row in rows)),
            "metrics_ms": {key: distribution(row[key] for row in rows) for key in STAGE_KEYS},
            "censoring_ms": distribution(row["censor_at_ms"] for row in rows)}
