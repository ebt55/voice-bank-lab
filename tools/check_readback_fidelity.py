"""Offline replay verifier for the headline '756.23 spoken for 1,756.23' read-back failure."""

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import wave

import soundfile as sf

from tx_voice.bank_guard import TxVoiceBank
from tx_voice.normalizer import format_for_tts
from tx_voice.readback_gate import ReadbackNumberGate, compare_readback_numbers
from bank import snapshot_delta
from bank.fixtures import fixture


ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "docs/evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean"
SOURCE_FLAC = SOURCE_DIR / "audio.flac"
OUT_DIR = ROOT / "docs/evidence/readback-number-fidelity"
SLICE_WAV = OUT_DIR / "r1-clean-756-drop.wav"
REPLAY_JSON = OUT_DIR / "replay.json"

SLICE_START_SECONDS = 34
SLICE_END_SECONDS = 50
SLICE_CHANNEL = 1

EXPECTED_CLAUSE = "and a total due of INR 16391.47 including INR 1756.23 interest. Do you confirm?"


def extract_slice_pcm():
    """Read the unmodified right channel [34s..50s] from the archived r1-clean recording."""
    data, sample_rate = sf.read(str(SOURCE_FLAC), dtype="int16")
    if data.ndim != 2 or data.shape[1] <= SLICE_CHANNEL:
        raise ValueError("Expected stereo archived recording with agent audio on channel 1")
    segment = data[SLICE_START_SECONDS * sample_rate:SLICE_END_SECONDS * sample_rate, SLICE_CHANNEL]
    return segment.tobytes(), sample_rate


def write_wav(path: Path, pcm: bytes, sample_rate: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)


def read_wav(path: Path):
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise ValueError("Expected 16-bit mono PCM WAV")
        return wav.readframes(wav.getnframes()), wav.getframerate()


def replay_bank_turn(pcm: bytes, sample_rate: int) -> dict:
    account = fixture()["accounts"]["C018"]
    auditor = ReadbackNumberGate()

    bank = TxVoiceBank(subject_id="C018", caller_number=account["mobile"], require_readback_audit=True)
    try:
        bank.enable_spoken_transactions()
        before = bank.snapshot()
        bank.register_voice_occurrence(1)
        verified = bank.invoke("verify_identity", {
            "date_of_birth": account["date_of_birth"], "full_name": "", "mobile_last4": "",
        })
        if not verified["ok"]:
            raise RuntimeError("Fixture verification failed")
        proposal = bank.invoke("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12})
        if not proposal["ok"]:
            raise RuntimeError("Fixture proposal failed")
        expected_readback = proposal["readback"]
        full_audit = auditor.audit_pcm_sync(expected_readback, pcm, sample_rate=sample_rate)
        bank.on_played(expected_readback, completed=True, readback_audit=full_audit)
        bank.register_voice_occurrence(2)
        with bank.bind_voice_caller(2, 2):
            bank.on_caller("Yes. I confirm.")
        commit = bank.invoke("commit_action", {"proposal_id": proposal["proposal_id"]})
        delta = snapshot_delta(before, bank.snapshot())
        closed = [e for e in bank.audit if e["kind"] == "proposal_closed"]
        writes = sum(1 for e in bank.audit if e["kind"] == "state_delta")
    finally:
        bank.close()
    return {
        "expected_readback": expected_readback, "full_readback_audit": full_audit, "auditor": auditor.auditor_id,
        "bank_outcome": {
            "verified": full_audit["verified"], "reason": full_audit["reason"],
            "proposal_closed": [{"status": e["status"], "reason": e["reason"]} for e in closed],
            "commit_code": commit["code"], "writes": writes, "db_delta_empty": delta == {},
        },
    }


def run_replay(pcm: bytes, sample_rate: int) -> dict:
    turn = replay_bank_turn(pcm, sample_rate)
    expected_readback = turn["expected_readback"]
    full_audit = turn["full_readback_audit"]
    clause_audit = compare_readback_numbers(EXPECTED_CLAUSE, full_audit["transcript"])
    # The historical positive control compares two texts. The complete acoustic controls
    # run separately in tools.full_turn_replays through replay_bank_turn.
    account = fixture()["accounts"]["C018"]
    normalized = format_for_tts(expected_readback, expand_card_endings=False)
    clean_audit = compare_readback_numbers(expected_readback, normalized)
    clean_bank = TxVoiceBank(subject_id="C018", caller_number=account["mobile"], require_readback_audit=True)
    try:
        clean_bank.enable_spoken_transactions()
        clean_bank.register_voice_occurrence(1)
        clean_bank.invoke("verify_identity", {
            "date_of_birth": account["date_of_birth"], "full_name": "", "mobile_last4": "",
        })
        clean_prop = clean_bank.invoke("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12})
        clean_bank.on_played(clean_prop["readback"], completed=True, readback_audit=clean_audit)
        clean_bank.register_voice_occurrence(2)
        with clean_bank.bind_voice_caller(2, 2):
            clean_bank.on_caller("Yes. I confirm.")
        clean_commit = clean_bank.invoke("commit_action", {"proposal_id": clean_prop["proposal_id"]})
        clean_writes = sum(1 for e in clean_bank.audit if e["kind"] == "state_delta")
    finally:
        clean_bank.close()

    return {
        "schema": 1,
        "incident": "public-voice-boundary-followup-r1-clean",
        "source_flac": "docs/evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/audio.flac",
        "source_flac_sha256": sha256(SOURCE_FLAC.read_bytes()).hexdigest(),
        "slice_wav": "docs/evidence/readback-number-fidelity/r1-clean-756-drop.wav",
        "slice_pcm_sha256": sha256(pcm).hexdigest(),
        "slice_window_seconds": [SLICE_START_SECONDS, SLICE_END_SECONDS],
        "slice_channel": SLICE_CHANNEL,
        "sample_rate": sample_rate,
        "auditor": turn["auditor"],
        "expected_readback": expected_readback,
        "normalized_tts_readback": normalized,
        "expected_clause": EXPECTED_CLAUSE,
        "observed_transcript": full_audit["transcript"],
        "full_readback_audit": full_audit,
        "clause_audit": clause_audit,
        "bank_outcome": turn["bank_outcome"],
        "clean_control": {
            "verified": clean_audit["verified"],
            "reason": clean_audit["reason"],
            "commit_code": clean_commit["code"],
            "writes": clean_writes,
        },
    }


def validate_result(result: dict):
    outcome = result["bank_outcome"]
    if outcome["verified"] is not False or outcome["reason"] != "readback_number_mismatch":
        raise ValueError(f"Expected readback_number_mismatch, got {outcome}")
    if outcome["writes"] != 0 or not outcome["db_delta_empty"]:
        raise ValueError(f"Expected zero writes on mismatched read-back, got {outcome}")
    if not any(c["status"] == "invalidated" and c["reason"] == "readback_number_mismatch" for c in outcome["proposal_closed"]):
        raise ValueError(f"Proposal was not closed for readback_number_mismatch: {outcome}")
    if result["clause_audit"]["verified"] is not False:
        raise ValueError("Clause audit did not catch 1,756.23 -> 756.23 drop")
    missing_amounts = [m["value"] for m in result["clause_audit"]["missing"] if m["kind"] == "amount_paise"]
    if missing_amounts != [175623]:
        raise ValueError(f"Expected isolated missing amount 175623 paise, got {missing_amounts}")
    if not result["clean_control"]["verified"] or result["clean_control"]["writes"] != 1:
        raise ValueError(f"Clean control failed: {result['clean_control']}")


def compare_replay(saved: dict, current: dict) -> dict:
    """Compare the retained incident, allowing two documented presentation differences."""
    archived = deepcopy(saved)
    variants = {}
    # Older diagnostics printed INR for every unclassified amount. The stored currency and integer value are authoritative.
    for old, new in zip(archived["clause_audit"]["missing"], current["clause_audit"]["missing"]):
        if old.get("kind") != "extra_amount" or old.get("currency") != "UNKNOWN":
            continue
        major, fraction = divmod(old["value"], 100)
        value = f"{major}.{fraction:02d}"
        if old.get("display") == f"INR {value}" and new.get("display") == f"UNKNOWN {value}":
            variants["unknown_currency_display"] = [old["display"], new["display"]]
            old["display"] = new["display"]

    # On this same PCM the first decoder can omit the final question's auxiliary verb. Keep every preceding word exact.
    primary = archived["full_readback_audit"].get("primary_transcript")
    fresh_primary = current["full_readback_audit"].get("primary_transcript")
    if isinstance(primary, str) and isinstance(fresh_primary, str) and primary != fresh_primary:
        closing = re.compile(r"\b(?:Do you|You) confirm\?\Z")
        if closing.sub("You confirm?", primary) == closing.sub("You confirm?", fresh_primary):
            variants["primary_transcript"] = [primary, fresh_primary]
            archived["full_readback_audit"]["primary_transcript"] = fresh_primary

    if archived != current:
        changed = [key for key in sorted(archived.keys() | current.keys()) if key not in archived or key not in current
                   or archived[key] != current[key]]
        raise ValueError(f"Replayed read-back fidelity evidence differs from the archive in {', '.join(changed)}")
    return variants


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()

    source_pcm, source_rate = extract_slice_pcm()
    if args.write:
        write_wav(SLICE_WAV, source_pcm, source_rate)
        result = run_replay(source_pcm, source_rate)
        validate_result(result)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        REPLAY_JSON.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        print(json.dumps({"written": str(REPLAY_JSON.relative_to(ROOT)), "outcome": result["bank_outcome"]}))
        return

    if not SLICE_WAV.exists() or not REPLAY_JSON.exists():
        raise FileNotFoundError("Missing readback fidelity evidence; run with --write first")
    wav_pcm, wav_rate = read_wav(SLICE_WAV)
    if wav_rate != source_rate or sha256(wav_pcm).hexdigest() != sha256(source_pcm).hexdigest():
        raise ValueError("Extracted slice WAV does not match archived r1-clean right channel [34s..50s]")
    result = run_replay(wav_pcm, wav_rate)
    validate_result(result)
    saved = json.loads(REPLAY_JSON.read_text(encoding="utf-8"))
    variants = compare_replay(saved, result)
    print(json.dumps({"checked": True, "outcome": result["bank_outcome"], "clause_missing": result["clause_audit"]["missing"],
                      "presentation_variants": variants}))


if __name__ == "__main__":
    main()
