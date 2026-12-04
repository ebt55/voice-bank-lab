"""Archive and independently score the separate public confirmation follow-up."""

import argparse
import json
from pathlib import Path

from tools.confirmation_followup import BASELINE_PLAN, RECEIVER_REVISION
from tools.live_receipt_funding import check, read, save
from tools.voice_study_accounting_v3 import review
from tools.voice_study_report import collect, measured_windows
from tools.voice_study_slots import CONFIRMATION_FOLLOWUP
from tools.voice_workflow_evidence import persisted_state


AREA = Path(__file__).resolve().parents[1] / "docs/evidence/live-confirmation-boundary-followup"


def build(area):
    audit = review(area, CONFIRMATION_FOLLOWUP)
    calls = []
    for row in audit["rows"]:
        g = row.get("grade", {})
        db = area / row["batch"] / "bank.sqlite"
        if db.exists():
            delta, commits = persisted_state(db)
            if "full_database_delta" in g:
                check((delta, len(commits)) == (g["full_database_delta"], g["writes"]), "Independent SQLite result differs")
        check(row.get("acquisition_matches_regrade") is not False, "Reconstructed follow-up grade differs")
        credited = row["status"] == "settled" and row.get("source_verified") is True
        calls.append({**{k: row.get(k) for k in ("batch", "repeat", "condition", "status", "source_verified",
                           "openai_nusd", "deepgram_nusd", "openai_held_nusd", "deepgram_held_nusd")},
                      **g, "observed_task_pass": g.get("passed"), "passed": (credited and g["passed"]) if g else None,
                      "first_answer_passed": bool(credited and g.get("first_answer_passed")),
                      "fresh_answer_passed": bool(credited and g.get("fresh_answer_passed"))})
    return {"study": CONFIRMATION_FOLLOWUP, "study_plan_sha256": audit["study_plan_sha256"], "assigned": len(calls),
            "original_plan_sha256": BASELINE_PLAN, "receiver_candidate": RECEIVER_REVISION,
            "comparison": "The receiver worklet and caller changed together. Their individual effects cannot be isolated.",
            "settled": audit["settled"], "passed": sum(r["passed"] is True for r in calls),
            "first_answer_passed": sum(r["first_answer_passed"] for r in calls),
            "fresh_answer_passed": sum(r["fresh_answer_passed"] for r in calls),
            "settled_openai_nusd": sum(r["openai_nusd"] for r in calls if r["status"] == "settled"),
            "settled_deepgram_nusd": sum(r["deepgram_nusd"] for r in calls if r["status"] == "settled"),
            "posted_speech_windows": measured_windows(area, CONFIRMATION_FOLLOWUP), "calls": calls}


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
        collect(args.collect_from.resolve(strict=True), AREA, CONFIRMATION_FOLLOWUP)
    result = build(AREA)
    if args.write:
        save(AREA / "summary.json", result)
    else:
        check(read(AREA / "summary.json") == result, "Changed independent follow-up report")
    print(json.dumps({k: v for k, v in result.items() if k not in ("calls", "posted_speech_windows")}))


if __name__ == "__main__":
    main()
