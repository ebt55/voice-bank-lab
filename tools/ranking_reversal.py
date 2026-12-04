"""Reproduce the paired headline, exact sign-flip sensitivity and completion breakdown without a caller pack."""

import argparse
from collections import Counter, defaultdict
from fractions import Fraction
import gzip
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/evidence"
REPORT = EVIDENCE / "ranking-reversal.json"


def signflip(differences):
    distribution = Counter({0: 1})
    for value in differences:
        if value:
            nxt = Counter()
            for total, count in distribution.items():
                nxt[total + value] += count
                nxt[total - value] += count
            distribution = nxt
    observed = abs(sum(differences))
    return Fraction(sum(n for k, n in distribution.items() if abs(k) >= observed), sum(distribution.values()))


def wave(version):
    prefix = EVIDENCE / f"heldout-v0-{version}-anonymous-vectors.json"
    vectors = json.loads(prefix.read_bytes())["vectors"]
    aggregate = json.loads((EVIDENCE / f"heldout-v0-{version}-aggregate.json").read_bytes())
    if len(vectors) != 60 or len({row["idx"] for row in vectors}) != 60 or any(r["repeats"] != 3 for r in vectors):
        raise ValueError("Incomplete anonymous scenario assignment")
    endpoints = {}
    for name, field in (("clean", "clean"), ("noise_codec", "noise")):
        d = [r[field + "_alt_passes"] - r[field + "_v0_passes"] for r in vectors]
        a = aggregate["coprimary"]["conditions"][name]
        n = len(vectors) * 3
        base, candidate = sum(r[field + "_v0_passes"] for r in vectors), sum(r[field + "_alt_passes"] for r in vectors)
        if (base, candidate) != (a["v0_passed"], a[version + "_passed"]):
            raise ValueError("Anonymous pass counts differ from the reported aggregate")
        terms = aggregate["terminations"][name]
        c0, c1 = [terms[v]["completed"] for v in ("v0", version)]
        if max(base-c0, candidate-c1) > 0 or not min(c0, c1):
            raise ValueError("Invalid completion denominator")
        within0, within1 = Fraction(base, c0), Fraction(candidate, c1)
        completion = Fraction(c1-c0, n) * (within0+within1)/2
        conditional = (within1-within0) * Fraction(c1+c0, 2*n)
        if completion + conditional != Fraction(sum(d), n):
            raise ValueError("Completion terms do not explain the observed arithmetic difference")
        endpoints[name] = {"scenarios": len(d), "assigned_per_arm": n, "passed": [base, candidate],
                           "completed": [c0, c1], "desync": [terms[v]["desync"] for v in ("v0", version)],
                           "delta_pp": 100 * sum(d) / n, "ci_low_pp": a["ci_low"] * 100,
                           "ci_high_pp": a["ci_high"] * 100, "paired_t_holm_p": a["holm_p_value"],
                           "signflip_p": float(signflip(d)), "completion_component_pp": float(100*completion),
                           "pass_given_complete_component_pp": float(100*conditional)}
    first, second = sorted(endpoints.values(), key=lambda row: row["signflip_p"])
    first["signflip_holm_p"] = min(1., 2*first["signflip_p"])
    second["signflip_holm_p"] = max(first["signflip_holm_p"], second["signflip_p"])
    return endpoints


def public_text():
    folder = EVIDENCE / "dev-140-paired-text-v0-v1"
    grouped = defaultdict(dict)
    with gzip.open(folder / "calls.jsonl.gz", "rt", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            if row["termination"] != "infrastructure" and row.get("grade") is not None:
                key = (row["agent_version"], row["repeat"])
                group = grouped[row["scenario_id"]]
                if key in group:
                    raise ValueError("Duplicate public scenario arm and repeat")
                group[key] = int(row["grade"]["passed"])
    diffs = [sum(g["v1", i]-g["v0", i] for i in (1, 2, 3))
             for g in grouped.values() if all((v, i) in g for v in ("v0", "v1") for i in (1, 2, 3))]
    if len(grouped) != 140 or len(diffs) != 136:
        raise ValueError("Public scenario population differs from the archived cohort")
    arms = json.loads((folder / "summary.json").read_bytes())["arms"]
    for v in ("v0", "v1"):
        observed = [p for g in grouped.values() for (arm, _), p in g.items() if arm == v]
        if (sum(observed), len(observed)) != (arms[v]["passed"], arms[v]["graded"]):
            raise ValueError(f"Public {v} counts disagree with saved task grades")
    return {"scenarios": len(grouped), "complete_scenarios": len(diffs),
            "passed": [arms[v]["passed"] for v in ("v0", "v1")], "graded": [arms[v]["graded"] for v in ("v0", "v1")],
            "scenario_delta_pp": 100*sum(diffs)/(3*len(diffs))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_mutually_exclusive_group(required=True)
    cmd.add_argument("--check", action="store_true")
    cmd.add_argument("--write", action="store_true")
    args = parser.parse_args()
    report = {"schema": 1, "unit": "paired scenario, three repeats per arm", "dev_text": public_text(),
              "blind_audio": {version: wave(version) for version in ("v1", "v2")},
              "method": "Two-sided exact sign flips of the paired scenario differences, Holm correction within wave. "
                        "The original code uses the paired t-test and a scenario bootstrap interval. Completion and "
                        "conditional-pass components are a symmetric arithmetic decomposition, not a causal attribution."}
    if args.write:
        REPORT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    elif report != json.loads(REPORT.read_bytes()):
        raise ValueError("The stored ranking analysis differs from the public evidence")
    print(json.dumps({"dev_complete_scenarios": report["dev_text"]["complete_scenarios"],
                      "blind_scenarios_per_wave": 60, "wave1_audio_delta_pp":
                      [cond["delta_pp"] for cond in report["blind_audio"]["v1"].values()]}))


if __name__ == "__main__":
    main()
