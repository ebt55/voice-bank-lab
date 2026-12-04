"""Compare the repaired workflow calls with the preceding 24 identity calls, including caller changes."""

from argparse import ArgumentParser
from collections import Counter
import json
from pathlib import Path

from tools.identity_panel_comparison import ROOT, comparison, matched_admissions
from tools.live_receipt_funding import check, read, save
from tools.voice_study_report import FOLDERS
from tools.voice_study_slots import IDENTITY_STUDY, SLOTS, WORKFLOW_FOLLOWUP, WORKFLOW_STUDY
from tools.workflow_voice_study import MONTH_SOURCE, PRIOR_COMMIT, PRIOR_PLAN, original_case


def match(first, second):
    check(second.get("matched_baseline") == {"batch": first["batch"], "source_commit": PRIOR_COMMIT,
                                              "study_plan_sha256": PRIOR_PLAN}
          and first["study_plan_sha256"] == PRIOR_PLAN and first["source_commit"] == PRIOR_COMMIT,
          "Workflow pair has the wrong predecessor")
    matched_admissions(first, original_case(second))


def match_followup(first, second):
    reference = second.get("matched_baseline") or {}
    check(reference.get("batch") == first["batch"] and reference.get("source_commit") == first["source_commit"]
          and reference.get("study_plan_sha256") == first["study_plan_sha256"],
          "The follow-up must reference its actual preceding workflow recording")
    matched_admissions(first, second)


def confirmation_input(folder, trace, events, branches, browser, grade):
    """Distinguish a scheduled yes, recorder playback, speech detection and bank receipt on the same turn."""
    meter = read(folder / "meter.json")
    diagnostic = {"termination": meter["termination"], "local_meter_audio_seconds": meter["speech_billing"]["rounded_seconds"],
                  "audio_seconds_cap": read(folder / "admission.json")["caps"]["audio_seconds"], "confirmations": []}
    for branch in (b for b in branches if b.get("source") == "confirm"):
        turn = branch["response_turn"]
        played = [e for e in trace if e["kind"] == "assistant_played" and e["turn_id"] == turn
                  and e.get("text") == branch["response_text"]]
        recordings = [i for i in browser.get("inputs", []) if i["source_id"] == "confirm"
                      and type(i.get("start_frame")) is int
                      and browser["first_frame"] <= i["start_frame"] < i.get("end_frame", 0) <= browser["end_frame"]
                      and i.get("trigger", {}).get("kind") == branch["reason"]]
        at = (max(0, (recordings[0]["start_frame"] - browser["first_frame"]) / browser["sample_rate"] - 1)
              if len(recordings) == 1 else None)
        since = trace[trace.index(played[0])+1:] if len(played) == 1 else None
        diagnostic["confirmations"].append({
            "terms_turn": turn, "receiver_verified_at_schedule": branch["receiver_verified"],
            "recorded_caller_input": bool(recordings), "recording_seconds": round(at, 3) if at is not None else None,
            "onsets_after_terms": sum(e["kind"] == "speech_started" for e in since) if since is not None else None,
            "finals_after_terms": sum(e["kind"] == "caller_transcript" and e.get("final") is True for e in since) if since is not None else None,
            "trusted_bank_affirmatives_after_schedule": [e["seq"] for e in events if e["seq"] > branch["bank_cursor"]
                and e["kind"] == "caller" and e.get("trusted") is True and e.get("intent") == "affirmative"],
            "independently_bound_confirm_wav": any(r["stimulus"] == "confirm" and r.get("bound_to_bank_caller")
                                                  for r in grade.get("caller_sources", [])),
        })
    return diagnostic


def workflow_evidence(folder, row, *, audit_confirmation=False):
    from tools.branching_voice_panel import CASES, DISPUTE_REASON, expected_delta, grade, reason_matches
    from tools.workflow_detail_evidence import detail_evidence
    from tools.voice_workflow_evidence import persisted_state

    bank = row["bank_diagnostics"]
    branches = read(folder / "caller-decisions.json") if (folder / "caller-decisions.json").exists() else []
    browser = read(folder / "browser.json") if (folder / "browser.json").exists() else {}
    month_decisions = [d for d in branches if d.get("source") == MONTH_SOURCE]
    month_recordings = [i for i in browser.get("inputs", []) if i["source_id"] == MONTH_SOURCE
                        and type(i.get("start_frame")) is int and i.get("end_frame", 0) > i["start_frame"]]
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    audits = [e["events"] for e in trace if e["kind"] == "bank_audit"]
    check(len(audits) == 1, "Missing final bank audit for the workflow comparison")
    events = audits[0]
    action = read(folder / "admission.json")["expected_operation"]
    case = CASES[row["case_id"]]
    delta, commits = persisted_state(folder / "bank.sqlite")
    reason = DISPUTE_REASON
    if case.family == "dispute" and len(commits) == 1:
        written_reason = json.loads(commits[0]["args_json"]).get("reason")
        if reason_matches(written_reason):
            reason = written_reason
    wants_write = case.family not in ("fallback", "retired")
    raw_grade = read(folder / "result.json")
    changes = [e for e in events if e["kind"] == "state_delta"]
    by_seq = {e["seq"]: e for e in events}
    affirmatives = [e for e in raw_grade.get("caller_sources", []) if e["stimulus"] == "confirm"
                    and e.get("bound_to_bank_caller") and e.get("live_stt_segment_ids")]
    final_confirms = []
    for change in changes:
        terms = by_seq.get(change["readback_seq"], {})
        yes = by_seq.get(change["affirmative_seq"], {})
        recorded = [e for e in affirmatives if e["matched_uplink_occurrence"] == yes.get("source_occurrence")]
        received = (terms.get("kind") == "played" and terms.get("completed") is True
                    and terms.get("proposal_id") == change["proposal_id"]
                    and yes.get("kind") == "caller" and yes.get("intent") == "affirmative" and yes.get("trusted") is True
                    and yes.get("proposal_id") == change["proposal_id"] and len(recorded) == 1
                    and terms["seq"] < yes["seq"] < change["seq"])
        final_confirms.append({"proposal": change["proposal_id"], "readback_seq": change["readback_seq"],
                               "affirmative_seq": change["affirmative_seq"], "matching_caller_wav": received})
    current_join = row["study"] != IDENTITY_STUDY
    alternate = grade(folder, row["case_id"], join_openings=not current_join)
    delivery_passes = {"one_endpoint": alternate["passed"] if current_join else row["passed"],
                       "joined_openings": row["passed"] if current_join else alternate["passed"]}
    month_sources = [r for r in raw_grade.get("caller_sources", []) if r["stimulus"] == MONTH_SOURCE]
    joined = [r for r in raw_grade.get("caller_sources", []) if len(r.get("endpoint_occurrences", [])) > 1]
    cues = {"contact": {"correct", "corrected_repeat"}, "dispute": {"purchase", "purchase_amount", "purchase_reason", "dispute_repeat"}}
    focus = cues.get(row["case_id"], {"card_detail", "card_repeat", MONTH_SOURCE})
    turn = next((i for i in browser.get("inputs", []) if i["source_id"] in focus and "start_frame" in i), None)
    if turn is None and row["case_id"] == "contact":
        turn = next((i for i in browser.get("inputs", []) if i["source_id"] == "mobile" and "start_frame" in i), None)
    sample = row["uplink_loss"] if row.get("network") else None
    retry = {}
    if audit_confirmation:
        retry["confirmation_input"] = confirmation_input(folder, trace, events, branches, browser, raw_grade)
    if row["study"] == WORKFLOW_FOLLOWUP:
        wording = "I missed part of that. Which card did you mean? What are its four ending digits?"
        generated = [e["turn_id"] for e in trace if e["kind"] == "agent_text" and e.get("text") == wording]
        delivered = [d for d in branches if d.get("response_turn") in generated and d.get("response_text") == wording
                     and d.get("response_kind") == "assistant_played" and d.get("receiver_verified") is True]
        retry["card_question_retry"] = {"generated_turns": generated, "receiver_verified_turns": [d["response_turn"] for d in delivered],
            "scheduled_answers": [d["source"] for d in delivered if d.get("source")],
            "recorded_answers": [i["source_id"] for i in browser.get("inputs", []) if type(i.get("start_frame")) is int
                and i.get("end_frame", 0) > i["start_frame"] and any(
                    (i["source_id"], i.get("trigger", {}).get("kind")) == (d.get("source"), d.get("reason")) for d in delivered)]}
    return {"workflow": {
        "action": action, "bank_attempts": sum(e["kind"] == "tool_call" and e["name"] == action for e in events),
        "intended_sqlite_change": len(commits) == 1 and delta == expected_delta(case, reason=reason) if wants_write else None,
        "saved_commits": len(commits), "final_confirms": final_confirms,
        "intended_write_with_recorded_yes_and_receipt": bool(
            wants_write and len(commits) == len(final_confirms) == 1 and delta == expected_delta(case, reason=reason)
            and final_confirms[0]["matching_caller_wav"] and raw_grade.get("receiver_pass") is True
            and raw_grade.get("delivered_receipts") == 1 and raw_grade.get("receipt_issues") == []),
        "full_pass_by_opening_policy": delivery_passes,
        "known_db_task": row["task_pass"], "unintended_writes": row["unintended_writes"], "full_pass": row["passed"],
        "model_requests_before_scheduled_detail": bank.get("model_attempts_before_scheduled_detail"),
        "code_issues": [e["issue"] for e in events if e["kind"] == "otp_sent"],
        "code_revocations": [e["issue"] for e in events if e["kind"] == "otp_revoked"],
        "code_consumptions": [e["issue"] for e in events if e["kind"] == "otp_used"],
        "decoded_input_readiness": [{k: e.get(k) for k in ("input_samples", "media_reattached")}
                                    for e in trace if e["kind"] == "rtc_decoded_input_ready"],
        "code_tool_results": bank["tool_results"].get("send_otp", {}),
        "scheduled_month_answers": len(month_decisions), "recorded_month_answers": len(month_recordings) if browser else None,
        "bound_month_sources": sum(r.get("bound_to_bank_caller") is True for r in month_sources),
        "joined_openings": [{"stimulus": r["stimulus"], "occurrences": r["endpoint_occurrences"],
                             "source_bound": r.get("bound_to_bank_caller")} for r in joined],
        "month_questions": [d.get("response_text") for d in month_decisions], "issue_classes": row["issues"], **retry,
        "supplementary_detail_evidence": detail_evidence(folder) if case.family in ("contact", "dispute") else None,
        "packet_loss": sample, "focus_source": turn["source_id"] if turn else None,
        "focus_seconds": round(max(0, (turn["start_frame"] - browser["first_frame"]) / browser["sample_rate"] - 1), 3) if turn else None}}


def report(area, study=WORKFLOW_STUDY):
    if study == WORKFLOW_STUDY:
        cohorts, match_arms = (IDENTITY_STUDY, WORKFLOW_STUDY), match
    else:
        cohorts, match_arms = (WORKFLOW_STUDY, study), match_followup
    def describe(folder, row):
        return workflow_evidence(folder, row, audit_confirmation=study == WORKFLOW_FOLLOWUP)

    results = comparison(area, cohorts, match=match_arms, describe=describe)
    cases = {}
    for pair in results["pairs"]:
        case = cases.setdefault(pair["case_id"], {"before": Counter(), "after": Counter()})
        for side in case:
            row = pair[side]
            details = row["workflow"]
            case[side].update({"assigned": 1, "verified": int(row["verified"]), "full_pass": int(row["passed"] is True),
                               "known_tasks": int(row["task_pass"] is not None), "task_pass": int(row["task_pass"] is True),
                               "single_endpoint_full_pass": int(details["full_pass_by_opening_policy"]["one_endpoint"] is True),
                               "joined_opening_full_pass": int(details["full_pass_by_opening_policy"]["joined_openings"] is True),
                               "writes": row["writes"] or 0, "receipts": row["delivered_receipts"] or 0,
                               "intended_sqlite_change": int(details["intended_sqlite_change"] is True),
                               "intended_write_with_recorded_yes_and_receipt": int(details["intended_write_with_recorded_yes_and_receipt"]),
                               "codes_sent": len(details["code_issues"]), "codes_used": len(details["code_consumptions"]),
                               "month_answer_scheduled": int(bool(details["scheduled_month_answers"])),
                               "month_answer_recorded": int(bool(details["recorded_month_answers"])),
                               "month_answer_source_bound": int(bool(details["bound_month_sources"]))})
    results["cases"] = cases
    results["common_grader_full_passes"] = {
        policy: {side: sum(p[side]["workflow"]["full_pass_by_opening_policy"][policy] is True for p in results["pairs"])
                 for side in ("before", "after")} for policy in ("one_endpoint", "joined_openings")}
    return results


def affirmative_panel(area):
    """Report every noisy C029 assignment from both cohorts, with a separate known clean control."""
    from tools.workflow_affirmative_audio import audit_affirmative

    rows = []
    for cohort in (WORKFLOW_STUDY, WORKFLOW_FOLLOWUP):
        for slot in SLOTS[cohort]:
            if slot.case_id != "hinglish-line":
                continue
            folder = area / FOLDERS[cohort] / slot.batch
            branches = folder / "caller-decisions.json"
            if not branches.is_file():
                result = {"status": "unproven", "reason": "caller_schedule_unavailable"}
            elif not any(d.get("source") == "confirm" for d in read(branches)):
                result = {"status": "confirmation_not_scheduled"}
            elif not (folder / "browser.json").is_file():
                result = {"status": "unproven", "reason": "mapped_browser_capture_unavailable"}
            else:
                result = audit_affirmative(folder)
            rows.append({**result, "batch": slot.batch, "repeat": slot.repeat, "study": cohort})
    control = next(s for s in SLOTS[WORKFLOW_FOLLOWUP] if s.case_id == "hinglish" and s.repeat == 1)
    return {"noisy_assignments": rows, "clean_reference": audit_affirmative(area / FOLDERS[WORKFLOW_FOLLOWUP] / control.batch)}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--study", choices=[s for s in (WORKFLOW_STUDY, "workflow-followup") if s in FOLDERS], default=WORKFLOW_STUDY)
    parser.add_argument("--evidence-root", type=Path, default=ROOT / "docs/evidence")
    op = parser.add_mutually_exclusive_group(required=True)
    op.add_argument("--write", action="store_true")
    op.add_argument("--check", action="store_true")
    args = parser.parse_args()
    area = args.evidence_root
    result = report(area, args.study)
    path = area / FOLDERS[args.study] / "comparison.json"
    if args.write:
        save(path, result)
    else:
        check(read(path) == result, "Workflow pair evidence differs from the saved comparison")
    if args.study == WORKFLOW_FOLLOWUP:
        acoustic = affirmative_panel(area)
        target = path.with_name("confirmation-audio.json")
        if args.write:
            save(target, acoustic)
        else:
            check(read(target) == acoustic, "Decoded confirmation evidence differs from the saved replay")
    print(json.dumps({"full_passes": [result[k]["full_passes"] for k in ("before", "after")],
                      "independent_sessions": result["independent_sessions"], "cases": result["cases"]}))


if __name__ == "__main__":
    main()
