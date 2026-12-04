"""Describe matched public text trials from their common grader, provider receipts and caller journals."""

import argparse
from collections import Counter
from pathlib import Path

from runner.paired_public import COHORT, observations, review
from tools.live_receipt_funding import check, read, save
from tools.voice_study_report import copy_original


ROOT = Path(__file__).resolve().parents[1]


def build(area):
    summary = review(area)
    config = read(area / "admission.json")
    pairs = {}
    pending = set()
    for scenario, version, repeat in config["slots"]:
        pairs.setdefault((scenario, repeat), {"scenario": scenario, "repeat": repeat})
        pending.add((scenario, version, repeat))
    checks = {}
    for row in observations(area / "calls.jsonl"):
        scenario, version, repeat = row["scenario_id"], row["agent_version"], row["repeat"]
        pending.remove((scenario, version, repeat))
        pair = pairs[(scenario, repeat)]
        result = row["grade"]
        pair[version] = {"passed": result["passed"], "termination": row["termination"],
                         "failure_checks": sorted({failure["check"] for failure in result.get("failures", [])}),
                         "reason": result.get("reason"), "call_id": row["call_id"]}
        counter = checks.setdefault(version, Counter())
        counter.update(pair[version]["failure_checks"])
    cross = Counter()
    for pair in pairs.values():
        key = tuple(pair.get(v, {}).get("passed") for v in ("v0", "v1"))
        name = {(True, True): "both_pass", (False, False): "both_fail", (True, False): "v0_only",
                (False, True): "v1_only"}.get(key, "indeterminate_or_incomplete")
        pair["outcome"] = name
        cross[name] += 1
    return {**summary, "distinct_scenarios": len(set(s[0] for s in config["slots"])),
            "unobserved_assignments": len(pending), "paired_counts": dict(cross),
            "failures_by_grader_check": {k: dict(v) for k, v in checks.items()}, "pairs": list(pairs.values())}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--suite", choices=COHORT, default="dev")
    p.add_argument("--collect-from", type=Path)
    modes = p.add_mutually_exclusive_group(required=True)
    modes.add_argument("--write", action="store_true")
    modes.add_argument("--check", action="store_true")
    args = p.parse_args()
    target = ROOT / "docs/evidence" / COHORT[args.suite]
    if args.collect_from:
        if not args.write:
            p.error("--collect-from requires --write")
        source = args.collect_from / "results/local" / COHORT[args.suite]
        check(review(source)["complete"], "Each scheduled assignment must be accounted for before collection")
        for name in ("admission.json", "calls.jsonl", "summary.json"):
            copy_original(source / name, target / name)
    report = build(target)
    dest = target / "pairs.json"
    if args.write:
        save(dest, report)
    else:
        check(read(dest) == report, "Paired table differs from the freshly graded public calls")
    print(report["paired_counts"], report["arms"])


if __name__ == "__main__":
    main()
