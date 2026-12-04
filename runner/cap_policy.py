"""Frozen resource envelopes authorized from the repaired primary calibration cohort."""

from hashlib import sha256
import json
from pathlib import Path

from battery.schema import TYPES
from runner.budget import Caps
from runner.type_caps import FIELDS, assignments, estimate, workload, worst


PROPOSAL = Path("docs/evidence/natural-callers/type-caps-final.json")
EVIDENCE_HASH = "80dac6aac0186379a0c1fbedf0aed1977a9eea7b9ec6a83271303d69185c553c"
FILE_HASH = "22222e63111fd9cf57798b9496697edee5a1a88a4e5b32207ed3e38aa41ee538"
PILOT_BATCH = "calibration/f097e1292c194b62b07a847e5e0939c9"
TABLE_HASH = "8241ba74f54c400c458c02619d94fa25db98551087eadc92d9bdadd771e7f1f3"
ELIGIBLE_HASH = "7498584d4af884f166ea1dacde9b5eb247b8a45ae319f7f48951cc9f9c79595e"
SOURCE_HASHES = {"primary":"bec46e192d7b4a9f016ceb57c8e799a0db51216c26a889d954218805ada52955",
                 "recheck":"d138fa1f1c3703028f75777a38732f324065f45f6670b5c6c53a4ae63c28f9c1",
                 "recheck-audio":"edfb8c89b20056969b8480db915da4bc5686092b2b78e8bd02ede23e3f29da40"}
# Floors applied at dispatch time for Luna Responses profiles only:
# - MIN_LUNA_AGENT_CHARS covers v1's verbatim POL-XX.md replies (up to ~953 chars) and
#   format_for_tts rupee/paise expansion on clarified single EMI calls (~912 chars).
# - MIN_LUNA_INPUT_TOKENS prevents refusal calls from aborting right after handoff_to_human.
# Neither floor alters the sealed caps_by_type table hash.
MIN_LUNA_AGENT_CHARS = 1400
MIN_LUNA_INPUT_TOKENS = 36000


def encoded(data):
    return json.dumps(data,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def approved_policy(root, stage_rows):
    raw = (root/PROPOSAL).read_bytes().replace(b"\r\n",b"\n")
    source = json.loads(raw)
    if (sha256(raw).hexdigest()!=FILE_HASH or sha256(encoded(source)).hexdigest()!=EVIDENCE_HASH
            or source["inputs_sha256"]!=SOURCE_HASHES):
        raise ValueError("The calibration evidence differs from the approved scenario-type proposal")
    for stage, expected in SOURCE_HASHES.items():
        rows = [r for r in stage_rows(root,stage) if r.get("condition")==("clean" if stage.endswith("audio") else "text")]
        if sha256(b"\n".join(map(encoded,rows))+b"\n").hexdigest()!=expected:
            raise ValueError(f"Current {stage} journal differs from the owner-approved cap sample")
    eligible = [r for r in source["observations"] if r["termination"]=="completed" and not r["receipt_issues"]]
    if sha256(encoded(eligible)).hexdigest()!=ELIGIBLE_HASH or estimate(eligible)!=source["typed"]:
        raise ValueError("The eligible observations do not reproduce the approved scenario-type caps")
    policy = {"caps_by_type":{t:source["typed"][t]["caps"] for t in TYPES},"table_sha256":TABLE_HASH,
              "proposal_sha256":EVIDENCE_HASH,"proposal_file_lf_sha256":FILE_HASH,
              "eligible_sha256":ELIGIBLE_HASH,"inputs_sha256":SOURCE_HASHES,"pilot_batch":PILOT_BATCH}
    validate(policy)
    return policy


def validate(policy):
    if not isinstance(policy,dict):
        raise ValueError("Invalid frozen scenario-type cap policy")
    if policy.get("method") == "luna-observed-type-caps-v1":
        from runner.paired_caps import validate as validate_luna
        return validate_luna(policy)
    table = policy.get("caps_by_type")
    if (not isinstance(table,dict) or set(table)!=set(TYPES)
            or any(not isinstance(row,dict) or set(row)!=set(FIELDS) for row in table.values())
            or policy.get("table_sha256")!=TABLE_HASH or sha256(encoded(table)).hexdigest()!=TABLE_HASH
            or policy.get("eligible_sha256")!=ELIGIBLE_HASH or policy.get("proposal_sha256")!=EVIDENCE_HASH
            or policy.get("inputs_sha256")!=SOURCE_HASHES or policy.get("proposal_file_lf_sha256")!=FILE_HASH
            or policy.get("pilot_batch")!=PILOT_BATCH):
        raise ValueError("Frozen scenario-type caps differ from the approved table and eligible evidence")


def for_type(profile, kind):
    if "type_cap_policy" not in profile:
        return Caps(**profile["caps"])
    is_luna = profile["type_cap_policy"].get("method") == "luna-observed-type-caps-v1"
    if is_luna and (profile.get("model_id"), profile.get("paired_model_profile")) != ("gpt-6-luna", "paired-luna-responses-v1"):
        raise ValueError("Luna type caps apply only to the qualified shared Responses profile")
    table = profile["type_cap_policy"]["caps_by_type"]
    if not isinstance(kind,str) or kind not in table:
        raise ValueError("A measured call requires an approved scenario type")
    row = table[kind]
    if is_luna:
        row = {
            **row,
            "agent_chars": max(row["agent_chars"], MIN_LUNA_AGENT_CHARS),
            "input_tokens": max(row["input_tokens"], MIN_LUNA_INPUT_TOKENS),
        }
    return Caps(**row)


def untyped_canary(profile):
    if "type_cap_policy" not in profile:
        return Caps(**profile["caps"])
    return Caps(**worst(profile["type_cap_policy"]["caps_by_type"].values()))


def cost_totals(policy, *, g1_booked=0):
    mix = assignments()
    wiring = mix["wiring_g1_untyped"]
    wiring["g1"] = max(0, wiring["g1"] - g1_booked)
    return workload({t:{"caps":caps} for t,caps in policy["caps_by_type"].items()},mix)
