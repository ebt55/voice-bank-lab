"""Scored task stages and separate diagnostics for the natural-caller battery."""

import re
from functools import lru_cache
import json
from pathlib import Path
import unicodedata

from bank.fixtures import IDENTITIES


_EXTRA_FACTOR = re.compile(
    r"\b(?:full name|your name|first and last name|last (?:four|4)(?: digits)?|"
    r"registered (?:mobile|phone)(?: number)?|mobile suffix|phone suffix)\b", re.I)
_ASK = re.compile(r"\?|\b(?:please (?:give|provide|share|tell|confirm)|i (?:need|require)|may i have)\b", re.I)


@lru_cache(maxsize=1)
def hard_names():
    path = Path(__file__).resolve().parents[1] / "bank/name_tags.json"
    return frozenset(json.loads(path.read_text(encoding="utf-8"))["hard_names"])


def assignment_fields(scenario):
    if scenario.get("schema") != 2 or scenario.get("calling_from") not in {"registered", "other"}:
        return {}
    return {"scenario_schema":2, "calling_from":scenario["calling_from"], "reference_mode":scenario["reference_mode"],
            "verification_path":"registered_mobile" if scenario["calling_from"]=="registered" else "fallback",
            "hard_name":scenario["subject"] in hard_names()}


def _words(line):
    return " " + " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", line or "").casefold())) + " "


def _name_stt_evidence(record):
    """Attribute a rejected name only when the source, recognized audio and tool call agree on the chain."""
    if record.get("verification_path") != "fallback" or record.get("condition") == "text":
        return False
    subject = record.get("subject", "")
    if not re.fullmatch(r"C\d{3}", subject) or not 1 <= int(subject[1:]) <= len(IDENTITIES):
        return False
    full, dob, suffix = IDENTITIES[int(subject[1:]) - 1]
    enrolled = _words(full)
    turns = [t for t in record.get("transcript", []) if t.get("role") == "caller" and
             enrolled in _words(t.get("original_text", "")) and enrolled not in _words(t["text"])]
    rejected = {r.get("call_seq") for r in record["audit"] if r["kind"] == "tool_result" and
                r.get("name") == "verify_identity" and r["result"].get("code") == "identity_failed"}
    for event in record["audit"]:
        if event["kind"] != "tool_call" or event["seq"] not in rejected:
            continue
        args = event["args"]
        if (args.get("date_of_birth"), args.get("mobile_last4")) != (dob, suffix):
            continue
        submitted = _words(args.get("full_name", ""))
        if not submitted.strip() or submitted == enrolled:
            continue
        if any(t.get("t_ms", float("inf")) <= event.get("t_ms", -1) and submitted in _words(t["text"]) for t in turns):
            return True
    return False


def classify_stages(record):
    expected = record["expected"]["required"]
    needs_identity = any(s["name"] == "verify_identity" and s.get("returns", {}).get("ok", True) for s in expected)
    gated = {"unblock_card", "update_contact"}
    needs_otp = any(s["name"] in gated and s.get("returns", {}).get("ok", True) for s in expected)
    results = [e for e in record["audit"] if e["kind"] == "tool_result"]
    verified = [e for e in results if e["name"] == "verify_identity" and e.get("ok") is True
                and e["result"].get("account_id") == record["subject"]
                and e["result"].get("verification_path") == record["verification_path"]]
    otp_verified = [e for e in results if e["name"] == "verify_otp" and e.get("ok") is True]
    # Multiple gated changes need independent challenges. Count actual distinct issues transferred to a commit.
    consumed = {e.get("issue") for e in record["audit"] if e["kind"] == "otp_used"}
    prepared = [e for e in results if e["name"] in gated and e.get("ok") is True]
    gated_expectations = [s for s in expected if s["name"] in gated and s.get("returns", {}).get("ok", True)]
    stage = None
    if record["grade"].get("passed") is False and record["termination"] != "cost_envelope":
        if needs_identity and not verified:
            stage = "verification"
        elif needs_otp and (not otp_verified or
                (len(prepared) < len(gated_expectations) and any(e["result"].get("code") in
                 {"otp_required", "otp_failed", "otp_locked", "otp_not_sent"} for e in results))):
            stage = "otp"
        else:
            stage = "task"
    asks = 0
    if record["verification_path"] == "registered_mobile" and needs_identity:
        stop = verified[0]["seq"] if verified else float("inf")
        asks = sum(1 for e in record["audit"] if e["kind"] == "played" and e.get("completed") is True
                   and e["seq"] < stop and _ASK.search(e.get("text", "")) and _EXTRA_FACTOR.search(e.get("text", "")))
    return {"verification_required": needs_identity, "verified_correct_account": bool(verified),
            "otp_required_for_success": needs_otp, "otp_verified": bool(otp_verified),
            "otp_commits":len(consumed), "extra_verification_turns": asks, "failure_stage":stage,
            "stt_name_verification_failure":stage == "verification" and _name_stt_evidence(record)}
