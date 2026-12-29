"""POST-HOC: where the first fresh-study run's per-call caps stopped calls, by scenario type. Custodian only.

Reads the private raw traces and writes aggregates only. Produced after the cap-sensitivity rerun was
pre-registered (docs/evidence/fresh-rerun/preregistration.json), as that plan required.

  python -B -m tools.fresh_cap_stops --raw-dir <custody raw> > docs/evidence/fresh-study/posthoc-cap-stops.json
"""
import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

from tools.fresh_study_posthoc import _latest_record, _load

LABEL = ("POST-HOC, produced after the rerun pre-registration was locked. Cap reasons are the values the worker recorded on "
         "each trace. Input figures at an input-cap stop are the call's actual input so far and the largest pre-request "
         "estimate it reached; the estimate is what the runner compares with the cap.")


def _summary(values):
    if not values:
        return None
    return {"min": min(values), "median": round(statistics.median(values), 3), "max": max(values)}


def cap_stops(raw):
    document = _load(Path(raw) / "anonymous-slots.json")
    types = {(s["pack"], s["scenario"]): s["type"] for s in document["scenarios"]}
    cells = defaultdict(lambda: {"calls": 0, "passed": 0, "capped": Counter(), "capped_after_write_proposal": 0,
                                 "input_stop_actual": [], "input_stop_actual_over_cap": [], "input_stop_preflight_over_cap": []})
    for slot in document["slots"]:
        if slot["termination"] in ("infrastructure", "unrun"):
            continue
        path = _latest_record(raw, slot["slot"])
        record = json.loads(path.read_bytes()) if path else {}
        cell = cells[(types[slot["pack"], slot["scenario"]], slot["arm"], slot["condition"])]
        cell["calls"] += 1
        cell["passed"] += bool(slot["passed"])
        if slot["termination"] != "cost_envelope":
            continue
        reason = str(record.get("cap_reason"))
        cell["capped"][reason] += 1
        cell["capped_after_write_proposal"] += any(e.get("kind") == "proposal" for e in record.get("audit") or [])
        if reason == "input_tokens":
            cap = (record.get("caps") or {}).get("input_tokens")
            usage = record.get("model_usage") or {}
            actual, preflight = usage.get("input_tokens"), usage.get("input_preflight")
            if type(cap) is int and type(actual) is int:
                cell["input_stop_actual"].append(actual)
                cell["input_stop_actual_over_cap"].append(round(actual / cap, 3))
            if type(cap) is int and type(preflight) is int:
                cell["input_stop_preflight_over_cap"].append(round(preflight / cap, 3))
    rows = {}
    for (kind, arm, condition), cell in sorted(cells.items()):
        rows[f"{kind}|{arm}|{condition}"] = {
            "calls": cell["calls"], "passed": cell["passed"], "capped": sum(cell["capped"].values()),
            "capped_by_reason": dict(sorted(cell["capped"].items())),
            "capped_after_write_proposal": cell["capped_after_write_proposal"],
            "input_stop_actual_tokens": _summary(cell["input_stop_actual"]),
            "input_stop_actual_over_cap": _summary(cell["input_stop_actual_over_cap"]),
            "input_stop_preflight_over_cap": _summary(cell["input_stop_preflight_over_cap"]),
        }
    totals = defaultdict(Counter)
    for key, row in rows.items():
        kind, arm, _ = key.split("|")
        totals[f"{kind}|{arm}"].update({"calls": row["calls"], "passed": row["passed"], "capped": row["capped"],
                                        "input_cap_stops": row["capped_by_reason"].get("input_tokens", 0)})
    return {"schema": 1, "label": LABEL, "by_type_arm_condition": rows,
            "by_type_arm": {key: dict(value) for key, value in sorted(totals.items())}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--raw-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    sys.stdout.write(json.dumps(cap_stops(args.raw_dir), indent=1, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
