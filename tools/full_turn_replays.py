"""Replay the three complete clean public Chrome offers through the same local speech checker and mock bank."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

import numpy as np
import soundfile as sf

from tools.check_readback_fidelity import OUT_DIR, ROOT, replay_bank_turn
from tx_voice.readback_gate import compare_readback_numbers


REPORT = OUT_DIR / "full-turns.json"
SELECTION = "All three clean repeats of the public C018 follow-up, using the recorded browser agent channel."


def read_json(path):
    return json.loads(path.read_bytes())


def spoken_terms(record):
    audit = compare_readback_numbers(record["expected"], record["transcript"])
    if audit["verified"] != record["bank"]["verified"] or audit["missing"] != record["missing"]:
        raise ValueError(f"The transcript disagrees with the recorded numeric audit for {record['call']}")
    speech = audit["spoken"]
    # A currency spelling can make the decoder's role parser more specific.
    # After the bank's own ordered value/currency check, a generic "amount"
    # takes its expected position. An explicitly different role stays different.
    amounts = [(heard["minor"], expected["role"] if heard["role"] == "amount" else heard["role"])
               for expected, heard in zip(audit["expected"]["amount_slots"], speech["amount_slots"], strict=True)]
    return {
        "amounts_in_spoken_order": amounts,
        "dates": [(d["day"], d["month"], d["year"]) for d in speech["dates"]],
        "terms_months": speech["terms_months"],
    }


def compare_replays(archived, current):
    """Compare source samples, EMI terms and banking outcomes while retaining each CPU transcript."""
    if {k: v for k, v in archived.items() if k != "records"} != {k: v for k, v in current.items() if k != "records"}:
        raise ValueError("Full-turn selection or replay method changed")
    variants = []
    for original, fresh in zip(archived["records"], current["records"], strict=True):
        original_facts = {k: v for k, v in original.items() if k != "transcript"}
        fresh_facts = {k: v for k, v in fresh.items() if k != "transcript"}
        if original_facts != fresh_facts or spoken_terms(original) != spoken_terms(fresh):
            raise ValueError(f"Source samples, spoken terms or bank evidence differ for {original['call']}")
        if original["transcript"] != fresh["transcript"]:
            variants.append(original["call"])
    return variants


def build(prepare_clips=False):
    selected = {Path(row["call_dir"]).name: row for row in
                read_json(OUT_DIR / "public-audit.json")["unnormalized_aura2_1756"]["all_calls"]}
    records = []
    for repeat in (1, 2, 3):
        key = f"public-voice-boundary-followup-r{repeat}-clean"
        source = selected[key]
        original = ROOT / source["call_dir"] / "audio.flac"
        clip = OUT_DIR / f"offer-r{repeat}-clean.flac"
        start, end = source["window_s"]
        if original.is_file():
            if not sha256(original.read_bytes()).hexdigest().startswith(source["audio_sha256"]):
                raise ValueError(f"Public source fingerprint differs for {key}")
            rate = sf.info(str(original)).samplerate
            data, _ = sf.read(str(original), start=round(start * rate), stop=round(end * rate),
                              always_2d=True, dtype="int16")
            channel = data[:, 1]
            if prepare_clips:
                sf.write(str(clip), channel, rate, subtype="PCM_16")
        elif prepare_clips:
            raise FileNotFoundError(f"Preparing clips requires the archived public call {key}")
        pcm, rate = sf.read(str(clip), dtype="int16")
        if pcm.ndim != 1 or len(pcm) != round(end * rate) - round(start * rate):
            raise ValueError(f"Wrong channel or duration for {key}")
        if original.is_file() and not np.array_equal(pcm, channel):
            raise ValueError(f"Clip differs from recorded receiver samples for {key}")
        raw = np.ascontiguousarray(pcm, dtype="<i2").tobytes()
        turn = replay_bank_turn(raw, rate)
        audit = turn["full_readback_audit"]
        control = None
        if repeat == 1:
            corrected, count = re.subn(r"(?<![\d,])756\.23(?!\d)", "1756.23", audit["transcript"])
            control = count == 1 and compare_readback_numbers(turn["expected_readback"], corrected)["verified"]
        outcome = turn["bank_outcome"]
        faithful = repeat != 1
        missing = [(m["kind"], m.get("role"), m.get("value")) for m in audit.get("missing", ())]
        if (audit["verified"] != faithful or outcome["writes"] != int(faithful)
                or outcome["db_delta_empty"] == faithful
                or missing != ([] if faithful else [("amount_paise", "interest", 175623)])
                or (not faithful and not control)):
            raise ValueError(f"Unexpected full-turn outcome for {key}: {outcome}, {missing}")
        records.append({"call": key, "clip": clip.name, "original_audio_hash_prefix": source["audio_sha256"],
                        "receiver_channel": 1, "window_seconds": [start, end], "sample_rate": rate,
                        "pcm_sha256": sha256(raw).hexdigest(), "auditor": turn["auditor"],
                        "expected": turn["expected_readback"], "transcript": audit["transcript"],
                        "missing": audit.get("missing", []), "bank": outcome,
                        "single_interest_text_edit_verifies": control})
    return {"schema": 1, "selection": SELECTION, "method": "Direct offline replay of receiver audio. "
            "A synthetic affirmative is supplied to each fresh bank after the audit. "
            "The text edit is a separate diagnostic.", "records": records}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="Extract the three public recordings and record measured results")
    mode.add_argument("--check", action="store_true", help="Check receiver samples, run CPU recognition and compare bank outcomes")
    parser.add_argument("--show-transcripts", action="store_true", help="Print each fresh local CPU decode")
    args = parser.parse_args()
    result = build(prepare_clips=args.write)
    variants = []
    if args.write:
        REPORT.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    else:
        variants = compare_replays(read_json(REPORT), result)
    summary = {"calls": 3, "writes_by_clean_repeat": [r["bank"]["writes"] for r in result["records"]],
               "different_transcript_wording": variants}
    if args.show_transcripts:
        summary["fresh_transcripts"] = {r["call"]: r["transcript"] for r in result["records"]}
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
