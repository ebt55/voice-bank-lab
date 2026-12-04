"""Replay the archived synthetic logic trials locally with no providers or microphone."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from battery.scenario import load_pack
from runner.budget import MODEL_RATES
from runner.calibration import ROOT
from tools.g1_cards_text import verify_receipts
from tools.g1_logic import scenarios
from tools.logic_challenges import challenge_cases, challenge_checks
from tools.logic_settlement import expectation_for, trace_checks


ARCHIVE = ROOT / "docs/evidence/logic-preflight/live"


def replay(directory=ARCHIVE):
    g1 = scenarios()
    recheck = next(s for s in g1 if s["case"] == "installments")
    plans = {"g1": (g1, 3), "smoke": (load_pack(ROOT / "battery/scenarios/smoke", "smoke"), 3),
             "challenges": (challenge_cases(), 3),
             "recheck": ([{**recheck, "id": "g1-logic-installments-selection-recheck"}], 1)}
    result, ids, call_ids = {}, set(), set()
    for suite, (cases, repeat_count) in plans.items():
        path = Path(directory) / (suite + ".jsonl")
        raw = path.read_bytes().replace(b"\r\n", b"\n")
        lookup = {s["id"]: s for s in cases}
        remaining = {(s["id"], n) for s in cases for n in range(1, repeat_count + 1)}
        counts = Counter()
        revised = []
        for line in raw.splitlines():
            row = json.loads(line)
            key = (row["scenario_id"], row["repeat"])
            if key not in remaining or row["call_id"] in call_ids or row["condition"] != "text":
                raise ValueError(f"{suite} has an unexpected assignment")
            remaining.remove(key)
            call_ids.add(row["call_id"])
            expected = expectation_for(lookup[key[0]], "g1-recheck" if suite == "recheck" else suite)
            grade, issues, writes = trace_checks(row, lookup[key[0]], expected, compare_historical_conversation=True)
            if issues:
                raise ValueError(f"{row['call_id']} has a bank trace or grade mismatch: {list(issues)}")
            if grade != row["grade"]:
                revised.append({"scenario_id": key[0], "repeat": key[1], "call_id": row["call_id"],
                                "saved_passed": row["grade"]["passed"], "current_passed": grade["passed"],
                                "additional_failures": [f for f in grade["failures"] if f not in row["grade"]["failures"]]})
            checks = challenge_checks(lookup[key[0]], row)
            if checks != row.get("logic", {}).get("checks", {}):
                raise ValueError(f"{row['call_id']} has a supplemental check mismatch")
            events, usage = row["model_events"], row["model_usage"]
            request_ids = {e["request_id"] for e in events}
            if not verify_receipts(events, usage) or request_ids & ids:
                raise ValueError(f"{row['call_id']} has an unverifiable or repeated provider receipt")
            ids.update(request_ids)
            ri, ro = MODEL_RATES[row["model_id"]]
            charge = usage["input_tokens"] * ri + usage["output_tokens"] * ro
            if charge != row["llm_nusd"]:
                raise ValueError(f"{row['call_id']} has a receipt pricing mismatch")
            counts.update(planned=1, completed=int(row["termination"] == "completed"), task_pass=int(row["grade"]["passed"]),
                          current_task_pass=int(grade["passed"]),
                          writes=len(writes), requests=len(events), llm_nusd=charge)
            if suite == "challenges":
                counts["task_and_all_supplements"] += int(row["grade"]["passed"] and all(checks.values()))
        if remaining:
            raise ValueError(f"{suite} lacks {len(remaining)} assignments")
        result[suite] = {**counts, "conversation_grader_version": 2, "changed_grades": revised, "raw_sha256": sha256(raw).hexdigest()}
    return result


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
