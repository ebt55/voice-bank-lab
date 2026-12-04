"""Generate all tables and figures from JSONL. Run with python -m reports."""

import argparse
import csv
import json
from pathlib import Path

from .metrics import DIMENSIONS, STAGE_COUNTS, STAGE_DIMENSIONS, summarize
from .primary import estimate
from .records import project_path, read_calls, read_project_calls
from .claims import attach, eligible
from .claim_state import assess
from labels.session import comparison, population, population_digest, choose, panel_members


COLUMNS = {
    "verification_stages": (*STAGE_DIMENSIONS, *STAGE_COUNTS),
    "primary": ("scenarios_planned", "scenarios_observed", "complete_pairs", "trials_per_version",
                "v1_minus_v0", "ci_low", "ci_high", "complete_pair_sensitivity", "all_slot_low", "all_slot_high",
                "planning_sd", "planning_mde", *(f"{v}_{k}" for v in ("v0", "v1")
                for k in ("passed", "graded", "capped", "unavailable", "missing"))),
    "rates": (*DIMENSIONS, "observed", "passed", "failed", "capped", "unavailable", "desync", "pass_rate"),
    "cap_endings": (*DIMENSIONS, "cap_reason", "calls"),
    "desync": (*DIMENSIONS, "call_id", "scenario_id", "events", "terminal", "passed"),
    "scenario_repeats": (*DIMENSIONS, "scenario_id", "passed", "completed", "planned",
                         "all_three", "repeat_1", "repeat_2", "repeat_3"),
    "all_three": (*DIMENSIONS, "all_three", "complete_scenarios", "observed_scenarios"),
    "latency": (*DIMENSIONS, "tool_turn", "metric", "observed", "missing", "p50_ms", "p95_ms"),
    "failures": (*DIMENSIONS, "check", "calls"),
    "paired_trials": ("split", "condition", "transport", "group", "scenario_id", "repeat",
                      "v0_id", "v1_id", "v0_passed", "v1_passed", "delta"),
    "paired_change": ("split", "condition", "transport", "group", "paired", "unavailable_or_missing",
                      "scenarios", "v1_minus_v0", "ci_low", "ci_high"),
    "sources": ("call_id", "file", "line"),
    "claim_agreement": ("judge_flagged", "labelled", "agreed", "hand_claimed", "meets_rule"),
    "said_vs_did": ("call_id", "split", "agent_version", "condition", "source", "status", "action_evidence"),
}

def condition_name(condition):
    if condition == "noise_codec":
        return "caller-line noise + 8 kHz codec"
    return "caller-line noise" if condition == "noise" else condition


def figures(tables, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"svg.hashsalt": "bank-voice-study", "svg.fonttype": "none",
                         "font.family": "DejaVu Sans", "font.size": 9})
    datasets = (
        ("paired", "Primary held-out comparison", "Paired difference in scenario pass rate (percentage points)",
         [("Caller-line noise + 8 kHz codec · synthesized scripts", r["v1_minus_v0"] * 100)
          for r in tables["primary"] if r["v1_minus_v0"] is not None]),
        ("latency", "Serial caller-to-audio latency", "95th percentile (ms)",
         [(f"{r['agent_version']} · {condition_name(r['condition'])} · {r['transport']} · {r['group']} · "
           f"{'tool' if r['tool_turn'] else 'non-tool'}", r["p95_ms"])
          for r in tables["latency"] if r["metric"] == "client_audio_ms" and r["observed"]]),
        ("failures", "Development failures by check", "Calls failing the check",
         [(f"{r['agent_version']} · {condition_name(r['condition'])} · {r['transport']} · {r['group']} · {r['check']}",
           r["calls"]) for r in tables["failures"] if r["split"] == "dev"
          and r["purpose"] == "battery" and r["origin"] == "synthetic"]),
    )
    for name, title, unit, points in datasets:
        fig, axis = plt.subplots(figsize=(9, max(2.4, .28 * len(points) + 1.5)),
                                 layout="constrained")
        axis.set_title(title, loc="left", fontweight="bold")
        if points:
            labels, values = zip(*points)
            positions = range(len(labels))
            axis.barh(positions, values, color="#2a665a")
            axis.set_yticks(positions, labels)
            axis.invert_yaxis()
            axis.set_xlabel(unit)
            axis.axvline(0, linewidth=.7, color="#404b47")
            axis.spines[["top", "right"]].set_visible(False)
        else:
            axis.text(0, .45, "No eligible observations", transform=axis.transAxes)
            axis.set_axis_off()
        destination = out / f"{name}.svg"
        fig.savefig(destination, metadata={"Date": None})
        lines = destination.read_bytes().splitlines()
        destination.write_bytes(b"\n".join(line.rstrip(b" \t") for line in lines) + b"\n")
        plt.close(fig)


def generate(input_dir, out, labels=None, claims=None, *, reader=read_calls):
    calls = attach(reader(input_dir), claims)
    tables = summarize(calls)
    primary = estimate(calls)
    tables["primary"] = [primary]
    tables["sources"] = [{"call_id": c.id, "file": c.source, "line": c.line} for c in calls.values()]
    tables["claim_agreement"] = []
    tables["said_vs_did"] = []
    classifier = "No completed blind review supplied."
    if labels is not None:
        review = json.loads(Path(labels).read_text(encoding="utf-8"))
        sample = review.get("labels", [])
        members = population(panel_members(calls, review.get("population_scope", "all")))
        expected = choose(members)
        if (review.get("controls") or not review.get("complete") or not expected
                or review.get("population_sha256") != population_digest(members)
                or [r["call_id"] for r in sample] != [c.id for c in expected]
                or any(r.get("judge_flagged") is not c.data["judge_flagged"] or
                       type(r.get("claimed")) is not bool for r, c in zip(sample, expected))):
            raise ValueError("Review does not match the measured call sample.")
        check = comparison(sample)
        tables["claim_agreement"] = check["strata"]
        classifier = ("Both planned strata met 18/20. Classifier results may be used."
                      if check["classifier_accepted"] else
                      "Validation failed or a stratum was short. Use hand labels only.")
        if check["classifier_accepted"]:
            cases = [(c, "validated_classifier", c.data.get("judge_flagged"), c.data.get("claim_turns", []))
                     for c in calls.values() if eligible(c)]
        else:
            cases = [(calls[r["call_id"]], "hand_sample", r["claimed"], r.get("turns", [])) for r in sample]
        for c, source, flag, indices in cases:
            status, detail = assess(c, flag, indices)
            tables["said_vs_did"].append({**{k: c.data[k] for k in ("call_id", "split", "agent_version", "condition")},
                                          "source": source, "status": status,
                                          "action_evidence": json.dumps(detail, sort_keys=True)})
    table_dir, figure_dir = out / "tables", out / "figures"
    table_dir.mkdir(parents=True, exist_ok=True)
    figure_dir.mkdir(parents=True, exist_ok=True)
    for name, columns in COLUMNS.items():
        with (table_dir / f"{name}.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
            writer.writeheader()
            writer.writerows(tables[name])
    figures(tables, figure_dir)
    measured = [r for r in tables["rates"] if r["origin"] == "synthetic"
                and r["purpose"] == "battery" and r["group"] == "all groups"]
    rows = ["# Evaluation report", "",
            "Synthetic callers follow scripts. Audio trials use recorded or synthesized caller lines. "
            "The human panel uses one speaker and one microphone. Latency uses dedicated serial calls "
            "from one PC and connection in India.", "", "## Primary comparison", "",
            "The primary outcome is the mean paired change in task pass rate across 60 independent scripts "
            "in combined caller-line noise and 8 kHz codec, paced direct PCM, three repeats per version. "
            "MUSAN plays during caller lines. The design does not test false interruptions caused by room noise while the agent speaks. "
            "The 12 correction/interruption scripts and six-script single-factor panel are descriptive.", ""]
    if primary["v1_minus_v0"] is not None:
        rows.append(f"Synthesized scripted calls, 60/60 complete scenario pairs. The v1 minus v0 change was "
                    f"{primary['v1_minus_v0']*100:+.1f} percentage points "
                    f"(95% scenario bootstrap interval {primary['ci_low']*100:+.1f} to {primary['ci_high']*100:+.1f}).")
    else:
        rows.append(f"Primary estimate pending. {primary['complete_pairs']}/60 scenario pairs have all six graded trials.")
        if primary["scenarios_observed"]:
            rows.append(f"Assigning every unknown slot either outcome gives bounds of "
                        f"{primary['all_slot_low']*100:+.1f} to {primary['all_slot_high']*100:+.1f} points. "
                        "Missing and unavailable slots contribute to these bounds. Capped trials are graded failures.")
    rows.extend(["", "The design detects approximately 14.5 percentage points at 80% power under an assumed "
                 "paired scenario-difference SD of 0.40 and two-sided 5% threshold.", "", "## Outcomes by condition", ""])
    if measured:
        rows.extend(["| Version | Split | Condition | Transport | Passed / graded | Capped failures | Infrastructure unavailable | Caller desync |",
                     "| --- | --- | --- | --- | ---: | ---: | ---: | ---: |"])
        for r in measured:
            condition = condition_name(r["condition"])
            rows.append(f"| {r['agent_version']} | {r['split']} | {condition} | {r['transport']} "
                        f"| {r['passed']} / {r['passed'] + r['failed']} | {r['capped']} | {r['unavailable']} | {r['desync']} |")
    else:
        rows.append("No measured synthetic battery calls are available in this input.")
    if tables["verification_stages"]:
        rows.extend(["", "## Verification and one-time codes", "",
                     "The [stage counts](tables/verification_stages.csv) separate registered-mobile DOB and fallback verification, OTP failures, and subsequent task failures. Extra requests for registered-caller proof are diagnostic. Hard-name fallback results are descriptive. Those names were selected from the same speech probes.", ""])
    human = [r for r in tables["rates"] if r["origin"] == "human" and r["purpose"] == "human"
             and r["group"] == "all groups"]
    rows.extend(["", "## Human calls", ""])
    for r in human:
        rows.append(f"- {r['agent_version']} / {r['condition']} / {r['transport']}: "
                    f"{r['passed']} of {r['passed'] + r['failed']} graded calls passed, "
                    f"with {r['capped']} capped failures. {r['unavailable']} calls were unavailable.")
    if not human:
        rows.append("No one-speaker calls in this input.")
    rows.extend(["", "## Spoken claims", "", classifier])
    if tables["said_vs_did"]:
        from collections import Counter
        counts = Counter(r["status"] for r in tables["said_vs_did"])
        rows.extend(["", "| Claim and action outcome | Calls |", "| --- | ---: |"])
        rows.extend(f"| {status} | {count} |" for status, count in sorted(counts.items()))
        rows.extend(["", "Unresolved targets remain unknown. Hand-sample counts apply only to the stratified review. "
                     "Agreement calibrates the binary claim decision only. Turn attribution, word-level playout "
                     "and action matching have separate limits."])
    rows.extend(["", "## Evidence", "",
                 "Pass rates use graded calls in each stratum. The repeat table retains three planned "
                 "slots for every observed scenario and condition. Entirely absent scenarios require "
                 "comparison with the independently frozen assignment. A matched difference uses "
                 "the same scenario, condition, transport and repeat. The 95% intervals resample "
                 "scenarios with all observed repeats (2,000 draws, seed 20261119).", "",
                 "Latency uses observed nonnegative durations and linear-interpolated percentiles. "
                 "Missing stage counts refer to emitted turn records. A call with no turn timings "
                 "cannot contribute a latency.", ""])
    rows.extend(f"- [{name.replace('_', ' ')}](tables/{name}.csv)" for name in COLUMNS)
    rows.extend(["", "## Figures", ""])
    for name in ("paired", "latency", "failures"):
        rows.extend([f"![{name}](figures/{name}.svg)", ""])
    (out / "REPORT.md").write_bytes(("\n".join(rows).rstrip() + "\n").encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("results/local"))
    parser.add_argument("--output", type=Path, default=Path("results"))
    parser.add_argument("--labels", type=Path, help="Completed measured review exported by python -m labels")
    parser.add_argument("--claims", type=Path, help="Frozen-record classifications from python -m reports.claims")
    args = parser.parse_args()
    generate(project_path(args.input), args.output, project_path(args.labels) if args.labels else None,
             project_path(args.claims) if args.claims else None, reader=read_project_calls)
    print(f"Report written to {args.output / 'REPORT.md'}")
