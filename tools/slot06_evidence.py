"""Verify the live normalized-principal refusal using its stored bank events and receiver audio."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

import numpy as np
import soundfile as sf


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/evidence/readback-number-fidelity"
OFFER = OUT / "slot-06-offer.flac"
PRINCIPAL = OUT / "slot-06-principal.flac"
REPORT = OUT / "slot-06.json"
PUBLIC_AUDIO = ROOT / "web/public/showcase/audio/slot-06-principal.flac"
ARCHIVE_INTERVAL = (44.0, 85.0)
PRINCIPAL_INTERVAL = (51.45, 55.65)
MODEL_SHA = "a5c435f294eea8f88ce68dd27b8c3bfea7f777cb2fbba04fcd30eaa555f429ae"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def slot():
    doc = json.loads((ROOT / "docs/evidence/chrome-misbehaving-benchmark-v22/slots.json").read_bytes())
    return next(s for s in doc["slots"] if s["slot"] == 6)


def extract(source, run):
    if digest(source) != run["sha256"]["audio.flac"]:
        raise ValueError("Source differs from the archived public Chrome slot")
    rate = sf.info(str(source)).samplerate
    a, _ = sf.read(str(source), start=round(ARCHIVE_INTERVAL[0]*rate), stop=round(ARCHIVE_INTERVAL[1]*rate),
                   always_2d=True, dtype="int16")
    sf.write(str(OFFER), a[:, 1], rate, subtype="PCM_16")
    x, y = (round((t - ARCHIVE_INTERVAL[0])*rate) for t in PRINCIPAL_INTERVAL)
    sf.write(str(PRINCIPAL), a[x:y, 1], rate, subtype="PCM_16")
    shutil.copyfile(PRINCIPAL, PUBLIC_AUDIO)


def transcribe(decoder, model):
    if digest(model) != MODEL_SHA:
        raise ValueError("Expected the published Nemotron 3.5 ASR 0.6B Q8_0 weights")
    with tempfile.TemporaryDirectory() as directory:
        wave = Path(directory) / "offer.wav"
        prediction = Path(directory) / "words.json"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(OFFER), "-ar", "16000",
                        "-ac", "1", str(wave)], check=True)
        subprocess.run([str(decoder), "transcribe", str(wave), "--model", str(model), "--device", "cpu",
                        "--language", "en", "--verbatim", "--format", "json", "--output", str(prediction)], check=True)
        return json.loads(prediction.read_bytes())["text"].strip()


def observation(run, independent):
    audio, rate = sf.read(str(OFFER), dtype="int16")
    clause, clause_rate = sf.read(str(PRINCIPAL), dtype="int16")
    x, y = (round((t - ARCHIVE_INTERVAL[0])*rate) for t in PRINCIPAL_INTERVAL)
    if (audio.ndim != 1 or len(audio) != round((ARCHIVE_INTERVAL[1]-ARCHIVE_INTERVAL[0])*rate)
            or clause_rate != rate or not np.array_equal(audio[x:y], clause) or digest(PRINCIPAL) != digest(PUBLIC_AUDIO)):
        raise ValueError("Published principal audio differs from the complete receiver recording")
    events = next(row["events"] for row in run["trace"] if row["kind"] == "bank_audit")
    rejected = [e for e in events if e["kind"] == "played" and (e.get("readback_audit") or {}).get("verified") is False]
    if len(rejected) != 1 or run["commits"] or run["db_diff"]:
        raise ValueError("Expected one refused played audit and zero state changes")
    audit = rejected[0]["readback_audit"]
    text = next(r["tts_text"] for r in run["trace"] if r["kind"] == "agent_text" and
                "14,635 rupees and 24 paise into a 12-month" in r.get("tts_text", ""))
    if audit["reason"] != "readback_number_mismatch" or not any(
        e["kind"] == "proposal_closed" and e.get("reason") == audit["reason"] for e in events
    ):
        raise ValueError("Bank did not close this proposal for the recorded mismatch")
    if "fourteen sixteen thirty five rupees" not in independent.lower():
        raise ValueError("Independent recognition no longer corroborates the stored principal disagreement")
    return {"schema": 1, "cohort": "chrome-misbehaving-benchmark-v22", "slot": 6, "arm": "v2.2",
            "condition": run["admission"]["misbehavior"], "normalized_text_sent_to_tts": text,
            "target_principal_paise": 1463524, "live_audit_reason": audit["reason"], "writes": 0,
            "whisper_primary": audit["primary_transcript"], "whisper_fallback": audit["transcript"],
            "independent_asr": {"model": "nvidia/nemotron-3.5-asr-streaming-0.6b", "weights": "Q8_0",
                                "model_sha256": MODEL_SHA, "decoder": "NVIDIA NeMo-Speech.cpp v0.3.0 CPU",
                                "transcript": independent},
            "audio": {"receiver_channel": 1, "sample_rate": rate, "source_sha256": run["sha256"]["audio.flac"],
                      "offer_source_seconds": ARCHIVE_INTERVAL, "principal_source_seconds": PRINCIPAL_INTERVAL,
                      "offer_pcm_sha256": sha256(audio.astype("<i2").tobytes()).hexdigest(),
                      "principal_pcm_sha256": sha256(clause.astype("<i2").tobytes()).hexdigest()},
            "interpretation": "Two recognizer families corroborate a principal mismatch on normalized input. "
                              "This is one live refusal, with no independent blinded listener label or population rate."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    parser.add_argument("--source", type=Path, help="Original public slot-06 stereo FLAC when preparing clips")
    parser.add_argument("--decoder", type=Path, help="Optional nemo-speech CPU executable to repeat recognition")
    parser.add_argument("--model", type=Path, help="Optional local Nemotron Q8_0 model file")
    args = parser.parse_args()
    if bool(args.decoder) != bool(args.model) or (args.write and not all((args.source, args.model, args.decoder))):
        parser.error("Provide --decoder and --model together. Writing also requires the original --source.")
    record = slot()
    if args.write:
        extract(args.source, record)
    saved = json.loads(REPORT.read_bytes()) if args.check else {}
    transcript = transcribe(args.decoder, args.model) if args.decoder else saved["independent_asr"]["transcript"]
    result = observation(record, transcript)
    encoded = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.write:
        REPORT.write_text(encoded, encoding="utf-8", newline="\n")
    elif json.loads(encoded) != saved:
        raise ValueError("Slot-06 normalized input, audio, transcripts or bank evidence changed")
    print(json.dumps({"slot": 6, "state_changes": result["writes"], "independent_asr_rerun": bool(args.decoder)}))


if __name__ == "__main__":
    main()
