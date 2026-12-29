"""How much room each fresh-study input-token cap left, measured the way the runner enforces it.

Public evidence only. The runner (runner/budget.py, MeteredModel.complete) stops a call before a
model request when

    actual input so far + (UTF-8 bytes of {messages, tools} + 2048 + 64 * (messages + tools)) > cap

The bracketed term is a deliberately pessimistic size estimate of the next request, so a call can
stop well before its actual input reaches the nominal cap. `input_token_preflight` on a trace is the
largest left-hand side seen during that call.

This tool reads the four public qualification files that sized the fresh-study cap table, the
approved table itself, and two public text runs that record caps, terminations and per-request
usage. It reports, per scenario type and agent, the cap divided by the largest pre-request
estimate and by the largest actual input seen in completed rehearsal calls, which of the three
sizing rules set the cap, and every input-cap stop in the public text runs.

  python -B -m tools.fresh_cap_headroom build      Print the report
  python -B -m tools.fresh_cap_headroom check      Compare with the committed report
"""
import argparse
import gzip
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUALIFICATION = ROOT / "docs/evidence/release-qualification"
SOURCES = ("direct-cost.json", "birthday-cost.json", "hinglish-sizing.json", "hinglish-intent.json")
TEXT_RUNS = {"dev-140-text-v2": "docs/evidence/dev-140-text-v2/calls.jsonl.gz",
             "public-dev-paired-luna-text-v1": "docs/evidence/public-dev-paired-luna-text-v1/calls.jsonl"}
ARMS = ("v0", "v2.2")
OUTPUT = ROOT / "docs/evidence/fresh-study/cap-headroom.json"


def _median(values):
    return round(statistics.median(values), 1) if values else None


def _rehearsal_rows(root):
    rows = []
    for name in SOURCES:
        for row in json.loads((root / QUALIFICATION.relative_to(ROOT) / name).read_text(encoding="utf-8"))["calls"]:
            if type(row.get("input_tokens")) is int and type(row.get("input_token_preflight")) is int:
                rows.append(row)
    return rows


def _per_type(caps, rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["type"], row["arm"]].append(row)
    result = {}
    for kind, cap in caps.items():
        entry = {"cap_input_tokens": cap}
        for arm in ARMS:
            calls = grouped[kind, arm]
            done = [r for r in calls if r["termination"] == "completed"]
            actual = [r["input_tokens"] for r in done]
            estimate = [r["input_token_preflight"] for r in done]
            entry[arm] = {
                "rehearsal_calls": len(calls), "completed": len(done),
                "largest_actual_input": max(actual, default=None),
                "largest_preflight": max(estimate, default=None),
                "median_preflight_over_actual": _median([p / a for p, a in zip(estimate, actual) if a]),
                "cap_over_largest_preflight": round(cap / max(estimate), 2) if estimate else None,
                "cap_over_largest_actual": round(cap / max(actual), 2) if actual else None,
            }
        done = [r for arm in ARMS for r in grouped[kind, arm] if r["termination"] == "completed"]
        two_x = 2 * max(r["input_tokens"] for r in done)
        largest = max(r["input_token_preflight"] for r in done)
        entry["twice_largest_actual"] = two_x
        entry["largest_preflight"] = largest
        entry["binding_rule"] = ("largest preflight" if largest >= two_x and largest >= cap - 1 else
                                 "twice largest actual" if two_x >= cap - 1 else "earlier cap")
        result[kind] = entry
    return result


def _text_runs(root):
    stops, profile = [], defaultdict(lambda: {"first": [], "growth": [], "requests": []})
    for label, relative in TEXT_RUNS.items():
        path = root / relative
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as lines:
            for line in lines:
                row = json.loads(line)
                usage = row.get("model_usage") or {}
                arm = row.get("agent_version")
                sequence = [e["usage"]["input_tokens"] for e in row.get("model_events", [])
                            if isinstance(e.get("usage"), dict) and type(e["usage"].get("input_tokens")) is int]
                if sequence:
                    profile[label, arm]["first"].append(sequence[0])
                    profile[label, arm]["requests"].append(len(sequence))
                    profile[label, arm]["growth"].extend(b - a for a, b in zip(sequence, sequence[1:]))
                reasons = {e.get("cap_reason") for e in row.get("model_events", [])} | {row.get("cap_reason")}
                if "input_tokens" in reasons:
                    cap = (row.get("caps") or {}).get("input_tokens")
                    spent = usage.get("input_tokens")
                    stops.append({"run": label, "arm": arm, "type": row.get("type"), "cap": cap,
                                  "actual_input_at_stop": spent, "preflight_at_stop": usage.get("input_preflight"),
                                  "actual_over_cap": round(spent / cap, 2) if cap and spent else None})
    requests = {f"{label}|{arm}": {"calls": len(v["first"]), "median_first_request_tokens": _median(v["first"]),
                                   "median_growth_per_request": _median(v["growth"]),
                                   "median_requests_per_call": _median(v["requests"])}
                for (label, arm), v in sorted(profile.items())}
    return stops, requests


def build(root=ROOT):
    table = json.loads((root / QUALIFICATION.relative_to(ROOT) / "common-cap-proposal.json").read_text(encoding="utf-8"))
    caps = {kind: row["common_reservation_floor"]["input_tokens"] for kind, row in table["direct_only_cap_review"].items()}
    stops, requests = _text_runs(root)
    ratios = [s["actual_over_cap"] for s in stops if s["actual_over_cap"] is not None]
    return {
        "schema": 1,
        "label": ("Public evidence. Cap room as the runner enforces it: actual input so far plus a pessimistic "
                  "byte-length estimate of the next request. Rehearsal maxima cover completed calls only; "
                  "2 to 10 completed calls per agent and type."),
        "rule": "stop when actual_input_so_far + bytes(json{messages,tools}) + 2048 + 64*(messages+tools) > cap",
        "sources": list(SOURCES), "text_runs": list(TEXT_RUNS),
        "per_type": _per_type(caps, _rehearsal_rows(root)),
        "public_input_cap_stops": {"count": len(stops),
                                   "actual_over_cap_min": min(ratios, default=None),
                                   "actual_over_cap_max": max(ratios, default=None), "stops": stops},
        "public_request_profile": requests,
    }


def dump(document):
    return json.dumps(document, indent=1, ensure_ascii=False) + "\n"


def check(output=OUTPUT):
    expected = dump(build())
    if not output.is_file():
        return [f"{output.relative_to(ROOT).as_posix()} is missing"]
    return [] if output.read_text(encoding="utf-8") == expected else [
        f"{output.relative_to(ROOT).as_posix()} differs from the report rebuilt from public evidence"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("build", "check"))
    args = parser.parse_args(argv)
    if args.command == "build":
        sys.stdout.write(dump(build()))
        return 0
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
