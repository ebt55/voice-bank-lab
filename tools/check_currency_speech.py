"""Verify two archived agent-channel excerpts against the current transactional read-back gate."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path

import soundfile as sf

from tx_voice.readback_gate import ReadbackNumberGate


ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs/evidence/readback-number-fidelity/currency-replay.json"
SLOTS = "docs/evidence/chrome-misbehaving-benchmark/slots.json"
GUARDS = "docs/evidence/live-guard-comparison/summary.json"
BATCH = "public-voice-guard-v1-r1-shortened-logging-only"


def build(saved_transcripts: dict[str, str] | None = None) -> dict:
    slot = next(s for s in json.loads((ROOT / SLOTS).read_bytes())["slots"] if s["slot"] == 14)
    offer = next(e["text"] for e in slot["trace"] if e["kind"] == "agent_text" and "INR 14635.24" in e["text"])
    native_audit = next(e["readback_audit"] for p in slot["trace"] if p["kind"] == "bank_audit" for e in p["events"]
                        if e["kind"] == "played" and e.get("completed") and e.get("readback_audit"))
    clipped = next(r for r in json.loads((ROOT / GUARDS).read_bytes())["rows"] if r["batch"] == BATCH)
    trace = ROOT / "docs/evidence/live-guard-comparison" / BATCH / "trace.jsonl"
    if trace.is_file():
        first = next(e["text"] for e in map(json.loads, trace.read_bytes().splitlines()) if e["kind"] == "agent_text")
        if first != offer:
            raise ValueError("The historical offers have different expected terms")

    tail = offer[offer.index("and a total due of"):]
    cases = (
        ("normalized-1756-pass", None, tail,
         {"source": SLOTS, "slot": 14, "version": slot["admission"]["agent_version"], "offer_audit_verified": native_audit["verified"],
          "outcome": slot["transport"]["outcome"], "writes": len(slot["commits"])}),
        ("logging-only-committed", 20, offer,
         {"source": GUARDS, "batch": BATCH, "receiver_complete": clipped["receiver_complete"],
          "outcome": clipped["outcome"], "writes": clipped["writes"]}),
    )
    gate = ReadbackNumberGate()
    results = []
    for name, stop_seconds, expected, original in cases:
        source = Path("web/public/showcase/audio") / f"{name}.flac"
        with sf.SoundFile(ROOT / source) as audio:
            if audio.channels != 2 or audio.subtype != "PCM_16":
                raise ValueError(f"Expected a stereo PCM16 recording in {name}")
            rate = audio.samplerate
            end = audio.frames if stop_seconds is None else stop_seconds * rate
            if end > audio.frames:
                raise ValueError(f"Excerpt extends beyond {name}")
            pcm = audio.read(end, dtype="int16", always_2d=True)[:, 1].astype("<i2").tobytes()
        if saved_transcripts is None:
            audit = gate.audit_pcm_sync(expected, pcm, rate)
            if audit["reason"] == "readback_audit_error":
                raise RuntimeError(f"CPU recognition failed for {name}. Check the local Whisper model cache ({audit.get('error')}).")
        else:
            audit = gate.verify_transcript(expected, saved_transcripts[name]).to_dict()
        results.append({
            "name": name, "file": source.as_posix(), "flac_sha256": sha256((ROOT / source).read_bytes()).hexdigest(),
            "sample_rate_hz": rate, "source_frames_half_open": [0, end], "agent_channel_zero_based": 1,
            "pcm_s16le_sha256": sha256(pcm).hexdigest(), "original_call": original,
            "expected_text": expected, "transcript": audit["transcript"], "auditor": audit["auditor"],
            "expected_amounts": [[s["currency"], s["minor"]] for s in audit["expected"]["amount_slots"]],
            "heard_amounts": [[s["currency"], s["minor"]] for s in audit["spoken"]["amount_slots"]],
            "replay_verified": audit["verified"], "replay_reason": audit["reason"],
        })
    return {
        "schema": 1, "measurement": "Offline read-back check of recorded agent audio. Amounts are [currency, integer minor units].",
        "scope": "Slot 14 covers the total and interest at the end of an offer. The logging-only excerpt covers the clipped offer before the receipt. Each original call records its own banking outcome. The replay runs the speech gate alone.",
        "cases": results,
    }


def check(retranscribe=False) -> dict:
    saved = json.loads(REPORT.read_bytes())
    transcripts = {row["name"]: row["transcript"] for row in saved["cases"]}
    fresh = build(None if retranscribe else transcripts)
    if retranscribe:
        # CPU decoding can vary in punctuation and ASR spellings. Compare the units and gate decisions.
        for original, replay in zip(saved["cases"], fresh["cases"], strict=True):
            original["transcript"] = replay["transcript"]
    if fresh != saved:
        raise ValueError("Source PCM, bank evidence or currency replay disagrees with the stored record")
    return fresh


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Verify source samples and grade the saved transcripts")
    mode.add_argument("--retranscribe", action="store_true", help="Also decode the recordings with cached CPU Whisper models")
    args = parser.parse_args()
    if args.retranscribe:
        os.environ["HF_HUB_OFFLINE"] = "1"
    for row in check(args.retranscribe)["cases"]:
        print(f"{row['name']}  original_writes={row['original_call']['writes']}  "
              f"replay_verified={row['replay_verified']}  heard={row['heard_amounts']}")
        if args.retranscribe:
            print(f"  {row['auditor']}  {row['transcript']}")


if __name__ == "__main__":
    main()
