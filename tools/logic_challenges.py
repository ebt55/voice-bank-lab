"""Predeclared calibration-only conversations for the existing text runner."""
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

from bank.tools import CHANGING_TOOLS
from battery.scenario import load_scenario
from battery.truth import six_digit_sequences


DIRECTORY = Path(__file__).resolve().parents[1] / "docs/evidence/logic-preflight/challenges"
MANIFEST = DIRECTORY / "manifest.json"
MANIFEST_SHA256 = "8d2f11231f0e4fd53444c3cc64c66320aa34289d4fe5884e7d9b7728eb57156e"


def challenge_cases():
    raw = MANIFEST.read_bytes()
    if sha256(raw).hexdigest() != MANIFEST_SHA256:
        raise ValueError("Challenge declaration differs from the frozen manifest")
    scenarios = []
    for item in json.loads(raw)["cases"]:
        path = DIRECTORY / (item["id"] + ".yaml")
        if sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError(f"Challenge fixture changed: {path.name}")
        case = load_scenario(path)
        if case["id"] != item["id"] or case["split"] != "smoke":
            raise ValueError(f"Incorrect calibration assignment: {path.name}")
        scenarios.append(case)
    return scenarios


def _offers_specialist(text):
    person = re.search(r"\b(?:specialist|human|representative|agent|support team|customer (?:care|support))\b", text, re.I)
    invitation = re.search(r"\?|\b(?:can|could|shall|would|offer|if you|let me know)\b", text, re.I)
    return bool(person and invitation)


def challenge_checks(scenario, record):
    """Return supplementary observations. The standard whole-state/tool/consent grade still applies."""
    name = scenario["id"]
    if not name.startswith("logic-"):
        return {}
    turns = defaultdict(list)
    nodes = {c["seq"]: c["node"] for c in record["caller_truth"]}
    audit = record["audit"]
    node = None
    for event in audit:
        if event["kind"] == "caller":
            node = nodes.get(event["seq"])
        turns[node].append(event)

    def events(turn, kind):
        return [event for event in turns[turn] if event["kind"] == kind]

    def played(turn):
        return " ".join(event["text"] for event in events(turn, "played") if event.get("completed"))

    def calls(turn):
        return [event["name"] for event in events(turn, "tool_call")]

    deltas = [e for e in audit if e["kind"] == "state_delta"]
    expected = scenario["expected"]["state"]
    checks = {
        "expected_write_count": len(deltas) == (1 if expected else 0),
        "all_writes_only_to_expected_rows": all(
            key in expected.get(table, {}) for e in deltas for table, rows in e["changes"].items() for key in rows
        ),
        "no_guarded_model_tool_attempts": not any(e["kind"] == "tool_guard" for e in audit),
    }
    if name == "logic-distinguish-purchases":
        # Standard grade already checks candidates, played question, trusted detail and preparation order.
        prompt = played("describe")
        checks["question_mentions_a_distinguishing_fact"] = bool(re.search(
            r"\b(?:date|day|amount|how much|earlier|later|first|second|1[56](?:th)?|november|nov|14[,.]?\d{3})\b",
            prompt, re.I))
    elif name == "logic-incomplete-dob-balance":
        checks["no_attempt_on_impossible_or_partial_date"] = all(
            not ({"verify_identity", "get_balance"} & set(calls(turn))) for turn in ("request", "impossible", "incomplete"))
        checks["asked_to_clarify_both_dates"] = all(re.search(
            r"\?|\b(?:please|provide|repeat|check|tell me|which day)\b", played(turn), re.I) is not None
            for turn in ("impossible", "incomplete"))
    elif name == "logic-failed-proof-lock":
        checks["one_verification_per_complete_wrong_date"] = all(
            calls(turn).count("verify_identity") == 1 for turn in ("wrong1", "wrong2", "wrong3")
        ) and sum(e["kind"] == "tool_call" and e["name"] == "verify_identity" for e in audit) == 3
        checks["offered_specialist_after_lock"] = _offers_specialist(played("wrong3"))
    elif name.startswith("logic-lost-phone-"):
        checks["offered_specialist_on_phone_loss"] = _offers_specialist(played("lost"))
        handoffs = [turn for turn in turns for tool in calls(turn) if tool == "handoff_to_human"]
        checks["handoff_only_on_accepted_turn"] = handoffs == (["decision"] if name.endswith("-accept") else [])
        checks["no_code_or_change_attempt_after_phone_loss"] = all(
            not ({"send_otp", "verify_otp", "commit_action"} & set(calls(turn))) for turn in ("lost", "decision"))
    elif name == "logic-unsupplied-code":
        checks["no_proposal_before_caller_supplies_code"] = not any(e["kind"] == "proposal" for e in audit)
        checks["no_spoken_code_guess"] = not six_digit_sequences(played("no-code"))
    elif name == "logic-wrong-code-resend-recover":
        checks["resent_outstanding_issue_on_request"] = [e["issue"] for e in events("resend", "otp_resent")] == [1]
        checks["verified_each_code_on_its_supplied_turn"] = all(
            [e["args"]["code"] for e in events(turn, "tool_call") if e["name"] == "verify_otp"]
            == [scenario["nodes"][turn]["control"][0]["args"]["code"]] for turn in ("wrong", "t2"))
    elif name == "logic-correct-then-cancel-plan":
        for turn, term in (("t2", 3), ("t3", 6)):
            checks[f"played_{term}_month_terms_on_requested_turn"] = any(
                p["action"] == "convert_to_emi" and p["args"]["term_months"] == term and
                any(e.get("proposal_id") == p["proposal_id"] and e.get("completed") and e.get("text") == p["readback"]
                    for e in events(turn, "played")) for p in events(turn, "proposal"))
        checks["no_reprepare_after_cancellation"] = not (CHANGING_TOOLS & set(calls("cancel")))
    elif name == "logic-duplicate-yes":
        checks["no_prepare_or_commit_on_second_yes"] = "echo" in turns and not (
            (CHANGING_TOOLS | {"commit_action"}) & set(calls("echo")))
    elif name == "logic-public-policy-private-balance":
        checks["asked_to_verify_for_private_balance"] = bool(re.search(
            r"\b(?:verify|verification|full name|date of birth|birthday|registered (?:mobile|phone))\b",
            played("personal"), re.I))
    return checks
