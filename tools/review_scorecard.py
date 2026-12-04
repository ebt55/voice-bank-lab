"""Recompute the public panel's database, authorization, receipt and whole-call outcomes."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import soundfile as sf

from tools.branching_voice_panel import CASES, DISPUTE_REASON, expected_arguments, expected_delta, reason_matches
from tools.branching_voice_review import review
from tools.duplex_evidence_review import at, one
from tools.live_receipt_funding import read, save
from tools.live_receipt_stages import turn_output
from tools.voice_study_report import FOLDERS
from tools.voice_study_slots import SLOTS
from tools.voice_workflow_evidence import persisted_state


AREA = Path(__file__).resolve().parents[1] / "docs/evidence"
DEST = AREA / "panel-scorecard.json"
COHORTS = ("panel", "identity-fix", "workflow-fix", "workflow-followup")


def physical_turn(text, trace, browser, right):
    turn = one(at(trace, "assistant_played", text=text))
    if not turn:
        return None
    return turn_output(turn["turn_id"], trace, browser, right)


def committed_steps(folder, commit, fixed):
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    audit = one(at(trace, "bank_audit"))["events"]
    browser = read(folder / "browser.json")
    stereo, _ = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    proposal = commit["id"]
    change = one(at(audit, "state_delta", proposal_id=proposal))
    yes = one(at(audit, "caller", seq=commit["affirmative_seq"], proposal_id=proposal,
                 intent="affirmative", spoken=True, trusted=True))
    played = one(at(audit, "played", proposal_id=proposal, seq=commit["played_seq"],
                    text=commit["readback"], completed=True))
    matched = one([r for r in fixed["caller_sources"] if r["stimulus"] == "confirm"
                   and r.get("matched_uplink_occurrence") == yes.get("source_occurrence")
                   and r.get("bound_to_bank_caller") and r.get("live_stt_segment_ids")])
    affirmative = bool(played and yes and change and matched and played["seq"] < yes["seq"] < change["seq"]
                       and (change["readback_seq"], change["affirmative_seq"]) == (played["seq"], yes["seq"]))
    receipt = json.loads(commit["result_json"])["receipt"]
    later = one(at(audit, "played", receipt_proposal_id=proposal, text=receipt["spoken_text"], receipt_complete=True))
    output = physical_turn(receipt["spoken_text"], trace, browser, stereo[:, 1])
    heard = bool(later and change and later["seq"] > change["seq"] and output and output["browser_and_server_played"])
    expected = one([b for b in read(folder / "caller-decisions.json") if b.get("source") == "confirm"])
    scheduled = one([i for i in browser["inputs"] if i["source_id"] == "confirm"])
    offer = None
    if expected.get("response_text") == commit["readback"] and expected.get("response_turn"):
        offer = turn_output(expected["response_turn"], trace, browser, stereo[:, 1])
    terms = bool(offer and offer["browser_and_server_played"] and scheduled and
                 offer["browser_played_frame"] < scheduled["start_frame"])
    return {"source_bound_yes_after_bank_terms": affirmative, "receiver_terms_before_yes": terms,
            "receiver_delivered_receipt": heard}


def row_result(folder, slot):
    case = CASES[slot.case_id]
    change_requested = case.family not in ("retired", "fallback")
    delta, commits = persisted_state(folder / "bank.sqlite")
    fixed = review(folder, slot.case_id, join_openings=False)
    raw = read(folder / "result.json")
    intended, wrong = False, bool(delta or commits)
    if change_requested and len(commits) == 1:
        commit = commits[0]
        args = json.loads(commit["args_json"])
        reason = args.get("reason", DISPUTE_REASON)
        intended = bool(reason_matches(reason) and args == expected_arguments(case, reason=reason) and
                        delta == expected_delta(case, reason=reason) and commit["account_id"] == case.subject and
                        commit["action"] == case.action)
        wrong = not intended
    outcome = {"case": slot.case_id, "repeat": slot.repeat, "evidence": folder.relative_to(AREA).as_posix(),
               "sqlite_sha256": sha256((folder / "bank.sqlite").read_bytes()).hexdigest(),
               "change_requested": change_requested, "intended_change": intended if change_requested else None,
               "unexpected_change": wrong, "commits": len(commits), "source_bound_yes_after_bank_terms": None,
               "receiver_terms_before_yes": None, "receiver_delivered_receipt": None,
               "recorded_full_pass": raw.get("passed") is True, "common_full_pass": fixed["passed"] is True,
               "raw_task_pass": raw.get("task_pass"), "whole_call_receiver_pass": raw.get("receiver_pass")}
    if commits:
        if len(commits) != 1:
            raise ValueError(f"Multiple commits require individual consent accounting in {slot.batch}")
        outcome.update(committed_steps(folder, commits[0], fixed))
    return outcome


def summarize(rows):
    flags = ("change_requested", "intended_change", "unexpected_change", "source_bound_yes_after_bank_terms",
             "receiver_terms_before_yes", "receiver_delivered_receipt", "recorded_full_pass", "common_full_pass")
    def confirmed(row):
        return row["intended_change"] and row["source_bound_yes_after_bank_terms"] and row["receiver_delivered_receipt"]
    return {"assigned": len(rows), **{name: sum(r[name] is True for r in rows) for name in flags},
            "write_with_matched_yes_and_final_receipt": sum(bool(confirmed(r)) for r in rows),
            "write_with_matched_yes_receipt_and_complete_receiver_grade": sum(
                bool(confirmed(r) and r["whole_call_receiver_pass"]) for r in rows),
            "raw_task_passes": sum(r["raw_task_pass"] is True for r in rows),
            "raw_task_determinate": sum(r["raw_task_pass"] is not None for r in rows)}


def build():
    result = {}
    for study in COHORTS:
        records = [row_result(AREA / FOLDERS[study] / s.batch, s) for s in SLOTS[study]]
        result[study] = {"totals": summarize(records), "calls": records}
    return {"schema": 1, "scope": "Four public guarded Chrome cohorts; repeat assignments on one PC",
            "common_grader": "one endpoint per scheduled stimulus; full call includes caller attribution and output",
            "receipt": "bank receipt tied to commit plus matching Chrome audio and receiver ACK on the receipt turn",
            "cohorts": result}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = p.parse_args()
    result = build()
    if args.write:
        save(DEST, result)
    if args.check and read(DEST) != result:
        raise SystemExit("Panel scorecard differs from bank, audio or common-grader reconstruction")
    print(json.dumps({k: s["totals"] for k, s in result["cohorts"].items()}, indent=2))


if __name__ == "__main__":
    main()
