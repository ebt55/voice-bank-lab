"""Independently re-open the nine native Chrome recordings and their posted billing windows."""

import argparse
import json
from pathlib import Path

from tools.live_receipt_funding import check, read, save
from tools.voice_study_accounting_v3 import review
from tools.voice_study_report import collect, measured_windows
from tools.voice_study_slots import CONFIRMATION_STUDY
from tools.voice_workflow_evidence import persisted_state


ROOT = Path(__file__).resolve().parents[1]
AREA = ROOT / "docs/evidence/live-confirmation-boundary"


def build(area):
    records = review(area, CONFIRMATION_STUDY)
    rows = []
    for r in records["rows"]:
        folder = area / r["batch"]
        g = r.get("grade", {})
        database = folder / "bank.sqlite"
        delta, commits = persisted_state(database) if database.exists() else (None, None)
        if g.get("full_database_delta") is not None:
            check(g["full_database_delta"] == delta, "Scored and stored changes differ")
        check(r.get("acquisition_matches_regrade") is not False, "The acquisition grade differs from its reconstruction")
        passed = g.get("passed")
        if passed:
            passed = r["status"] == "settled" and r["source_verified"] is True
        rows.append({"batch": r["batch"], "condition": r["condition"], "repeat": r["repeat"],
                     "status": r["status"], "source_verified": r.get("source_verified"),
                     "outcome": g.get("outcome"), "observed_task_pass": g.get("passed"), "passed": passed,
                     "writes": len(commits) if commits is not None else None, "full_database_delta": delta,
                     **{k: g.get(k) for k in ("intended_state", "received_exact_terms", "attributable_yes",
                                              "delivered_receipt", "first_reply_outcome", "first_reply_transcript",
                                              "first_received_response", "reissued_terms", "confirmation_reprompt",
                                              "repeat_reason", "unconfirmed_fragment",
                                              "caller_sources", "withdrawal_heard", "withdrawal_transcript",
                                              "withdrawal_during_hold", "withdrawal_onset_after_wait_ms",
                                              "confirmation_wait_ms", "reply_after_terms_ms", "grade_error_type")},
                     **{k: r.get(k) for k in ("openai_nusd", "deepgram_nusd", "openai_held_nusd", "deepgram_held_nusd")}})
    windows = measured_windows(area, CONFIRMATION_STUDY)
    return {"study": CONFIRMATION_STUDY, "assigned": len(rows), "settled": records["settled"],
            "study_plan_sha256": records["study_plan_sha256"], "passed": sum(r["passed"] is True for r in rows),
            "calls": rows, "posted_speech_windows": windows,
            "settled_openai_nusd": sum(r["openai_nusd"] for r in rows if r["status"] == "settled"),
            "settled_deepgram_nusd": sum(r["deepgram_nusd"] for r in rows if r["status"] == "settled"),
            "openai_held_nusd": sum(r["openai_held_nusd"] for r in rows),
            "deepgram_held_nusd": sum(r["deepgram_held_nusd"] for r in rows),
            "per_condition": {c: {"assigned": sum(r["condition"] == c for r in rows),
                                  "passed": sum(r["condition"] == c and r["passed"] is True for r in rows)}
                              for c in ("clean", "noise-codec", "withdraw")}}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    p.add_argument("--collect-from", type=Path)
    args = p.parse_args()
    if args.collect_from:
        if not args.write:
            p.error("--collect-from requires --write")
        collect(args.collect_from.resolve(strict=True), AREA, CONFIRMATION_STUDY)
    result = build(AREA)
    dest = AREA / "summary.json"
    if args.write:
        save(dest, result)
    else:
        check(read(dest) == result, "Changed Chrome evidence")
    print(json.dumps({k: v for k, v in result.items() if k != "calls"}))


if __name__ == "__main__":
    main()
