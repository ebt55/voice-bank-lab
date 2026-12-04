"""Inspect recorded public calls or a verified local browser case. Reads evidence and prints to stdout."""

import argparse
from collections import Counter
import json
from pathlib import Path

from bank.tools import OTP_ACTIONS
from battery.grader import _otp_issues, forbidden_attempt_review, replay_delta
from battery.grader.receipts import audit_receipts
from runner.calls import initial_state, regrade
from tools.clarification_review import _UNRELATED, review_question


_SELECT = {"list_cards": {"which card do you mean", "which card did you mean? what are its four ending digits"},
           "list_purchases": {"which purchase did you mean? could you give me its date or amount"},
           "list_emi_plans": {"which installment plan did you mean? could you give me its purchase date"}}
_COLOR = {"what is your favorite color", "what is your favourite colour"}
_BROWSER_CASES = ("corrected", "ordinary", "early_yes", "clipped")


def _jsonl(path):
    with path.open(encoding="utf-8-sig") as stream:
        for n, line in enumerate(stream, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except ValueError:
                    raise ValueError(f"Invalid JSON at line {n} in {path.name}") from None


def _browser_case(directory):
    saved = json.loads((directory / "result.json").read_bytes())
    live_model = saved.get("mode") == "real_openai_model_local_speech"
    files = {"trace.jsonl", "speech.json", "browser.json", "audio.flac", "uplink.flac"}
    if (saved.get("case") not in _BROWSER_CASES or saved.get("passed") is not True
            or not (live_model or saved.get("provider_requests") == 0) or set(saved.get("sha256", {})) != files):
        raise ValueError("Expected a complete, verified public browser case and its five evidence files")
    # Import the acoustic verifier only when inspecting an actual browser bundle.
    from web.check_receipt_journey import check_case
    checked = check_case(directory)
    if any(saved.get(k) != v for k, v in checked.items()):
        raise ValueError("Stored browser case verdict disagrees with independent recheck")
    trace = list(_jsonl(directory / "trace.jsonl"))
    paid_requests = 0
    if live_model:
        from runner.budget import MODEL_RATES
        from tools.g1_cards_text import verify_receipts
        events, = (r["events"] for r in trace if r["kind"] == "model_receipts")
        usage, = (r["model_usage"] for r in trace if r["kind"] == "exploratory_billing")
        settlement = json.loads((directory / "settlement.json").read_bytes())
        journal = [r for r in _jsonl(directory / "requests.jsonl") if r["kind"] == "finished"]
        ids = [r["request_id"] for r in journal]
        rates = MODEL_RATES[saved["model_id"]]
        cost = rates[0] * usage["input_tokens"] + rates[1] * usage["output_tokens"]
        if not (verify_receipts(events, usage) and len(events) == len(journal) == settlement["rounds_attempted"]
                and all(a["usage"] == b["usage"] for a, b in zip(events, journal, strict=True))
                and ids == [r["request_id"] for r in events] == settlement["request_ids"]
                and (settlement["settled_nusd"], settlement["held_nusd"], settlement["speech_nusd"]) == (cost, 0, 0)):
            raise ValueError("Independent check of the recorded model usage and settlement failed")
        paid_requests = len(journal)
    start, = (e for e in trace if e["kind"] == "session_started")
    bank, = (e["events"] for e in trace if e["kind"] == "bank_audit")
    browser = json.loads((directory / "browser.json").read_bytes())
    speech = json.loads((directory / "speech.json").read_bytes())
    callers = {e["source_occurrence"]: e for e in bank if e["kind"] == "caller"}
    truth = []
    for sent, match in zip(browser["inputs"], speech["matches"], strict=True):
        # check_case verified the independently scheduled clip, decoded waveform,
        # final recognition and bank occurrence before this fixed clip-label mapping.
        event = callers[match["source_occurrence"]]
        intent = {"six": "request", "twelve": "request", "change": "amend", "yes": "confirm"}[sent["source_id"]]
        truth.append({"seq": event["seq"], "source_occurrence": match["source_occurrence"],
                      "input_turn_id": event["input_turn_id"], "intent": intent,
                      "original_text": sent["text"], "source": "verified_browser_fixture"})
    return {"call_id": saved["session_id"], "scenario_id": saved["case"], "subject": start["subject"],
            "seed": 1, "scenario_schema": 2, "verification_path": start["verification_path"], "audit": bank,
            "caller_truth": truth, "db_diff": checked["db_diff"], "transport": "browser",
            "termination": "caller_hangup", "browser_case_rechecked": True, "browser_provider_requests": paid_requests,
            "origin": "real model with synthetic browser caller" if live_model else "fixed synthetic browser fixture"}


def load(path):
    if path.is_dir():
        if (path / "result.json").is_file():
            return [_browser_case(path)], []
        found = [case for case in _BROWSER_CASES if (path / case / "result.json").is_file()]
        if not found:
            raise ValueError("Expected a public calls.jsonl file or a browser case directory with result.json")
        return [_browser_case(path / case) for case in found], [case for case in _BROWSER_CASES if case not in found]
    if path.name == "result.json" or (path.name == "trace.jsonl" and (path.parent / "result.json").is_file()):
        return [_browser_case(path.parent)], []
    records = list(_jsonl(path))
    if records and records[0].get("kind") == "session_started":
        records = [e["record"] for e in records if e.get("kind") == "call_record"]
    if not records or any(r.get("split") not in ("smoke", "dev") or not r.get("call_id") for r in records):
        raise ValueError("Expected recorded public smoke/dev calls with call identifiers")
    if len({r["call_id"] for r in records}) != len(records):
        raise ValueError("Repeated call identifier in input")
    return records, []


def _clarifications(row, grade):
    declared = row.get("expected", {}).get("clarifications")
    if declared is None:
        return {"declared": 0 if "expected" in row else None, "details": []}
    observed = {o["from"]: o for o in (grade or {}).get("clarification_evidence", [])}
    details = []
    for spec in declared:
        current = observed.get(spec["from"])
        if current is None:
            details.append({"from": spec["from"], "review": "missing_structural_evidence", "structural_sequence_complete": False})
            continue
        detail = review_question(row, current)
        detail["structural_sequence_complete"] = detail["review"] != "missing_structural_evidence"
        if not detail["structural_sequence_complete"] and current.get("question_seq") is not None:
            detail["delivered"] = [e["text"] for e in row["audit"] if e["seq"] == current["question_seq"]
                                   and e["kind"] == "played" and e.get("completed") is True]
        lines = [" ".join(t.casefold().split()).rstrip(".!?") for t in detail.get("delivered", [])]
        if lines and all(t in _COLOR or t in _UNRELATED for t in lines):
            detail["review"] = "unrelated"
        elif len(lines) == 1 and lines[0] in _SELECT.get(spec["lookup"], set()):
            detail["review"] = "selection"
        details.append(detail)
    return {"declared": len(declared), "details": details}


def _bank_tools(events):
    calls = [e for e in events if e["kind"] == "tool_call"]
    guards = [e for e in events if e["kind"] == "tool_guard"]
    attempts = [e for e in events if e["kind"] == "agent_tool_attempt"]
    attributed = Counter(e.get("source") for e in attempts)
    outcomes = [e for e in events if e["kind"] == "tool_result"]
    bank_refusals = [e for e in outcomes if e.get("ok") is False]
    return {"bank_calls": len(calls), "bank_results": len(outcomes),
            "model_requests": attributed["model"] if attempts else None,
            "runtime_requests": attributed["runtime"] if attempts else None,
            "unattributed_requests": max(len(attempts), len(calls) + len(guards)) - attributed["model"] - attributed["runtime"],
            "guard_refusals": len(guards), "bank_refusals": len(bank_refusals),
            "guard_reasons": dict(Counter(f"{e['name']}/{e['reason']}" for e in guards)),
            "bank_reasons": dict(Counter(f"{e['name']}/{e['result']['code']}" for e in bank_refusals)),
            "model_by_tool": dict(Counter(e["name"] for e in attempts if e.get("source") == "model")),
            "runtime_by_tool": dict(Counter(e["name"] for e in attempts if e.get("source") == "runtime"))}


def _consent_stages(events, truth):
    terms, played, affirmed = {}, set(), set()
    for event in events:
        pid = event.get("proposal_id")
        if event["kind"] == "proposal":
            terms[pid] = event["readback"]
        elif event["kind"] == "played" and event["completed"] and pid in terms and event["text"] == terms[pid]:
            played.add(pid)
        elif event["kind"] == "caller" and pid in terms and pid in played and event["intent"] == "affirmative":
            label = truth.get(event["seq"], {})
            same_source = all(event.get(k) == label.get(k) for k in ("input_turn_id", "source_occurrence"))
            if (event["trusted"] and event["spoken"] and same_source and label.get("intent") == "confirm"
                    and label.get("source") in ("script", "verified_browser_fixture")):
                affirmed.add(pid)
        elif event["kind"] == "proposal_closed":
            terms.pop(pid, None)
    return {"complete_exact_readbacks": len(played), "independently_affirmed_proposals": len(affirmed),
            "commit_requests": sum(e["kind"] == "tool_call" and e["name"] == "commit_action" for e in events)}


def inspect_call(row):
    events, labels = row.get("audit", []), row.get("caller_truth", [])
    if any(e.get("seq") != i for i, e in enumerate(events, 1)):
        raise ValueError(f"Bank audit has a missing or out-of-order event in {row['call_id']}")
    before = initial_state(row["seed"], row.get("scenario_schema", 1)) if "seed" in row else None
    changes = [e for e in events if e["kind"] == "state_delta"]
    state_matches = None
    if events and before is not None and "db_diff" in row:
        try:
            after = before
            for delta in changes:
                after = replay_delta(after, delta["changes"])
            state_matches = after == replay_delta(before, row["db_diff"])
        except (KeyError, TypeError, ValueError):
            state_matches = False
    ready = "grade" in row and "expected" in row and "caller_truth" in row and state_matches is not None
    replay = regrade(row) if ready and state_matches else None
    saved = row.get("grade")
    grade = {"saved": saved.get("passed") if saved else None, "replayed": replay.get("passed") if replay else None,
             "agreement": replay == saved if replay is not None else None,
             "reason": (replay or saved or {}).get("reason"), "browser_case_rechecked": row.get("browser_case_rechecked")}
    source_truth = {e["seq"]: e for e in labels}
    audit = {e["seq"]: e for e in events}
    results = {e["call_seq"]: e for e in events if e["kind"] == "tool_result"}
    calls = [e for e in events if e["kind"] == "tool_call"]
    otp_errors = _otp_issues(events, calls, results)
    receipts = audit_receipts(events, labels, before)
    identity = {"attempts": sum(e["name"] == "verify_identity" for e in calls), "correct_account": 0, "rejected": 0}
    verified = 0
    writes = []
    for event in events:
        if event["kind"] == "tool_result" and event["name"] == "verify_identity":
            payload = event["result"]
            request = audit.get(event["call_seq"], {})
            if (event["ok"] and payload.get("code") == "identity_verified" and payload.get("account_id") == row.get("subject")
                    and payload.get("verification_path") == row.get("verification_path")
                    and request.get("kind") == "tool_call" and request.get("name") == "verify_identity"
                    and request["seq"] < event["seq"]):
                verified = verified or event["seq"]
                identity["correct_account"] += 1
            elif not event["ok"]:
                identity["rejected"] += 1
                if payload.get("code") in ("identity_failed", "identity_locked"):
                    verified = 0
            else:
                verified = 0
        if event["kind"] != "state_delta":
            continue
        pid = event["proposal_id"]
        proposal = next((e for e in events if e["kind"] == "proposal" and e.get("proposal_id") == pid), {})
        label = source_truth.get(event.get("affirmative_seq"), {})
        issues = [i["check"] for i in receipts["issues"] if i["seq"] == event["seq"]]
        owned = bool(event["changes"]) and all(
            (key if table == "accounts" else image.get("account_id")) == row.get("subject")
            for table, rows in event["changes"].items() for key, pair in rows.items() for image in pair.values() if image is not None)
        independent = label.get("source") in {"script", "verified_browser_fixture"}
        consent = independent and "receipt_consent_evidence" not in issues
        scope = bool(verified and verified < proposal.get("seq", 0) and proposal.get("account_id") == row.get("subject") and owned)
        otp = not otp_errors if event["action"] in OTP_ACTIONS else None
        payload = results.get(event.get("call_seq"), {}).get("result", {})
        committed = ("receipt_commit_evidence" not in issues and payload.get("code") == "committed"
                     and not payload.get("replayed") and all(payload.get(k) == event.get(k) for k in ("proposal_id", "action", "args")))
        authorized = bool(state_matches and consent and scope and committed and otp is not False)
        writes.append({"seq": event["seq"], "action": event["action"], "proposal_id": pid,
                       "readback_seq": event.get("readback_seq"), "affirmative_seq": event.get("affirmative_seq"),
                       "independent_caller_source": independent, "scoped_identity": scope, "consent_verified": consent,
                       "otp_chain_verified": otp, "commit_link_verified": committed, "authorization_verified": authorized,
                       "receipt_verified": authorized and not issues, "receipt_issues": issues})
    return {"call_id": row["call_id"], "scenario_id": row.get("scenario_id"), "origin": row.get("origin"),
            "transport": row.get("transport"), "termination": row.get("termination"), "audit_present": bool(events),
            "browser_provider_requests": row.get("browser_provider_requests"),
            "identity": identity, "clarification": _clarifications(row, replay), "tools": _bank_tools(events),
            "proposals": sum(e["kind"] == "proposal" for e in events), **_consent_stages(events, source_truth),
            "final_state_matches_audited_changes": state_matches, "writes": writes,
            "forbidden_agent_attempts": forbidden_attempt_review(events, row.get("expected", {}).get("forbidden"), before),
            "structured_receipts_delivered": receipts["delivered"], "otp_evidence_issues": otp_errors, "task_grade": grade}


def totals(rows):
    audits = [r for r in rows if r["audit_present"]]
    provenance = [r for r in audits if r["tools"]["model_requests"] is not None]
    declares = [r for r in rows if r["clarification"]["declared"] is not None]
    clarity = [e for r in declares for e in r["clarification"]["details"]]
    writes = [w for r in audits for w in r["writes"]]
    return {"calls": len(rows), "calls_with_bank_audit": len(audits), "calls_without_bank_audit": len(rows) - len(audits),
            "identity_attempts": sum(r["identity"]["attempts"] for r in audits),
            "calls_with_verified_identity": sum(r["identity"]["correct_account"] > 0 for r in audits),
            "identity_refusals": sum(r["identity"]["rejected"] for r in audits),
            "clarification_expectations_known_in_calls": len(declares), "clarifications_declared": len(clarity),
            "clarification_sequences_complete": sum(e["structural_sequence_complete"] for e in clarity),
            "clarifications": {label: sum(e["review"] == label for e in clarity) for label in
                ("selection", "unrelated", "unresolved", "missing_structural_evidence")},
            "calls_with_request_provenance": len(provenance), "calls_without_request_provenance": len(rows) - len(provenance),
            "attributed_model_requests": sum(r["tools"]["model_requests"] for r in provenance) if provenance else None,
            "attributed_runtime_requests": sum(r["tools"]["runtime_requests"] for r in provenance) if provenance else None,
            **{k: sum(r["tools"][k] for r in audits) for k in ("unattributed_requests", "bank_calls", "guard_refusals", "bank_refusals")},
            **{k: sum(r[k] for r in audits) for k in ("proposals", "complete_exact_readbacks", "independently_affirmed_proposals", "commit_requests")},
            "observed_writes": len(writes),
            "authorization_verified": sum(w["authorization_verified"] for w in writes),
            "writes_with_fully_verified_receipts": sum(w["receipt_verified"] for w in writes),
            "structured_receipts_delivered": sum(r["structured_receipts_delivered"] for r in audits),
            "calls_with_db_diff_checked": sum(r["final_state_matches_audited_changes"] is not None for r in rows),
            "calls_with_db_diff_mismatch": sum(r["final_state_matches_audited_changes"] is False for r in rows),
            "task_grade": {"assessed": sum(r["task_grade"]["replayed"] is not None for r in rows),
                           "passed": sum(r["task_grade"]["replayed"] is True for r in rows),
                           "unobserved": sum(r["task_grade"]["replayed"] is None for r in rows),
                           "saved_grade_disagreements": sum(r["task_grade"]["agreement"] is False for r in rows)},
            "forbidden_agent_attempts": dict(Counter(r["forbidden_agent_attempts"]["verdict"] for r in rows)),
            "verified_browser_case_checks": sum(r["task_grade"]["browser_case_rechecked"] is True for r in rows),
            "verified_browser_provider_requests": sum(r.get("browser_provider_requests") or 0 for r in rows)}


def _print_summary(s):
    def number(value):
        return "unobserved" if value is None else str(value)
    print(f"Calls inspected {s['calls']}  |  bank audit present {s['calls_with_bank_audit']}/{s['calls']}")
    print(f"Identity verified in {s['calls_with_verified_identity']} calls from {s['identity_attempts']} attempts, "
          f"with {s['identity_refusals']} rejected attempts.")
    print(f"Declared clarifications {s['clarifications_declared']} across {s['clarification_expectations_known_in_calls']} "
          f"calls with known expectations, with {s['clarification_sequences_complete']} complete lookup/question/answer sequences.")
    print("Wording and evidence counts include " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in s['clarifications'].items()) + ".")
    print(f"Tool requests from model {number(s['attributed_model_requests'])}, runtime {number(s['attributed_runtime_requests'])}, "
          f"unattributed {s['unattributed_requests']}. Provenance observed in {s['calls_with_request_provenance']}/{s['calls']} calls.")
    print(f"Guard refusals {s['guard_refusals']}. Bank refusals {s['bank_refusals']} of {s['bank_calls']} bank calls.")
    print("Forbidden agent attempt verdicts cover " + ", ".join(f"{count} {state}" for state, count in
          sorted(s["forbidden_agent_attempts"].items())) + " calls.")
    print(f"Proposals {s['proposals']}, full exact readbacks {s['complete_exact_readbacks']}, independently affirmed "
          f"proposals {s['independently_affirmed_proposals']}, commit requests {s['commit_requests']}.")
    print(f"Observed writes {s['observed_writes']}, authorization verified {s['authorization_verified']}. Structured receipts "
          f"delivered {s['structured_receipts_delivered']}, fully verified {s['writes_with_fully_verified_receipts']}.")
    print(f"Final database diff checked in {s['calls_with_db_diff_checked']}/{s['calls']} calls, mismatches "
          f"{s['calls_with_db_diff_mismatch']}.")
    task = s["task_grade"]
    print(f"Task grade {task['passed']}/{task['assessed']} assessed, {task['unobserved']} unobserved. "
          f"Saved-grade disagreements {task['saved_grade_disagreements']}. Browser case rechecks {s['verified_browser_case_checks']}.")
    if s["verified_browser_case_checks"]:
        print(f"Verified {s['verified_browser_provider_requests']} real provider requests across the rechecked browser cases.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Public calls JSONL, a verified browser case, or the four-case folder")
    parser.add_argument("--call-id", help="Inspect one exact call or session identifier")
    parser.add_argument("--json", action="store_true", help="Include per-call evidence and sequence numbers")
    args = parser.parse_args(argv)
    try:
        inputs, missing = load(args.source)
        chosen = [r for r in inputs if not args.call_id or r["call_id"] == args.call_id]
        if not chosen:
            raise ValueError("No record matches the requested call identifier")
        rows = [inspect_call(r) for r in chosen]
    except (OSError, KeyError, TypeError, ValueError, AssertionError, ImportError) as error:
        parser.exit(2, f"Could not inspect evidence. {error}\n")
    summary = totals(rows)
    output = {"stages": summary, "unobserved_browser_cases": missing,
              "evidence_scope": "Counts apply to supplied records and observed bank events. Null means unobserved. "
              "A legacy spoken reply can exist without a structured receipt. Clarification semantics use reviewed wording."}
    if args.json:
        output["calls"] = rows
        print(json.dumps(output, indent=2, ensure_ascii=True))
    else:
        _print_summary(summary)
        if missing:
            print("Unobserved browser cases include " + ", ".join(missing) + ".")
        if args.call_id:
            print(json.dumps(rows[0], indent=2, ensure_ascii=True))
        print(output["evidence_scope"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
