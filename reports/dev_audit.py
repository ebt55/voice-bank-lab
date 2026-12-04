"""Audit frozen dev trials, produce a review sample and list failures for the fix meeting."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import random

from battery.scenario import load_pack
from reports.records import failure_names, read_calls
from runner.budget import atomic_lines
from runner.calls import regrade
from runner.plan import ASSIGNMENT_SEED, matrix, require_freeze


ROOT = Path(__file__).resolve().parents[1]


def audit(calls, assignments, version, *, sample_size=20):
    planned = {(s["id"], c, r) for s, c, r in assignments}
    observed = set()
    modes = {mode: Counter() for mode in ("text", "audio")}
    for _, condition, _ in planned:
        modes["text" if condition == "text" else "audio"]["planned"] += 1
    eligible, failures, sources = [], [], defaultdict(list)
    for c in calls.values():
        r = c.data
        if (r["split"], r["agent_version"], r["purpose"], r["origin"]) != ("dev", version, "battery", "synthetic"):
            raise ValueError("Supply only the two measured development batches for this agent.")
        key = r["scenario_id"], r["condition"], r["repeat"]
        if key in observed or key not in planned or not r.get("grade", {}).get("reason"):
            raise ValueError("Duplicate or unplanned slot, or a terminal record lacks its reason.")
        observed.add(key)
        m = modes["text" if r["condition"] == "text" else "audio"]
        m["capped"] += int(c.capped)
        outcome = c.task_outcome
        if outcome is None:
            m["unavailable"] += 1
            continue
        eligible.append(c)
        m["graded"] += 1
        m["passed"] += int(outcome)
        if not outcome:
            checks = failure_names(c)
            stage = r.get("stages", {}).get("failure_stage")
            if c.capped:
                category = "cost_envelope"
            else:
                category = stage if stage in {"verification", "otp"} else ("caller desync" if r.get("desync") else r["grade"]["reason"])
            failures.append({"call_id": c.id, "scenario_id": r["scenario_id"], "condition": r["condition"],
                             "initial_class": category, "stt_name_verification_failure":
                                 bool(r.get("stages", {}).get("stt_name_verification_failure")), "all_checks": checks})
            sources[category].append(c.id)
    rng = random.Random(ASSIGNMENT_SEED + 8)
    sampled = rng.sample(sorted(eligible, key=lambda c: c.id), min(sample_size, len(eligible)))
    mismatches = [c.id for c in sampled if regrade(c.data) != c.data["grade"]]
    complete = observed == planned and len(sampled) == sample_size and not mismatches
    for m in modes.values():
        m["missing"] = m["planned"] - m["graded"] - m["unavailable"]
        m["graded_rate"] = m["passed"] / m["graded"] if m["graded"] else None
        m["lower_rate"] = m["passed"] / m["planned"] if m["planned"] else 0
        m["upper_rate"] = (m["passed"] + m["planned"] - m["graded"]) / m["planned"] if m["planned"] else 1
    if not complete:
        gate = "incomplete audit"
    elif all(m["lower_rate"] > .95 for m in modes.values()):
        gate = "benchmark report"
    elif any(m["upper_rate"] <= .95 for m in modes.values()):
        gate = "review dev failure classes"
    else:
        gate = "unresolved because of unavailable calls"
    read = sorted(failures, key=lambda r: r["call_id"])
    sampled_failures = rng.sample(read, min(30, len(read)))
    classes = {name: {"count": len(ids), "examples": sorted(ids)[:3]} for name, ids in sorted(sources.items())}
    return ({"version": version, "modalities": modes, "observed": len(observed), "complete_audit": complete,
             "g3_v0": gate if version == "v0" else None, "regraded": [c.id for c in sampled],
             "disagreements": mismatches, "initial_classes": classes,
             "failure_review_sample": [r["call_id"] for r in sampled_failures]}, read)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--version", choices=("v0","v1"), default="v0")
    args = p.parse_args()
    from runner.__main__ import project_ledger
    directory = ROOT / "battery/scenarios/dev"
    require_freeze(ROOT, directory, "dev", args.version)
    pack = load_pack(directory, "dev")
    local = ROOT / "results/local"
    calls = {}
    for mode in ("text","audio"):
        path = local / f"battery-dev-live-{mode}-{args.version}/calls.jsonl"
        new = read_calls(path)
        if calls.keys() & new.keys():
            raise ValueError("Two development batches contain the same call identity.")
        calls.update(new)
    summary, failures = audit(calls, matrix(pack,"text") + matrix(pack,"audio"), args.version)
    ledger = project_ledger()
    ledger.export()
    balances = ledger.balances()
    if any(v is not None and v < 0 for v in balances.values()):
        raise ValueError("A source exceeds its authorized ledger cap.")
    summary["remaining_authorized_nusd"] = balances
    output = local / f"dev-audit-{args.version}"
    atomic_lines(output / "summary.jsonl", [summary])
    atomic_lines(output / "failures.jsonl", failures)
    print(json.dumps(summary, indent=2))
    return 0 if summary["complete_audit"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
