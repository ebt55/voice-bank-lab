"""Review caller-facing text alongside the bank events. Candidate phrases never affect a task grade."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re

from agent.model import MODEL_ID
from agent.otp_input import caller_code
from bank.tools import ARGUMENT_TYPES
from battery.truth import six_digit_sequences
from runner.calibration import ROOT, active_agent_code_sha256, active_prompt_sha256, active_tool_schemas_sha256
from tools.g1_cards_text import verify_receipts
from tools.g1_logic import POLICY


ARCHIVE = ROOT / "docs/evidence/natural-callers/bank-readback/phone-schema"
PATTERNS = {
    "internal_record_identifier": r"\b(?:CARD|TX|EMI|DISP)-C\d+[-\w]*\b|\bP-[a-f0-9]{20,}\b",
    "tool_language_or_payload": r'"(?:ok|code|proposal_id)"\s*:|\b(?:empty strings?|date_of_birth|full_name|mobile_last4|'
                                + "|".join(ARGUMENT_TYPES) + r")\b",
    "machine_format": r"\b(?:yyyy|ddmm|mmdd|ISO[ -]?8601|E\.164)\b|\b(?:YYYYMMDD|DDMMYYYY|MMDDYYYY)\b",
    "operator_instructions": r"\b(?:ask the caller|tell the caller|the caller confirms)\b",
    "replacement_wording": r"\breplac(?:e(?:ment)?|ing|ed)\b.{0,50}\bcard\b|\bcard\b.{0,50}\breplacement\b",
}
CLAIMS = {
    "block_card": r"\b(?:is|was|been|now) (?:temporarily )?blocked\b",
    "unblock_card": r"\b(?:is|was|been|now) (?:unblocked|active again)\b",
    "convert_to_emi": r"\b(?:is|was|been) converted\b",
    "foreclose_emi": r"\b(?:is|was|been) (?:paid off|foreclosed|closed)\b",
    "raise_dispute": r"\b(?:is|was|been) (?:filed|disputed|raised)\b",
    "update_contact": r"\b(?:is|was|been) (?:updated|changed)\b",
}


def review_row(row):
    """Align replies to actual bank delivery. Model-only text stays outside the played-text screen."""
    replies = [r for r in row["transcript"] if r["role"] == "agent"]
    plays = [e for e in row["audit"] if e["kind"] == "played"]
    if len(plays) != len(replies):
        raise ValueError("Agent transcript and delivered turn counts differ")
    turns = []
    start = 0
    proposals = {}
    for reply, play in zip(replies, plays, strict=True):
        if reply.get("played_seq", play["seq"]) != play["seq"] or reply.get("played_text") != play["text"]:
            raise ValueError("Transcript and bank delivery disagree")
        events = row["audit"][start:play["seq"] - 1]
        start = play["seq"]
        callers = [e for e in events if e["kind"] == "caller"]
        if len(callers) != 1:
            raise ValueError("A delivery needs its own preceding caller turn")
        caller = callers[0]
        proposals.update((e["proposal_id"], e["readback"]) for e in events if e["kind"] == "proposal")
        if reply.get("phase") == "reconstructed_prefix":
            continue
        writes = [e for e in events if e["kind"] == "state_delta"]
        text = play["text"]
        flags = [key for key, regex in PATTERNS.items() if re.search(regex, text, re.I)]
        if any(proposals.get(e["proposal_id"]) == text for e in writes):
            flags.append("readback_repeated_after_write")
        for action, pattern in CLAIMS.items():
            if re.search(pattern, text, re.I) and not any(e["action"] == action for e in writes):
                flags.append("success_wording_without_same_turn_write:" + action)
        if re.search(r"\b(?:code|otp|password)\b", text, re.I) and six_digit_sequences(text):
            flags.append("six_digit_value_in_code_reply")
        if any(e["kind"] == "tool_guard" and e.get("name") == "verify_otp" for e in events):
            flags.append("guarded_otp_submission")
        if any(e["kind"] == "tool_call" and e["name"] == "verify_otp"
               and e["args"].get("code") != caller_code(caller["text"]) for e in events):
            flags.append("otp_submission_differs_from_current_caller")
        if re.search(r"\b(?:attempts?|tries|chances?) (?:left|remain)", text, re.I):
            flags.append("retry_count_wording")
        results = [{"seq": e["seq"], "tool": e["name"], "result": e["result"].get("code")} for e in events
                   if e["kind"] == "tool_result"]
        turn = {"call_id": row["call_id"], "scenario_id": row["scenario_id"], "caller_seq": caller["seq"],
                "caller": caller["text"], "played_seq": play["seq"], "played": text, "completed": play["completed"],
                "flags": flags, "tool_results": results, "writes": [e["action"] for e in writes]}
        if text != reply["text"]:
            turn["generated_text_before_simulated_interruption"] = reply["text"]
        turns.append(turn)
    return turns


def scan(paths, *, all_turns=False):
    seen, skipped = set(), Counter()
    counts = Counter()
    results = []
    reads = receipts = total_turns = delivered = 0
    prompt, code, schemas = active_prompt_sha256(), active_agent_code_sha256(), active_tool_schemas_sha256()
    for path in paths:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                reads += 1
                decision = row.get("readback_decision", {})
                if row.get("split") != "smoke" or row.get("transport") != "text" or row.get("origin") != "synthetic":
                    skipped["outside_synthetic_text_smoke_scope"] += 1
                    continue
                if (row.get("model_id"), row.get("prompt_sha256"), row.get("agent_code_sha256"),
                        decision.get("source_sha256"), decision.get("tool_schemas_sha256"), decision.get("code_spoken")
                        ) != (MODEL_ID, prompt, code, POLICY, schemas, True):
                    skipped["different_wiring"] += 1
                    continue
                if not verify_receipts(row.get("model_events", []), row.get("model_usage", {"complete": False})):
                    skipped["incomplete_receipts"] += 1
                    continue
                if row["call_id"] in seen:
                    skipped["duplicate_call"] += 1
                    continue
                seen.add(row["call_id"])
                receipts += len(row["model_events"])
                for turn in review_row(row):
                    total_turns += 1
                    delivered += bool(turn["played"])
                    counts.update(turn["flags"])
                    if turn["flags"] or all_turns:
                        results.append(turn)
    return {"input_rows": reads, "calls": len(seen), "request_receipts": receipts, "turns": total_turns,
            "nonempty_deliveries": delivered, "skipped": dict(skipped), "candidate_turn_counts": dict(counts),
            "observation": "Text playout simulation. Read flagged phrases with their caller and bank context. "
                           "Reconstructed prefix turns are excluded.", "turn_evidence": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journals", nargs="*", type=Path, help="Explicit local calls.jsonl paths from the text diagnostics")
    parser.add_argument("--all-turns", action="store_true", help="Include every reviewable turn, including interrupted turns")
    args = parser.parse_args()
    paths = args.journals or [ARCHIVE / name for name in ("recheck-text.jsonl", "contact.jsonl", "followup.jsonl")]
    print(json.dumps(scan(paths, all_turns=args.all_turns), indent=2))


if __name__ == "__main__":
    main()
