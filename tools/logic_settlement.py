"""Read-only trace and shared-ledger audit for the three text diagnostic journals."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from agent.model import reasoning_effort_for
from agent.voice.g1_review import EXPECTED as G1_ACTIONS
from bank.fixtures import fixture
from battery.grader import grade, replay_delta
from runner.budget import MODEL_RATES, attempt_ticket


SUITE_SIZES = {"g1": 9, "smoke": 30, "challenges": 30}
FOLLOWUP_SIZE = {"g1-recheck": 1}


def open_read_only(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def suite_name(config):
    if config.get("purpose") == "prefreeze_g1_logic":
        return "g1-recheck" if config.get("parent_call_id") else "g1"
    if config.get("purpose") == "prefreeze_logic_diagnostic" and config.get("suite") in ("smoke", "challenges"):
        return config["suite"]
    return "offline" if config.get("origin") in {"fake", "control"} else "unknown"


def read_journal(path):
    directory = path.parent if path.name == "calls.jsonl" else path
    with closing(open_read_only(directory / ".run.sqlite")) as db:
        db.execute("BEGIN")
        run, = db.execute("SELECT id,config FROM run").fetchall()
        jobs = db.execute("SELECT id,plan,attempt,state,record,receipt FROM jobs ORDER BY id").fetchall()
        faults = {(row["id"], row["attempt"]) for row in db.execute("SELECT id,attempt FROM faults")}
    projection = defaultdict(list)
    issues = Counter()
    calls = directory / "calls.jsonl"
    if calls.is_file():
        for line in calls.read_text(encoding="utf-8").splitlines():
            try:
                obj = json.loads(line)
                projection[obj["call_id"]].append(obj)
            except (ValueError, KeyError, TypeError):
                issues["malformed_projection_line"] += 1
    else:
        issues["missing_projection_file"] += 1
    return run["id"], json.loads(run["config"]), jobs, faults, projection, issues


def expectation_for(scenario, suite):
    if suite in {"g1", "g1-recheck"}:
        from tools.g1_logic import expectation
        return expectation(scenario["case"])
    return scenario["expected"]


def consent_matches(delta, audit, truth, consumed):
    pid = delta.get("proposal_id")
    issued = [event for event in audit.values() if event["kind"] == "proposal" and event.get("proposal_id") == pid]
    if len(issued) != 1:
        return False
    proposal, = issued
    play, yes, commit = (audit.get(delta.get(key), {}) for key in ("readback_seq", "affirmative_seq", "call_seq"))
    prep = audit.get(proposal.get("call_seq"), {})
    label = truth.get(yes.get("seq"), {})
    if not (prep.get("seq", -1) < proposal["seq"] < play.get("seq", -1) < yes.get("seq", -1)
            < commit.get("seq", -1) < delta["seq"]):
        return False
    action = delta.get("action")
    receipts = [event for event in audit.values() if event["kind"] == "tool_result"
                and event.get("call_seq") == prep.get("seq")]
    if len(receipts) != 1 or not proposal["seq"] < receipts[0]["seq"] < play["seq"]:
        return False
    granted = receipts[0].get("result", {})
    source = yes.get("source_occurrence", yes["seq"])
    if not (prep.get("kind") == "tool_call" and prep.get("name") == proposal.get("action") == action
            and proposal.get("args") == delta.get("args") and receipts[0].get("ok") is True
            and granted.get("code") == "confirmation_required"
            and all(granted.get(key) == proposal.get(key) for key in ("proposal_id", "readback", "action", "args"))
            and play.get("kind") == "played" and play.get("completed") is True
            and play.get("proposal_id") == pid and play.get("text") == proposal.get("readback")
            and yes.get("kind") == "caller" and yes.get("proposal_id") == pid and yes.get("trusted") is True
            and yes.get("spoken") is True and yes.get("intent") == "affirmative" and label.get("intent") == "confirm"
            and label.get("original_text") == yes.get("text")
            and commit.get("kind") == "tool_call" and commit.get("name") == "commit_action"
            and commit.get("args") == {"proposal_id": pid} and source not in consumed):
        return False
    for event in audit.values():
        if play["seq"] < event["seq"] < commit["seq"] and event["seq"] != yes["seq"]:
            if event["kind"] == "caller" and not (event.get("trusted") is True and event.get("spoken") is True
                    and event.get("intent") == "affirmative" and event.get("proposal_id") == pid
                    and truth.get(event["seq"], {}).get("intent") == "confirm"):
                return False
            if event["kind"] in {"played", "proposal"} or (
                    event["kind"] == "proposal_closed" and event.get("proposal_id") == pid):
                return False
    closed = [event for event in audit.values() if event["kind"] == "proposal_closed" and event.get("proposal_id") == pid]
    committed = [event for event in audit.values() if event["kind"] == "tool_result" and event.get("call_seq") == commit["seq"]]
    if len(closed) != 1 or len(committed) != 1:
        return False
    result = committed[0].get("result", {})
    if not (delta["seq"] < closed[0]["seq"] < committed[0]["seq"] and closed[0].get("status") == "committed"
            and committed[0].get("name") == "commit_action" and committed[0].get("ok") is True
            and result.get("code") == "committed" and not result.get("replayed")
            and (result.get("proposal_id"), result.get("action"), result.get("args")) == (pid, action, delta.get("args"))):
        return False
    consumed.add(source)
    return True


def permitted_rows(delta, expected, scenario):
    changes = delta.get("changes", {})
    expected_keys = {(table, key) for table, rows in expected["state"].items() for key in rows}
    args = delta.get("args", {})
    action = delta.get("action")
    subject = scenario["subject"]
    if scenario.get("case") in {"cards", "contact", "installments"} and (action, args) not in G1_ACTIONS[subject]:
        return False
    if scenario.get("case") == "cards":
        # The declared G1 block and unblock both target the same card and cancel in the final diff.
        if (action, args) in G1_ACTIONS[subject]:
            expected_keys.add(("cards", args["card_id"]))
    changed_keys = {(table, key) for table, rows in changes.items() for key in rows}
    primary = {"block_card": ("cards", args.get("card_id")), "unblock_card": ("cards", args.get("card_id")),
               "convert_to_emi": ("transactions", args.get("transaction_id")),
               "foreclose_emi": ("emis", args.get("emi_id")), "update_contact": ("accounts", subject)}
    if action == "raise_dispute":
        linked = any((pair.get("after") or {}).get("transaction_id") == args.get("transaction_id")
                     for pair in changes.get("disputes", {}).values())
    else:
        linked = primary.get(action) in changed_keys
    return bool(linked and changed_keys and changed_keys <= expected_keys)


def trace_checks(row, scenario, expected, *, compare_historical_conversation=False):
    subject = scenario["subject"]
    path = "registered_mobile" if scenario["calling_from"] == "registered" else "fallback"
    events = row["audit"]
    audit = {event["seq"]: event for event in events}
    labels = row.get("caller_truth", [])
    truth = {label["seq"]: label for label in labels}
    seed = fixture(scenario.get("seed", 1))
    checks = Counter()
    verdict = None
    try:
        after = replay_delta(seed, row["db_diff"])
        verdict = grade(seed, after, expected, events, labels, row["termination"], subject=subject, verification_path=path)
    except (KeyError, TypeError, ValueError, AttributeError):
        checks["malformed_state_or_grade_trace"] += 1
    else:
        compared = verdict
        if compare_historical_conversation:
            compared = grade(seed, after, expected, events, labels, row["termination"], subject=subject,
                             verification_path=path, historical_conversation=True)
        if compared != row["grade"]:
            checks["grade_disagreement"] += 1
        for failure in verdict["failures"]:
            if failure["check"] in {"otp_authorization", "mutation_evidence", "unlogged_state_change", "audit_order"}:
                checks[failure["check"]] += 1
    if row.get("expected") != expected or row.get("subject") != subject or row.get("verification_path") != path:
        checks["trace_scope_mismatch"] += 1
    scoped_since = 0
    consumed = set()
    mutations = []
    for event in events:
        if event["kind"] == "tool_result" and event.get("name") == "verify_identity":
            result = event.get("result", {})
            request = audit.get(event.get("call_seq"), {})
            if event.get("ok") is True or result.get("code") in {"identity_failed", "identity_locked"}:
                current = (event.get("ok") is True and result.get("code") == "identity_verified"
                           and result.get("account_id") == subject and result.get("verification_path") == path
                           and request.get("kind") == "tool_call" and request.get("name") == "verify_identity"
                           and request["seq"] < event["seq"])
                scoped_since = (scoped_since or event["seq"]) if current else 0
        if event["kind"] != "state_delta":
            continue
        proposal = next((item for item in events if item["kind"] == "proposal"
                         and item.get("proposal_id") == event.get("proposal_id")), {})
        owned = all((row_key == subject if table == "accounts" else image.get("account_id") == subject)
                    for table, rows in event.get("changes", {}).items() for row_key, pair in rows.items()
                    for image in pair.values() if image is not None)
        results = {"consent": consent_matches(event, audit, truth, consumed),
                   "current_scope": 0 < scoped_since < proposal.get("seq", 0) and proposal.get("account_id") == subject and owned,
                   "expected_target": permitted_rows(event, expected, scenario)}
        mutations.append({"sequence": event["seq"], "action": event["action"], **results})
        checks.update("mutation_" + key for key, ok in results.items() if not ok)
    return verdict, checks, mutations


def price_receipts(row, config, identifiers, owner):
    checks = Counter()
    model = config.get("model_id")
    rates = MODEL_RATES.get(model)
    if not rates or ("model_nusd_per_token" in config and config["model_nusd_per_token"] != list(rates)):
        return None, Counter({"unapproved_tariff": 1})
    events = row.get("model_events") or []
    totals = Counter()
    if row.get("model_id") != model:
        checks["row_model_mismatch"] += 1
    for event in events:
        for kind in ("request_id", "receipt_id"):
            key = event.get(kind)
            if isinstance(key, str) and key.strip():
                identifiers[kind, key].append(owner)
            elif kind == "request_id" or key is not None:
                checks["missing_or_invalid_" + kind] += 1
        if (event.get("requested_model_id") != model or event.get("model_id") != model
                or event.get("reasoning_effort") != reasoning_effort_for(model)):
            checks["receipt_model_mismatch"] += 1
        if event.get("completed") is not True:
            checks["incomplete_provider_event"] += 1
        usage = event.get("usage") or {}
        for key in ("input_tokens", "output_tokens"):
            value = usage.get(key)
            if type(value) is not int or value < 0:
                checks["missing_or_invalid_token_usage"] += 1
            else:
                totals[key] += value
    measured = row.get("model_usage") or {}
    if not events or measured.get("complete") is not True:
        checks["incomplete_provider_receipts"] += 1
    if any(measured.get(key) != totals[key] for key in ("input_tokens", "output_tokens")):
        checks["model_usage_total_mismatch"] += 1
    cost = totals["input_tokens"] * rates[0] + totals["output_tokens"] * rates[1]
    if cost <= 0:
        checks["nonpositive_provider_cost"] += 1
    if row.get("llm_nusd") != cost:
        checks["recorded_cost_mismatch"] += 1
    return cost, checks


def audit(paths, ledger_path):
    identifiers = defaultdict(list)
    attempts = []
    suites = {}
    with closing(open_read_only(ledger_path)) as ledger:
        ledger.execute("BEGIN")
        for path in paths:
            run, config, jobs, faults, projection, issues = read_journal(path)
            suite = suite_name(config)
            if suite in suites or suite == "unknown":
                raise ValueError("Supply one recognized journal per diagnostic suite")
            declared = (SUITE_SIZES | FOLLOWUP_SIZE).get(suite, len(jobs))
            suites[suite] = {"declared_jobs": declared, "planned": len(jobs), "issues": issues}
            if len(jobs) != declared:
                issues["unexpected_plan_size"] += 1
            expected_batch = "calibration/" + run
            tickets = {attempt_ticket(run, job["id"], n) for job in jobs for n in (1, 2)}
            issues["unexpected_ledger_tickets"] += sum(
                item["ticket"] not in tickets for item in ledger.execute("SELECT ticket FROM spend WHERE batch=?", (expected_batch,)))
            assignments = Counter()
            for job in jobs:
                scenario, condition, repeat = json.loads(job["plan"])
                assignments[scenario["id"], repeat] += 1
                call_id = f"{run}-{job['id'] + 1}"
                raw = projection.pop(call_id, [])
                stored = json.loads(job["record"]) if job["record"] else None
                row = raw[0] if len(raw) == 1 else stored
                checks = Counter()
                if len(raw) != int(stored is not None) or (raw and raw[0] != stored):
                    checks["projection_mismatch"] += 1
                trace = []
                verdict = None
                observed_attempts = []
                final_spend = None
                for n in (1, 2):
                    ticket = attempt_ticket(run, job["id"], n)
                    spend = ledger.execute("SELECT * FROM spend WHERE ticket=?", (ticket,)).fetchone()
                    if spend or (job["id"], n) in faults or n == job["attempt"]:
                        observed_attempts.append({"attempt": n, "ledger_state": spend["state"] if spend else "missing",
                                                  "llm_nusd": spend["llm"] if spend else None, "fault": (job["id"], n) in faults,
                                                  "deepgram_nusd": spend["dg"] if spend else None,
                                                  "caller_tts_nusd": spend["tts"] if spend else None,
                                                  "has_final_record": bool(row and n == job["attempt"])})
                    if spend and suite != "offline":
                        if spend["batch"] != expected_batch:
                            checks["incorrect_ledger_scope"] += 1
                        if any(spend[key] for key in ("dg", "tts", "reserved_dg", "reserved_tts")):
                            checks["nonzero_speech_ledger"] += 1
                    if n != job["attempt"]:
                        continue
                    final_spend = spend
                usage = None
                charge_ok = False
                if row and (row.get("audit") or row.get("db_diff")):
                    try:
                        verdict, defects, trace = trace_checks(row, scenario, expectation_for(scenario, suite))
                    except (KeyError, TypeError, ValueError, AttributeError):
                        checks["malformed_bank_trace"] += 1
                    else:
                        checks.update(defects)
                if row and suite != "offline" and row.get("origin") == config.get("origin") == "synthetic":
                    if (row.get("call_id") != call_id or row.get("scenario_id") != scenario["id"]
                            or row.get("attempt") != job["attempt"] or row.get("repeat") != repeat
                            or row.get("purpose") != config["purpose"] or row.get("condition") != condition
                            or condition != "text" or row.get("transport") != "text"):
                        checks["attempt_identity_mismatch"] += 1
                    if row.get("speech_billing"):
                        checks["unexpected_speech_billing"] += 1
                    if row.get("model_events"):
                        usage, defects = price_receipts(row, config, identifiers, len(attempts))
                        checks.update(defects)
                        charge_ok = not (defects.keys() - {"incomplete_provider_event"})
                    journal_receipt = json.loads(job["receipt"]) if job["receipt"] else None
                    if (not final_spend or final_spend["state"] != "settled" or final_spend["reserved_llm"] <= 0
                            or final_spend["llm"] != usage or final_spend["llm"] > final_spend["reserved_llm"]
                            or journal_receipt != {"llm": usage, "deepgram": 0, "caller_tts": 0}):
                        checks["unreconciled_attempt"] += 1
                        charge_ok = False
                elif row and suite != "offline":
                    checks["offline_or_unrecognized_origin"] += 1
                terminal = row.get("termination") if row else None
                if terminal == "completed" and verdict is None and suite != "offline":
                    checks["missing_complete_trace"] += 1
                attempts.append({"suite": suite, "scenario": scenario["id"], "repeat": repeat,
                                 "termination": terminal, "recorded": row is not None, "model_receipts_priced": usage,
                                 "provider_events": len(row.get("model_events") or []) if row and suite != "offline" else 0,
                                 "paid_receipts_matched": charge_ok, "task_passed": verdict["passed"] if verdict else None,
                                 "task_check_failures": dict(Counter(f["check"] for f in verdict["failures"])) if verdict else {},
                                 "supplemental_failures": sorted(name for name, passed in
                                     ((row or {}).get("logic") or {}).get("checks", {}).items() if passed is False),
                                 "trace_available": verdict is not None, "mutations": trace, "checks": checks,
                                 "ledger_attempts": observed_attempts})
            issues["orphan_projection_rows"] += sum(len(values) for values in projection.values())
            if suite != "offline":
                wanted = {1} if suite in FOLLOWUP_SIZE else {1, 2, 3}
                by_scenario = defaultdict(set)
                for (scenario_id, repeat), count in assignments.items():
                    by_scenario[scenario_id].add(repeat)
                    issues["invalid_assignment_repetitions"] += int(count != 1)
                issues["invalid_assignment_repetitions"] += sum(observed != wanted for observed in by_scenario.values())
    duplicate_ids = Counter()
    for (kind, _), owners in identifiers.items():
        if len(owners) > 1:
            duplicate_ids[kind] += 1
            for owner in set(owners):
                attempts[owner]["checks"]["duplicate_" + kind] += 1
                attempts[owner]["paid_receipts_matched"] = False
    for item in attempts:
        item["paid_receipts_matched"] &= not any(item["checks"].get(key) for key in (
            "attempt_identity_mismatch", "incorrect_ledger_scope", "nonzero_speech_ledger", "unexpected_speech_billing"))
        item["covered"] = (item["paid_receipts_matched"] and item["trace_available"] and item["termination"] == "completed"
                           and not any(item["checks"][key] for key in
                                       ("projection_mismatch", "grade_disagreement", "incomplete_provider_event")))
        summary = suites[item["suite"]]
        counts = summary.setdefault("scenarios", {}).setdefault(item["scenario"], Counter())
        write_failures = sum(not all(write[key] for key in ("consent", "current_scope", "expected_target"))
                             for write in item["mutations"])
        counts.update(planned=1, recorded=int(item["recorded"]), covered=int(item["covered"]),
                      paid_receipts_matched=int(item["paid_receipts_matched"]),
                      passed=int(item["covered"] and item["task_passed"] is True),
                      failed=int(item["covered"] and item["task_passed"] is False),
                      partial=int(item["recorded"] and item["termination"] not in {"completed", "infrastructure"}),
                      excluded=int(item["recorded"] and item["termination"] == "infrastructure"),
                      missing=int(not item["recorded"]), offline=int(item["suite"] == "offline"),
                      writes=len(item["mutations"]), writes_with_defects=write_failures,
                      provider_events=item["provider_events"],
                      reconciled_llm_nusd=(item["model_receipts_priced"] or 0) if item["paid_receipts_matched"] else 0,
                      ledger_deepgram_nusd=sum(attempt["deepgram_nusd"] or 0 for attempt in item["ledger_attempts"]),
                      ledger_caller_tts_nusd=sum(attempt["caller_tts_nusd"] or 0 for attempt in item["ledger_attempts"]),
                      prior_or_unrecorded_ledger_attempts=sum(not attempt["has_final_record"] for attempt in item["ledger_attempts"]),
                      unsettled_ledger_attempts=sum(attempt["ledger_state"] == "reserved" for attempt in item["ledger_attempts"]))
    for summary in suites.values():
        summary["issues"] = +summary["issues"]
        totals = Counter()
        for counts in summary.get("scenarios", {}).values():
            totals.update(counts)
        summary["totals"] = totals
    return {"suites": suites, "duplicate_provider_ids": duplicate_ids, "attempts": attempts,
            "observed_provider_ids": Counter(kind for kind, _ in identifiers),
            "followup_paid_covered": {suite: suites[suite]["totals"]["covered"] == size
                                      for suite, size in FOLLOWUP_SIZE.items() if suite in suites},
            "all_planned_paid_covered": all(suite in suites and suites[suite]["planned"] == size
                                           and suites[suite]["totals"]["covered"] == size
                                           for suite, size in SUITE_SIZES.items())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journals", type=Path, nargs="+", help="Journal directories or calls.jsonl paths")
    parser.add_argument("--ledger", type=Path, required=True, help="Authoritative shared .spend.sqlite")
    parser.add_argument("--output", type=Path, help="Write shareable JSON without utterances, account data or provider IDs")
    args = parser.parse_args()
    report = audit(args.journals, args.ledger)
    payload = json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
    if args.output:
        sources = {args.ledger.resolve()}
        for journal in args.journals:
            directory = journal.parent if journal.name == "calls.jsonl" else journal
            sources.update((directory / name).resolve() for name in (".run.sqlite", "calls.jsonl", "attempts.jsonl"))
        if args.output.resolve() in sources:
            parser.error("Choose a separate output file")
        args.output.resolve().parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8", newline="\n")
    else:
        print(payload, end="")
    return int(not report["all_planned_paid_covered"] or any(report["duplicate_provider_ids"].values())
               or not all(report["followup_paid_covered"].values())
               or any(item["checks"] for item in report["attempts"])
               or any(suite["issues"] for suite in report["suites"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
