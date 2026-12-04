"""Replay saved cold-start misses on the same regional STT path after one second of quiet PCM."""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path

from bank.bank import _AFFIRMATIVES, _normal_reply
from battery.audio.pcm import PCM
from runner.budget import Bound, atomic_lines, speech_cost_nusd
from runner.journal import run_lock
from .calibration import ProbeJournal, _digits, _load_wav, _recognize, _rows
from .core import INPUT_RATE
from .providers import DEEPGRAM_REGION, STT_MODEL


QUIET = bytes(INPUT_RATE * 2)
CONTROLS = ("yes", "yes i confirm")


def _inputs(directory):
    plans = _rows(directory / "plan.jsonl")
    rows = _rows(directory / "checks.jsonl")
    if (len(plans) != 1 or plans[0].get("mode") != "live" or plans[0].get("region") != DEEPGRAM_REGION
            or plans[0].get("stt_model") != STT_MODEL or len(rows) != plans[0]["count"]):
        raise ValueError("Expected a completed live India voice probe")
    callers = [r for r in rows if r.get("condition") and r["mode"] == "live"]
    controls = [next((r for r in callers if r["condition"] == "clean" and r["expected_text"] == text), None)
                for text in CONTROLS]
    if None in controls:
        raise ValueError("Original clean confirmation controls are missing")
    selected = controls + [r for r in callers if r["outcome"] == "no_endpoint" and r not in controls]
    inputs, bounds, cases = {}, {}, []
    for row in selected:
        step = row["check"] + "-" + row["condition"]
        if step in inputs or row["wav"] != step + ".wav":
            raise ValueError("Invalid or duplicate saved caller WAV identity")
        pcm = _load_wav(directory, row)
        if pcm.rate != INPUT_RATE or pcm.samples != row["samples"] or not 0 < pcm.samples <= 8 * INPUT_RATE:
            raise ValueError("Unexpected diagnostic caller PCM format or duration")
        seconds = (pcm.samples + 3 * INPUT_RATE - 1) // INPUT_RATE
        bounds[step] = Bound(deepgram=speech_cost_nusd(seconds, 0, margin=True))
        inputs[step] = (row, pcm, seconds)
        cases.append({k:row[k] for k in ("check", "condition", "wav", "wav_sha256", "expected_text",
                                         "expected_digits", "outcome", "stt_request_ids")})
    plan = {"mode":"live", "batch":plans[0]["batch"] + "-warm", "source_batch":plans[0]["batch"],
            "rules_sha256":plans[0]["rules_sha256"], "prefix_quiet_ms":1000, "suffix_quiet_ms":1000,
            "region":DEEPGRAM_REGION, "stt_model":STT_MODEL, "smart_format":True, "cases":cases,
            "count":len(cases), "reserved_deepgram_nusd":sum(b.deepgram for b in bounds.values())}
    return plan, inputs, bounds


async def _run(journal, inputs, key):
    # Reconstruct this human-readable projection from the durable attempts on resume.
    rows = {r["step"]:r for r in _rows(journal.out / "checks.jsonl")}
    for step, (cold, waveform, seconds) in inputs.items():
        warm = PCM(QUIET + waveform.data, INPUT_RATE)
        async def listen():
            return await _recognize(warm, cold["expected_text"], key=key, audio_seconds=seconds)
        result = await journal.step(step, listen)
        seen = _normal_reply(result["recognized_text"])
        digits = cold["expected_digits"]
        accepted = seen in _AFFIRMATIVES
        passed = _digits(result["recognized_text"]) == digits if digits else accepted
        if cold["expected_text"] in CONTROLS:
            passed = seen == cold["expected_text"]
        rows[step] = {"mode":"live", "step":step, "check":cold["check"], "condition":cold["condition"],
                      "source_wav":cold["wav"], "source_wav_sha256":cold["wav_sha256"], "cap_seconds":seconds,
                      "source_samples":waveform.samples, "prefix_quiet_samples":INPUT_RATE,
                      "suffix_quiet_samples":INPUT_RATE, "submitted_pcm_sha256":sha256(warm.data + QUIET).hexdigest(),
                      "cold_outcome":cold["outcome"], "cold_stt_request_ids":cold["stt_request_ids"],
                      "cold_transcript":cold["recognized_text"], "cold_passed":cold["passed"],
                      "expected_text":cold["expected_text"], "expected_digits":digits, **result,
                      "accepted_by_bank":accepted, "recognized_bank_normalized":seen,
                      "passed":bool(passed and result["onset_and_endpoint"])}
        atomic_lines(journal.out / "checks.jsonl", rows.values())
    return list(rows.values())


def run(directory, ledger, key, *, resume=False):
    if not ledger.calibration:
        raise ValueError("Use the shared calibration ledger")
    plan, inputs, bounds = _inputs(directory)
    out = directory / "diagnostics/warm-caller-replay"
    if resume != out.exists():
        raise ValueError("Use --resume with an existing warm replay")
    with run_lock(out):
        path = out / "plan.jsonl"
        if resume and _rows(path) != [plan]:
            raise ValueError("The source WAVs, study plan or provider identity changed")
        atomic_lines(path, [plan])
        try:
            journal = ProbeJournal(out, plan, bounds, ledger)
            rows = asyncio.run(_run(journal, inputs, key))
        finally:
            ledger.export()
    return {"out":str(out), "count":len(rows), "passed":sum(r["passed"] for r in rows),
            "cold_no_endpoint":sum(r["cold_outcome"] == "no_endpoint" for r in rows),
            "warm_no_endpoint":sum(r["outcome"] == "no_endpoint" for r in rows),
            "reserved_deepgram_nusd":plan["reserved_deepgram_nusd"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--confirm-rules-approved", action="store_true", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    from runner.__main__ import key_from_local, project_ledger
    print(json.dumps(run(args.probe, project_ledger(calibration=True), key_from_local("DEEPGRAM_API_KEY"),
                         resume=args.resume)))


if __name__ == "__main__":
    main()
