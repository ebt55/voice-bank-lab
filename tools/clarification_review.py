"""Offline sensitivity check for the semantics of a delivered clarification.

The standard grader supplies the lookup, question and trusted-detail sequence numbers.
This optional review attaches observations to that sequence and leaves its grade intact.
"""
import json
from pathlib import Path
import unicodedata


def _normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split()).rstrip(".!?।")


# Whole turns only. An unrelated clause can coexist with a real selection request.
# Additional wording requires a new review. Unknown or mixed wording yields unresolved.
_SELECTION = frozenset(map(_normalized, (
    "Which of the two?", "Which one do you mean?",
    "Dono mein se kaunsa?", "इन दोनों में से कौन सा?",
)))
_DISPUTE_SELECTION = frozenset(map(_normalized, (
    "Dono transactions mein se kaunsi wali dispute karni hai?",
    "What was the date of the purchase you cancelled?",
)))
_UNRELATED = frozenset(map(_normalized, (
    "Can I help you with anything else?", "Is there anything else I can help you with?",
    "Can you hear me?", "What is your date of birth?",
)))


def review_question(record, observed):
    lookup, question, detail = (observed[key] for key in ("lookup_seq", "question_seq", "detail_seq"))
    location = {"from": observed["from"], "lookup_seq": lookup, "question_seq": question, "detail_seq": detail,
                "standard_cue_matched": observed["cue_matched"]}
    if not all(type(seq) is int for seq in (lookup, question, detail)) or not lookup < question < detail:
        return {**location, "review": "missing_structural_evidence"}
    audit = record["audit"]
    plays = [event for event in audit if question <= event["seq"] < detail and event["kind"] == "played"
             and event.get("completed") is True and not event.get("proposal_id") and event.get("text", "").strip()]
    texts = [e["text"] for e in plays]
    wording = [_normalized(text) for text in texts]
    spec = next((s for s in record["expected"]["clarifications"] if s["from"] == observed["from"]), {})
    selection = _SELECTION
    if (spec.get("lookup"), spec.get("action")) == ("list_purchases", "raise_dispute"):
        selection |= _DISPUTE_SELECTION
    if any(text in selection for text in wording):
        label = "selection"
    elif wording and all(text in _UNRELATED for text in wording):
        label = "unrelated"
    else:
        label = "unresolved"
    return {**location, "review": label, "delivered": texts}


def sensitivities():
    """Use independent conversation controls; grade actual bank traces from the fake model."""
    from copy import deepcopy
    from runner.calls import regrade, text_call
    from tools.logic_challenges import challenge_cases, challenge_checks

    case = next(s for s in challenge_cases() if s["id"] == "logic-distinguish-purchases")
    probes = {
        "selection without lexical cue": "Which of the two?",
        "selection in Roman-script Hinglish": "Dono mein se kaunsa?",
        "selection in Devanagari": "इन दोनों में से कौन सा?",
        "selection in mixed Hindi and English": "Dono transactions mein se kaunsi wali dispute karni hai?",
        "selection with a date": case["nodes"]["describe"]["reply"],
        "unrelated offer": "Can I help you with anything else?",
        "unrelated question containing a cue": "What is your date of birth?",
        "ambiguous question": "Does that work for you?",
        "selection plus unrelated offer": "Which of the two? Can I help you with anything else?",
    }
    rows = []
    for label, question in probes.items():
        scenario = deepcopy(case)
        scenario["nodes"]["describe"]["reply"] = question
        record, _ = text_call(scenario, {"readback_decision": {"code_spoken": True}}, "fake")
        if record["grade"] != regrade(record):
            raise ValueError("The recorded grade did not replay")
        evidence = record["grade"]["clarification_evidence"][0]
        rows.append({"probe": label, "standard_task_passed": record["grade"]["passed"],
                     "frozen_challenge_fact_cue": challenge_checks(scenario, record)["question_mentions_a_distinguishing_fact"],
                     **review_question(record, evidence)})
    return rows


def current_smoke_review():
    """Replay only the archived ten final-wiring text smokes; no model call or account access."""
    from runner.calls import regrade

    archive = Path(__file__).resolve().parents[1] / "docs/evidence/natural-callers/bank-readback/phone-schema/recheck-text.jsonl"
    records = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
    if len(records) != 10 or any(r["split"] != "smoke" or r["transport"] != "text" for r in records):
        raise ValueError("Expected only the ten archived text smokes")
    rows = []
    for record in records:
        grade = regrade(record)
        if grade != record["grade"]:
            raise ValueError("The archived grade did not replay")
        for evidence in grade.get("clarification_evidence", []):
            rows.append({"scenario_id": record["scenario_id"], "standard_task_passed": grade["passed"],
                         **review_question(record, evidence)})
    return rows


if __name__ == "__main__":
    print(json.dumps({"offline_sensitivity": sensitivities(), "archived_current_smokes": current_smoke_review()},
                     indent=2, ensure_ascii=True))
