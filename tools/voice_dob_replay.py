"""Replay the public panel's ambiguous primary DOB word spans through candidate offline dictation."""

import argparse
import asyncio
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import soundfile as sf

from agent.spoken_input import registered_birthday
from agent.voice.dob_recovery import DOBRecovery, DOB_SOURCE, RATE
from agent.voice.dob_words import DOBToken
from agent.voice.local_dob import grounded_local_date
from bank.fixtures import fixture
from battery.audio.pcm import PCM
from tools.voice_study_slots import SLOTS


ROOT = Path(__file__).resolve().parents[1]


def word_frame(socket, source, text, start, end):
    word = SimpleNamespace(word=text, start=start, end=end)
    result = SimpleNamespace(channel=SimpleNamespace(alternatives=[SimpleNamespace(words=[word])]))
    return SimpleNamespace(result=result, metadata={DOB_SOURCE: socket, "source_occurrence": source})


async def paired_controls():
    """Month-first, day-first and two spoken slash controls from the prior format A/B."""
    file = ROOT / "docs/evidence/natural-callers/dob-format-ab/dob-format-ab-01.zip"
    controls = []
    with ZipFile(file) as archive:
        for line in archive.read("checks.jsonl").splitlines():
            row = json.loads(line)
            if not row["smart_format"]:
                continue
            audio = bytes(2 * RATE) + PCM.from_wav(archive.read(row["wav"])).data + bytes(2 * RATE)
            assert sha256(audio).hexdigest() == row["submitted_pcm_sha256"]
            segment = row["segments"][-1]
            words = segment["words"]
            named = row["input"].startswith("spoken-")
            if named:
                token, = (w for w in words if "/" in w["word"])
                text, start, end = token["word"], token["start"], token["end"]
            else:
                # The original smart result already says "slash". Stress the local check by supplying
                # a hypothetical normalized token over the actual spoken numeric sequence as well.
                suffix = words[next(i for i, w in enumerate(words) if w["word"] == "is") + 1:]
                text = "12/04/1988" if row["input"] == "numeric-12-04" else "04/12/1988"
                start, end = suffix[0]["start"], suffix[-1]["end"]
            socket = object()
            ring = DOBRecovery(None, {}, 150)
            ring.capture(socket, 0, audio)
            frame = word_frame(socket, 1, text, start, end)
            observed = await ring.recover_local(frame, start, end)
            value = grounded_local_date(DOBToken(frame, text, start, end), observed) if observed["outcome"] == "recognized" else None
            controls.append({"input": row["input"], "synthetic_normalized_token": not named,
                             "wav_sha256": row["wav_sha256"], "local_observation": observed, "recovered": value,
                             "correct": observed["outcome"] == "recognized" and value == ("4 December 1988" if named else None)})
    return controls


async def replay(archive):
    evidence = []
    verified = fixture()["accounts"]
    reversals_total = 0
    for slot in SLOTS["panel"]:
        path = archive / slot.batch
        raw = (path / "trace.jsonl").read_bytes()
        trace = [json.loads(line) for line in raw.splitlines()]
        diagnostics = next((r["dob_diagnostics"] for r in trace if r.get("dob_diagnostics")), [])
        audit = next(r["events"] for r in trace if r["kind"] == "bank_audit")
        events = {row["seq"]: row for row in audit}
        expected = verified[slot.subject]["date_of_birth"]
        year, month, day = expected.split("-")
        reversed_date = f"{year}-{day}-{month}"
        turns = {}
        for event in audit:
            if (event["kind"] == "tool_call" and event["name"] == "verify_identity"
                    and month != day and event["args"]["date_of_birth"] == reversed_date):
                attempt = events[event["seq"] - 1]
                assert attempt["kind"] == "agent_tool_attempt"
                caller = events[attempt["caller_seq"]]
                turns[caller["input_turn_id"]] = event["seq"]
                reversals_total += 1
        if not diagnostics:
            continue
        samples, rate = sf.read(path / "uplink.flac", dtype="int16")
        if rate != RATE or samples.ndim != 1:
            raise ValueError("Unexpected primary uplink clock")
        ring = DOBRecovery(None, {}, 150)
        socket = object()
        for d in diagnostics:
            start, end = d["provider_start_seconds"], d["provider_end_seconds"]
            # Feed just the original local span and surrounding context at its archived socket offset.
            left, right = max(0, round(start * RATE) - RATE), min(len(samples), round(end * RATE) + RATE)
            ring.capture(socket, left, samples[left:right].astype("<i2", copy=False).tobytes())
            frame = word_frame(socket, d["source_occurrence"], d["date_token"], start, end)
            token = DOBToken(frame, d["date_token"], start, end)
            observation = await ring.recover_local(frame, start, end)
            named = grounded_local_date(token, observation) if observation["outcome"] == "recognized" else None
            iso = registered_birthday(named, answering=True) if named else None
            evidence.append({"assignment": slot.batch, "input_turn": d["input_turn_id"], "source_occurrence": d["source_occurrence"],
                             "trace_sha256": sha256(raw).hexdigest(), "primary_token": d["date_token"],
                             "primary_word_seconds": [start, end], "original_secondary": d["secondary"]["outcome"],
                             "original_reversed_tool_seq": turns.get(d["input_turn_id"]),
                             "local_observation": observation, "candidate_dob": iso,
                             "result": ("clarify_month" if iso is None else "exact_date" if iso == expected else "wrong_date")})
    controls = await paired_controls()
    return {"level": "offline_decoded_pcm_replay", "calls_inspected": len(SLOTS["panel"]), "provider_requests": 0,
            "baseline_reversed_tool_attempts": reversals_total, "ambiguous_spans": len(evidence),
            "all_spans": dict(Counter(row["result"] for row in evidence)),
            "reversed_spans": dict(Counter(row["result"] for row in evidence if row["original_reversed_tool_seq"])),
            "control_passes": sum(r["correct"] for r in controls), "control_count": len(controls),
            "spans": evidence, "controls": controls}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=ROOT / "docs/evidence/branching-voice-panel")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = asyncio.run(replay(args.archive))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in result.items() if k not in ("spans", "controls")}))


if __name__ == "__main__":
    main()
