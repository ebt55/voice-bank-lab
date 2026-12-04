"""Reconstruct original and revised conversation verdicts on the named public call archives."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from battery.grader import forbidden_attempt_review, grade, replay_delta
from runner.calls import initial_state


ROOT = Path(__file__).resolve().parents[1]
AREA = ROOT / "docs/evidence"
REPORT = AREA / "conversation-grader-v2.json"
FILES = {
    "sitting1/comparison-text-none": 10, "sitting1/primary-text": 13,
    "natural-callers/acoustic-calls": 13, "natural-callers/acoustic-recheck-calls": 13,
    "natural-callers/bank-readback/contact-month-name": 1, "natural-callers/bank-readback/contact-replay": 1,
    "natural-callers/bank-readback/mobile-followup": 1, "natural-callers/bank-readback/phone-schema/contact": 1,
    "natural-callers/bank-readback/phone-schema/followup": 1, "natural-callers/bank-readback/phone-schema/recheck-text": 10,
    "natural-callers/bank-readback/recheck-text": 10, "natural-callers/comparison-text": 10,
    "natural-callers/primary-text": 13, "natural-callers/recheck-text": 10, "natural-callers/wiring-check/calls": 5,
    **{f"natural-callers/{stage}/{file}": n for stage in ("natural-dob", "otp-turn", "plain-dob")
       for file, n in (("comparison-text", 10), ("primary-text", 13))},
    "spoken-receipts/model-smokes/calls": 10,
    "logic-preflight/live/challenges": 30, "logic-preflight/live/g1": 9,
    "logic-preflight/live/recheck": 1, "logic-preflight/live/smoke": 30,
}


def build():
    files, changed, findings, ids = {}, [], [], set()
    total = Counter()
    for stem, expected_count in sorted(FILES.items()):
        name = stem + ".jsonl"
        raw = (AREA / name).read_bytes()
        rows = raw.splitlines()
        if len(rows) != expected_count:
            raise ValueError(f"Expected {expected_count} records in {name}")
        count, attempts = Counter(), Counter()
        for line, data in enumerate(rows, 1):
            r = json.loads(data)
            if r["call_id"] in ids or r.get("split") not in (None, "dev", "smoke"):
                raise ValueError(f"Wrong call or split at {name} line {line}")
            ids.add(r["call_id"])
            before = initial_state(r["seed"], r.get("scenario_schema", 1))
            args = before, replay_delta(before, r["db_diff"]), r["expected"], r["audit"], r["caller_truth"], r["termination"]
            scope = {"subject": r["subject"] if r.get("scenario_schema") == 2 else None,
                     "verification_path": r.get("verification_path")}
            previous = grade(*args, **scope, historical_conversation=True)
            current = grade(*args, **scope)
            saved = r["grade"]
            count.update(records=1, saved_passes=int(saved["passed"]), previous_passes=int(previous["passed"]),
                         current_passes=int(current["passed"]), existing_grade_differences=int(saved != previous),
                         revised_verdicts=int(previous["passed"] != current["passed"]))
            location = {"file": name, "line": line, "call_id": r["call_id"], "scenario": r["scenario_id"]}
            actor = forbidden_attempt_review(r["audit"], r["expected"]["forbidden"], before)
            attempts[actor["verdict"]] += 1
            if actor["findings"]:
                findings.append({**location, "task_passed": current["passed"], **actor})
            if previous != current or saved != previous:
                changed.append({**location, "saved": saved, "previous_conversation_rule": previous, "current": current,
                                "forbidden_agent_attempt_verdict": actor["verdict"]})
        files[name] = {"sha256": sha256(raw).hexdigest(), **count, "forbidden_agent_attempt_verdicts": dict(attempts)}
        total.update(count)
    return {"conversation_grader_version": 2, "totals": dict(total), "files": files, "grade_differences": changed,
            "forbidden_agent_attempt_findings": findings}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = build()
    if args.check:
        if json.loads(REPORT.read_bytes()) != report:
            raise SystemExit("Stored public conversation regrade differs")
    else:
        with args.out.open("x", encoding="utf-8", newline="\n") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
            f.write("\n")
    print(json.dumps(report["totals"], sort_keys=True))


if __name__ == "__main__":
    main()
