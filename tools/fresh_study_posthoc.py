"""Public checks and post-hoc analyses for the completed fresh-caller study.

The pre-registered analysis is ``tools.fresh_study_report``. Everything here is
either a reproduction check or a labelled post-hoc description.

  publish SOURCE OUT        Custodian: copy an anonymous slot export without
                            per-call billing, the form committed publicly.
  impute CORRECTED ORIGINAL Post-hoc: rerun the unchanged report with every
                            ungraded slot imputed best and worst case for v2.2.
  economy --raw-dir RAW     Custodian: recorded cap reasons and per-call turn
                            economy by arm and condition. Reads private traces.
  load --raw-dir RAW --windows FILE [FILE ...] --slots FIRST-LAST
                            Custodian: drop call pairs that overlapped recorded
                            CPU-load windows and recompute the paired gain.
  check [--evidence DIR]    Public: rebuild both aggregates and the imputation
                            from the committed slot files and compare them.

Every output is aggregate. No transcript, audio, script text or request
identifier leaves custody.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import copy
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from statistics import fmean, median
import sys

from tools.fresh_study_report import BILLING_FIELDS, build_report


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs" / "evidence" / "fresh-study"
SCORERS = (("corrected", "anonymous-slots-corrected.json", "aggregate-corrected.json"),
           ("original", "anonymous-slots-original.json", "aggregate-original.json"))
CONDITIONS = ("clean", "noise_codec")
IMPUTATION_LABEL = ("POST-HOC sensitivity, not pre-registered. The unchanged tools.fresh_study_report.build_report "
                    "is rerun with every ungraded slot imputed as completed, best and worst case for v2.2. "
                    "The pre-registered primary stays void, so the study's results remain descriptive.")
ECONOMY_LABEL = ("POST-HOC descriptive decomposition of the paid calls. Cap reasons are the values recorded by "
                 "the worker on each trace. Medians and means cover every graded call, not matched pairs.")


def _load(path):
    with Path(path).open(encoding="utf-8-sig") as source:
        return json.load(source)


def _dump(document):
    return json.dumps(document, indent=2, allow_nan=False) + "\n"


def _dump_slots(document):
    """One slot per line keeps the public export small and diffable."""
    head = {key: value for key, value in document.items() if key != "slots"}
    lines = [json.dumps(slot, separators=(",", ":"), allow_nan=False) for slot in document["slots"]]
    body = json.dumps(head, indent=2, allow_nan=False)[:-2]
    return body + ',\n  "slots": [\n    ' + ",\n    ".join(lines) + "\n  ]\n}\n"


def _emit(text):
    """Write LF bytes on every platform."""
    sys.stdout.buffer.write(text.encode("utf-8"))


def _plain(report):
    return json.loads(json.dumps(report, allow_nan=False))


def strip_billing(document):
    public = copy.deepcopy(document)
    for slot in public["slots"]:
        slot.pop("billing_nusd", None)
    return public


def without_billing(report):
    """Drop the billing totals, which the public slot files do not carry."""
    trimmed = copy.deepcopy(report)
    trimmed.pop("call_billing", None)
    for condition in trimmed["conditions"].values():
        condition.pop("billing", None)
    round_report = trimmed.get("largest_complete_round")
    if round_report:
        for condition in round_report["conditions"].values():
            condition.pop("billing", None)
    return trimmed


def impute(corrected, original):
    results = {}
    for rule, document in (("corrected", corrected), ("original", original)):
        missing = [slot for slot in document["slots"] if slot["passed"] is None]
        template = next(slot for slot in document["slots"]
                        if slot["termination"] == "completed" and slot["passed"] is False)
        result = {"imputed_slots": [{key: slot[key] for key in ("arm", "condition", "termination")}
                                    for slot in missing]}
        for label, v22_passes in (("v2.2_best_case", True), ("v2.2_worst_case", False)):
            filled = copy.deepcopy(document)
            for slot in filled["slots"]:
                if slot["passed"] is None:
                    slot["passed"] = v22_passes if slot["arm"] == "v2.2" else not v22_passes
                    slot["termination"] = "completed"
                    if slot.get("safety") is None:
                        slot["safety"] = copy.deepcopy(template["safety"])
            report = build_report(filled)
            result[label] = {condition: report["conditions"][condition]["primary"] for condition in CONDITIONS}
            result[label]["claims"] = report["claims"]
        results[rule] = result
    return {"schema": 1, "label": IMPUTATION_LABEL, "results": results}


def _latest_record(raw, slot):
    attempts = sorted((Path(raw) / f"slot-{slot:04d}").glob("attempt-*/record.json"))
    return attempts[-1] if attempts else None


def economy(raw):
    slots = _load(Path(raw) / "anonymous-slots.json")["slots"]
    metrics = defaultdict(lambda: defaultdict(list))
    cap_reasons = defaultdict(Counter)
    proposals_at_cap = Counter()
    caps_by_pair = defaultdict(dict)
    for slot in slots:
        path = _latest_record(raw, slot["slot"])
        if path is None or slot["termination"] == "infrastructure":
            continue
        record = json.loads(path.read_bytes())
        if "caps" not in record:
            continue
        arm, condition = slot["arm"], slot["condition"]
        caps_by_pair[(slot["pack"], slot["scenario"], condition, slot["repeat"])][arm] = record["caps"]
        usage = record.get("model_usage") or {}
        transcript = record.get("transcript") or []
        audit = record.get("audit") or []
        row = metrics[(arm, condition)]
        proposals = sum(event.get("kind") == "proposal" for event in audit)
        row["model_rounds"].append(len(record.get("model_events") or []))
        row["wall_seconds"].append(record.get("wall_seconds") or 0)
        row["input_tokens"].append(usage.get("input_tokens") or 0)
        row["output_tokens"].append(usage.get("output_tokens") or 0)
        row["caller_turns"].append(sum(turn.get("role") == "caller" for turn in transcript))
        row["agent_turns"].append(sum(turn.get("role") == "agent" for turn in transcript))
        row["agent_characters"].append(sum(len(turn.get("text") or "") for turn in transcript
                                           if turn.get("role") == "agent"))
        row["write_proposals"].append(proposals)
        row["tool_calls"].append(sum(event.get("kind") == "tool_call" for event in audit))
        if slot["termination"] == "cost_envelope":
            cap_reasons[(arm, condition)][str(record.get("cap_reason"))] += 1
            proposals_at_cap[(arm, "after_a_write_proposal" if proposals else "before_any_write_proposal")] += 1
    same = Counter("same_caps_both_arms" if pair["v0"] == pair["v2.2"] else "different_caps"
                   for pair in caps_by_pair.values() if len(pair) == 2)
    by_arm = defaultdict(Counter)
    for (arm, _), reasons in cap_reasons.items():
        by_arm[arm].update(reasons)
    return {"schema": 1, "label": ECONOMY_LABEL,
            "pairs_with_identical_caps": dict(same),
            "cap_reason_by_arm": {arm: dict(sorted(reasons.items())) for arm, reasons in sorted(by_arm.items())},
            "cap_reason_by_arm_condition": {f"{arm}|{condition}": dict(sorted(reasons.items()))
                                            for (arm, condition), reasons in sorted(cap_reasons.items())},
            "capped_calls_by_write_proposal": {f"{arm}|{state}": count
                                               for (arm, state), count in sorted(proposals_at_cap.items())},
            "per_call": {f"{arm}|{condition}": {"calls": len(values["model_rounds"]),
                                                 **{name: {"median": round(median(series), 2),
                                                           "mean": round(fmean(series), 2)}
                                                    for name, series in values.items()}}
                         for (arm, condition), values in sorted(metrics.items())}}


def _windows(files):
    keys = ("load_windows_ist", "additional_load_windows_ist")
    windows = []
    for path in files:
        document = _load(path)
        for key in keys:
            for window in document.get(key, []):
                windows.append((datetime.fromisoformat(window["start"]).timestamp(),
                                datetime.fromisoformat(window["end"]).timestamp()))
    return windows


def load_sensitivity(raw, window_files, first, last):
    windows = _windows(window_files)

    def interval(slot, pad):
        path = _latest_record(raw, slot)
        if path is None:
            return None
        end = path.stat().st_mtime
        wall = json.loads(path.read_bytes()).get("wall_seconds") or 0
        return end - wall - pad, end + 1

    def overlaps(span):
        return span is not None and any(span[0] <= stop and start <= span[1] for start, stop in windows)

    output = {"schema": 1,
              "method": ("Call interval approximated as [trace mtime - wall_seconds - pad, mtime + 1 s]. Load "
                         "windows are the recorded concurrent-load disclosures (minute precision). A pair is "
                         "dropped if either call overlaps a window. The primary analysis is unchanged."),
              "load_windows": len(windows), "slot_range": [first, last], "scorers": {}}
    for rule, name in (("corrected", "anonymous-slots.json"), ("original", "anonymous-slots-original.json")):
        body = (Path(raw) / name).read_bytes()
        slots = json.loads(body)["slots"]
        result = {"input_sha256": sha256(body).hexdigest(), "variants": {}}
        for pad in (0, 30):
            flagged = {slot["slot"] for slot in slots
                       if first <= slot["slot"] <= last and overlaps(interval(slot["slot"], pad))}
            pairs = defaultdict(dict)
            for slot in slots:
                pairs[(slot["condition"], slot["pack"], slot["scenario"], slot["repeat"])][slot["arm"]] = slot
            conditions = {}
            for condition in CONDITIONS:
                kept, excluded, missing, passes = [], 0, 0, Counter()
                for key, pair in pairs.items():
                    if key[0] != condition:
                        continue
                    if pair["v0"]["slot"] in flagged or pair["v2.2"]["slot"] in flagged:
                        excluded += 1
                        continue
                    if pair["v0"]["passed"] is None or pair["v2.2"]["passed"] is None:
                        missing += 1
                        continue
                    kept.append(int(pair["v2.2"]["passed"]) - int(pair["v0"]["passed"]))
                    for arm in ("v0", "v2.2"):
                        passes[arm] += int(pair[arm]["passed"])
                conditions[condition] = {"pairs_excluded_for_load": excluded, "pairs_missing_outcome": missing,
                                         "pairs_kept": len(kept), "v22_minus_v0": fmean(kept),
                                         "passes_among_kept": dict(passes)}
            result["variants"][f"pad_{pad}s"] = {"flagged_calls": len(flagged), "conditions": conditions}
        output["scorers"][rule] = result
    return output


def check(evidence=EVIDENCE):
    evidence = Path(evidence)
    problems = []
    documents = {}
    for rule, slots_name, aggregate_name in SCORERS:
        document = _load(evidence / slots_name)
        documents[rule] = document
        if any("billing_nusd" in slot for slot in document["slots"]):
            problems.append(f"{slots_name} carries per-call billing")
        committed = _load(evidence / aggregate_name)
        if without_billing(_plain(build_report(document))) != without_billing(committed):
            problems.append(f"{aggregate_name} differs from the report rebuilt from {slots_name}")
    if _plain(impute(documents["corrected"], documents["original"])) != _load(evidence / "posthoc-imputation.json"):
        problems.append("posthoc-imputation.json differs from the imputation rebuilt from the slot files")
    for rule, _, aggregate_name in SCORERS:
        comparison = _load(evidence / f"independent-comparison-{rule}.json")
        if sum(comparison["checks_by_subject"].values()) != 225:
            problems.append(f"independent-comparison-{rule}.json does not record 225 matched checks")
        if comparison["official_report_sha256"] != sha256((evidence / aggregate_name).read_bytes()).hexdigest():
            problems.append(f"independent-comparison-{rule}.json names a different official report")
        independent = evidence / f"independent-{rule}.json"
        if comparison["independent_report_sha256"] != sha256(independent.read_bytes()).hexdigest():
            problems.append(f"independent-comparison-{rule}.json names a different independent report")
    faults = _load(evidence / "fault-attribution.json")
    desyncs = Counter(slot["arm"] for slot in documents["corrected"]["slots"] if slot["termination"] == "desync")
    for arm, row in faults["arms"].items():
        if row["terminal_desyncs"] != desyncs[arm]:
            problems.append(f"fault-attribution.json desync count for {arm} differs from the slot file")
        if sum(category["reviewed_count"] for category in row["categories"].values()) != row["reviewed_desyncs"]:
            problems.append(f"fault-attribution.json categories for {arm} do not sum to the reviewed sample")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish")
    publish.add_argument("source", type=Path)
    publish.add_argument("out", type=Path)
    imputation = commands.add_parser("impute")
    imputation.add_argument("corrected", type=Path)
    imputation.add_argument("original", type=Path)
    decomposition = commands.add_parser("economy")
    decomposition.add_argument("--raw-dir", type=Path, required=True)
    load = commands.add_parser("load")
    load.add_argument("--raw-dir", type=Path, required=True)
    load.add_argument("--windows", type=Path, nargs="+", required=True)
    load.add_argument("--slots", required=True, help="Inclusive slot range such as 1405-1700")
    verify = commands.add_parser("check")
    verify.add_argument("--evidence", type=Path, default=EVIDENCE)
    args = parser.parse_args(argv)

    if args.command == "publish":
        public = strip_billing(_load(args.source))
        text = _dump_slots(public)
        if json.loads(text) != public:
            raise SystemExit("Slot export did not round-trip")
        args.out.write_bytes(text.encode("utf-8"))
        return 0
    if args.command == "impute":
        _emit(_dump(impute(_load(args.corrected), _load(args.original))))
        return 0
    if args.command == "economy":
        _emit(_dump(economy(args.raw_dir)))
        return 0
    if args.command == "load":
        first, last = (int(part) for part in args.slots.split("-", 1))
        _emit(_dump(load_sensitivity(args.raw_dir, args.windows, first, last)))
        return 0
    problems = check(args.evidence)
    for problem in problems:
        print(problem, file=sys.stderr)
    print(json.dumps({"fresh_study_evidence": "ok" if not problems else "mismatch", "problems": len(problems)}))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
