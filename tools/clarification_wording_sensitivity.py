"""Recompute the public dev paired gap with and without the candidate-selection wording check.

The frozen rubric fails a call when the agent's disambiguation question is not a recognized
candidate-selection question. This report keeps every saved grade and adds one counterfactual:
a call is credited when that wording check is its only failed check. It reads public records only.
"""

import argparse
from collections import defaultdict
import gzip
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/evidence"
SOURCE = "docs/evidence/dev-140-paired-text-v0-v1"
REPORT = EVIDENCE / "clarification-wording-sensitivity.json"
ARMS = ("v0", "v1")
REPEATS = (1, 2, 3)
CHECK = "clarification"
REASON = "not_a_candidate_selection_question"


def wording_only(grade):
    """True when every failed check on a failed call is the candidate-selection wording check."""
    failures = grade.get("failures") or []
    return (not grade["passed"] and bool(failures)
            and all(f.get("check") == CHECK and f.get("reason") == REASON for f in failures))


def wording_any(grade):
    return any(f.get("check") == CHECK and f.get("reason") == REASON for f in grade.get("failures") or [])


def expected_change_made(row):
    """The scenario requires a state change and the saved database delta contains exactly those values."""
    state = row["expected"]["state"]
    if not state:
        return False
    for table, patch in state.items():
        for row_id, fields in patch.items():
            after = row["db_diff"].get(table, {}).get(row_id, {}).get("after")
            if after is None or any(after.get(key) != value for key, value in fields.items()):
                return False
    return True


def load():
    grouped, flagged = defaultdict(dict), []
    with gzip.open(ROOT / SOURCE / "calls.jsonl.gz", "rt", encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            if row["termination"] == "infrastructure" or row.get("grade") is None:
                continue
            key = (row["agent_version"], row["repeat"])
            group = grouped[row["scenario_id"]]
            if key in group:
                raise ValueError("Duplicate public scenario arm and repeat")
            grade = row["grade"]
            only = wording_only(grade)
            group[key] = (int(grade["passed"]), int(grade["passed"] or only))
            if wording_any(grade):
                flagged.append({"scenario_id": row["scenario_id"], "arm": row["agent_version"],
                                "repeat": row["repeat"], "termination": row["termination"],
                                "only_failed_check": only, "change_required": bool(row["expected"]["state"]),
                                "expected_change_made": expected_change_made(row)})
    return grouped, sorted(flagged, key=lambda item: (item["arm"], item["scenario_id"], item["repeat"]))


def analysis(grouped, index):
    """index 0 uses the saved grade; index 1 credits calls that fail only the wording check."""
    passed = {v: sum(g[index] for group in grouped.values() for (arm, _), g in group.items() if arm == v)
              for v in ARMS}
    graded = {v: sum(arm == v for group in grouped.values() for arm, _ in group) for v in ARMS}
    full = [g for g in grouped.values() if all((v, i) in g for v in ARMS for i in REPEATS)]
    scenario_net = sum(g["v1", i][index] - g["v0", i][index] for g in full for i in REPEATS)
    pairs = [(g["v0", i][index], g["v1", i][index]) for g in grouped.values() for i in REPEATS
             if ("v0", i) in g and ("v1", i) in g]
    pair_net = sum(b - a for a, b in pairs)
    return {
        "passed": [passed[v] for v in ARMS], "graded": [graded[v] for v in ARMS],
        "complete_scenarios": {"scenarios": len(full), "calls_per_arm": 3 * len(full),
                               "v1_minus_v0_calls": scenario_net,
                               "delta_pp": round(100 * scenario_net / (3 * len(full)), 4)},
        "complete_call_pairs": {"pairs": len(pairs), "both_pass": sum(a and b for a, b in pairs),
                                "v1_only": sum(b and not a for a, b in pairs),
                                "v0_only": sum(a and not b for a, b in pairs),
                                "neither": sum(not a and not b for a, b in pairs),
                                "v1_minus_v0_calls": pair_net, "delta_pp": round(100 * pair_net / len(pairs), 4)},
    }


def build():
    grouped, flagged = load()
    published, credited = analysis(grouped, 0), analysis(grouped, 1)
    summary = json.loads((ROOT / SOURCE / "summary.json").read_bytes())
    ranking = json.loads((EVIDENCE / "ranking-reversal.json").read_bytes())["dev_text"]
    paired = summary["paired"]
    if (len(grouped) != 140
            or published["passed"] != [summary["arms"][v]["passed"] for v in ARMS]
            or published["graded"] != [summary["arms"][v]["graded"] for v in ARMS]
            or published["complete_call_pairs"]["pairs"] != paired["complete_pairs"]
            or published["complete_call_pairs"]["v1_minus_v0_calls"] != paired["v1_minus_v0_calls"]
            or published["complete_scenarios"]["scenarios"] != ranking["complete_scenarios"]
            or abs(published["complete_scenarios"]["delta_pp"] - ranking["scenario_delta_pp"]) > 1e-4):
        raise ValueError("Saved grades no longer reproduce the published public dev comparison")
    by_arm = {}
    for v in ARMS:
        rows = [item for item in flagged if item["arm"] == v]
        only = [item for item in rows if item["only_failed_check"]]
        by_arm[v] = {
            "calls_failing_wording_check": len(rows),
            "calls_failing_only_wording_check": len(only),
            "scenarios_failing_only_wording_check": len({item["scenario_id"] for item in only}),
            "of_those_change_required": sum(item["change_required"] for item in only),
            "of_those_expected_change_made": sum(item["expected_change_made"] for item in only),
            "of_those_completed": sum(item["termination"] == "completed" for item in only),
        }
    return {
        "schema": 1,
        "source": [SOURCE + "/calls.jsonl.gz", SOURCE + "/summary.json", "docs/evidence/ranking-reversal.json"],
        "check": {"check": CHECK, "reason": REASON},
        "rule": "Saved grades are unchanged. The credited analysis counts a call as passed when every failed "
                "check on it is this wording check. It is a sensitivity bound, not a regrade: the wording "
                "check belongs to the frozen rubric.",
        "unit": "v1 minus v0, percentage points of graded calls",
        "by_arm": by_arm,
        "published": published,
        "wording_credited": credited,
        "change_pp": {
            "complete_scenarios": round(credited["complete_scenarios"]["delta_pp"]
                                        - published["complete_scenarios"]["delta_pp"], 4),
            "complete_call_pairs": round(credited["complete_call_pairs"]["delta_pp"]
                                         - published["complete_call_pairs"]["delta_pp"], 4),
        },
        "calls": flagged,
    }


def check():
    report = build()
    if report != json.loads(REPORT.read_bytes()):
        raise ValueError("The stored wording sensitivity differs from the public evidence")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_mutually_exclusive_group(required=True)
    cmd.add_argument("--check", action="store_true")
    cmd.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.write:
        report = build()
        REPORT.write_bytes((json.dumps(report, indent=2) + "\n").encode("utf-8"))
    else:
        report = check()
    print(json.dumps({"by_arm": report["by_arm"],
                      "complete_scenarios_delta_pp": [report[k]["complete_scenarios"]["delta_pp"]
                                                      for k in ("published", "wording_credited")],
                      "complete_call_pairs_delta_pp": [report[k]["complete_call_pairs"]["delta_pp"]
                                                       for k in ("published", "wording_credited")]}))


if __name__ == "__main__":
    main()
