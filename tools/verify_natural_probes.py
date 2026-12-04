"""Verify retained synthetic waveforms and print the enrolled fallback-name and OTP results."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bank.fixtures import fixture
from bank.name_matching import components, legacy_match
from bank.otp import otp_code

CONDITIONS = ("clean", "noise", "codec", "noise_codec")


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def wave_observations(path):
    observed = {}
    for wave in sorted(path.glob("wave-*")):
        original = rows(wave / "checks.jsonl")
        with zipfile.ZipFile(wave / "waveforms.zip") as archive:
            if len(original) != len(archive.namelist()):
                raise ValueError(f"Missing waveform in {wave.name}")
            for row in original:
                if (row["mode"] != "live" or not row["stt_request_ids"] or
                        sha256(archive.read(row["wav"])).hexdigest() != row["wav_sha256"]):
                    raise ValueError(f"Invalid source evidence for {wave.name}/{row['step']}")
                observed[wave.name, row["step"]] = row
    return observed


def verify(root=ROOT):
    path = root / "docs/evidence/natural-callers"
    original_names = wave_observations(path / "names")
    name_audit, = rows(path / "names/final-name-audit.jsonl")
    final = name_audit["final_directory_regrade"]
    tags = json.loads((root / "bank/name_tags.json").read_text(encoding="utf-8"))
    hard = set(tags["hard_names"])
    expected_names = {f"C{i:03d}" for i in range(1, 51)}
    if len(hard) != 20 or {(r["subject"],r["condition"]) for r in final} != {(i,c) for i in expected_names for c in CONDITIONS}:
        raise ValueError("Incomplete final name panel")
    counts = {c:Counter() for c in CONDITIONS}
    accounts = fixture()["accounts"]
    for row in final:
        key, condition = row["subject"], row["condition"]
        raw = original_names[row["source_wave"], f"{key}-{condition}"]
        if raw["wav_sha256"] != row["wav_sha256"] or raw["recognized_text"] != row["recognized_text"]:
            raise ValueError(f"Name regrade differs from recorded recognition for {key}/{condition}")
        account = accounts[key]
        heard = "".join(components(row["extracted_name"]))
        candidates = [identity for identity, peer in accounts.items()
                      if (peer["date_of_birth"], peer["mobile"][-4:]) == (account["date_of_birth"], account["mobile"][-4:])
                      and legacy_match(heard, peer["display_name"])]
        matched = candidates == [key]
        if matched != (row["bank_result"].get("account_id") == key) or row["wrong_account"]:
            raise ValueError(f"Unexpected fallback identity for {key}/{condition}")
        counts[condition]["hard" if key in hard else "other"] += int(matched)
    original_codes = wave_observations(path / "otp")
    accepted = rows(path / "otp/accepted-sources.jsonl")
    indexed = {(r["subject"], r["issue"], r["expected_code"], r["condition"]):r for r in original_codes.values()}
    if len(accepted) != 100 or {(r["subject"],r["issue"]) for r in accepted} != {(k,i) for k in expected_names for i in (1,2)}:
        raise ValueError("Incomplete published OTP codebook")
    for choice in accepted:
        subject, issue = choice["subject"], choice["issue"]
        if choice["code"] != otp_code(subject,issue):
            raise ValueError("Published code differs from its selected provider result")
        for condition in CONDITIONS:
            raw = indexed[subject, issue, choice["code"], condition]
            if (not raw["passed"] or raw["normalized_digits"] != choice["code"] or
                    raw["wav_sha256"] != choice["wavs"][condition] or
                    raw["stt_request_ids"] != choice["stt_request_ids"][condition]):
                raise ValueError(f"Missing exact OTP observation for {subject}/{issue}/{condition}")
    return {"name_observations":len(original_names), "final_names":50, "hard_names":20, "fallback":counts,
            "otp_observations":len(original_codes), "retained_codes":len(accepted), "retained_otp_conditions":400}


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
