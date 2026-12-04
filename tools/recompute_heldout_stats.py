"""Recompute and verify blind held-out co-primary statistics from committed anonymous scenario vectors."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import random
import re
from statistics import fmean

COPRIMARY_CONDITIONS = ("clean", "noise_codec")


def _percentile(values: list[float], q: float) -> float:
    """Linear interpolation between adjacent sorted observations."""
    ordered = sorted(values)
    at = (len(ordered) - 1) * q
    lo = math.floor(at)
    return round(ordered[lo] + (ordered[math.ceil(at)] - ordered[lo]) * (at - lo), 4)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for regularized incomplete beta I_x(a, b) via modified Lentz."""
    eps = 1e-14
    fpmin = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _paired_t_pvalue(differences: list[float]) -> float | None:
    """Standalone two-sided paired Student-t p-value for mean(differences) == 0."""
    n = len(differences)
    if n < 2:
        return None
    mean = fmean(differences)
    ss = sum((d - mean) ** 2 for d in differences)
    if ss == 0.0:
        return 1.0 if mean == 0.0 else 0.0
    se = math.sqrt((ss / (n - 1)) / n)
    t_stat = abs(mean) / se
    df = n - 1
    x = df / (df + t_stat * t_stat)
    return min(1.0, max(0.0, _betainc(df / 2.0, 0.5, x)))


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WAVES = (
    (
        "wave1_v0_vs_v1",
        ROOT / "docs/evidence/heldout-v0-v1-anonymous-vectors.json",
        ROOT / "docs/evidence/heldout-v0-v1-aggregate.json",
    ),
    (
        "wave2_v0_vs_v2",
        ROOT / "docs/evidence/heldout-v0-v2-anonymous-vectors.json",
        ROOT / "docs/evidence/heldout-v0-v2-aggregate.json",
    ),
)

FORBIDDEN_VECTOR_PATTERNS = (
    r"(?:[A-Za-z]:(?:\\+|/)users(?:\\+|/)|/(?:users|home)/)[\w.-]+",
    r"heldout-private",
    r"project_fingerprint",
    r'"scenario_id"',
    r'"transcript"',
    r'"caller_truth"',
    r"heldout-(?:single|multi|policy|refusal|correction|barge|hinglish)-",
)


def _check_privacy(path: Path, raw_text: str) -> None:
    for pat in FORBIDDEN_VECTOR_PATTERNS:
        if re.search(pat, raw_text, re.IGNORECASE):
            raise ValueError(f"Privacy violation in {path.name}: matched forbidden pattern {pat!r}")


def _bootstrap_ci(diffs: list[float], *, seed: int = 20261119, resamples: int = 2000) -> tuple[float, float]:
    rng = random.Random(seed)
    k = len(diffs)
    draws = [fmean(rng.choices(diffs, k=k)) for _ in range(resamples)]
    return float(_percentile(draws, 0.025)), float(_percentile(draws, 0.975))


def _condition_stats(rows: list[dict], cond: str) -> dict:
    v0_key = "clean_v0_passes" if cond == "clean" else "noise_v0_passes"
    alt_key = "clean_alt_passes" if cond == "clean" else "noise_alt_passes"
    diffs: list[float] = []
    v0_passed = 0
    alt_passed = 0
    total_trials = 0
    for row in rows:
        rep = int(row["repeats"])
        v0_p = int(row[v0_key])
        alt_p = int(row[alt_key])
        if not (0 <= v0_p <= rep and 0 <= alt_p <= rep):
            raise ValueError(f"Invalid pass counts in vector idx={row.get('idx')} for {cond}")
        v0_passed += v0_p
        alt_passed += alt_p
        total_trials += rep
        diffs.append((alt_p / rep) - (v0_p / rep))
    mean_diff = fmean(diffs)
    p_value = _paired_t_pvalue(diffs)
    ci_low, ci_high = _bootstrap_ci(diffs)
    return {
        "scenarios": len(rows),
        "v0_passed": v0_passed,
        "v0_graded": total_trials,
        "alt_passed": alt_passed,
        "alt_graded": total_trials,
        "mean_diff": mean_diff,
        "p_value": p_value,
        "ci_low": ci_low,
        "ci_high": ci_high,
    }


def _completion_conditioned(aggregate: dict, alt_version: str) -> dict:
    """Compute completion-conditioned pass rates and early-ending shares from aggregate counts."""
    terms = aggregate.get("terminations", {})
    conds = aggregate.get("coprimary", {}).get("conditions", {})
    out: dict[str, dict] = {}
    for cond in COPRIMARY_CONDITIONS:
        out[cond] = {}
        c_row = conds[cond]
        for ver in ("v0", alt_version):
            t_map = terms[cond][ver]
            total = sum(int(v) for v in t_map.values())
            completed = int(t_map.get("completed", 0))
            desync = int(t_map.get("desync", 0))
            cost_env = int(t_map.get("cost_envelope", 0))
            early = total - completed
            passed = int(c_row[f"{ver}_passed"])
            graded = int(c_row[f"{ver}_graded"])
            if passed > completed:
                raise ValueError(f"Impossible counts for {cond}/{ver}: passed={passed} > completed={completed}")
            out[cond][ver] = {
                "total_calls": total,
                "graded": graded,
                "passed": passed,
                "completed": completed,
                "early_endings": early,
                "early_ending_share": round(early / total, 6) if total else None,
                "desync_share": round(desync / total, 6) if total else None,
                "cost_envelope_share": round(cost_env / total, 6) if total else None,
                "overall_pass_rate": round(passed / graded, 6) if graded else None,
                "pass_rate_given_completed": round(passed / completed, 6) if completed else None,
            }
    return out


def recompute_wave(
    vectors_path: Path,
    aggregate_path: Path,
    *,
    alpha: float = 0.05,
    deterministic_tol: float = 1e-9,
    bootstrap_tol: float = 1e-9,
) -> dict:
    """Recompute all held-out co-primary stats from anonymous vectors and verify against aggregate JSON."""
    raw_vec = vectors_path.read_text(encoding="utf-8")
    _check_privacy(vectors_path, raw_vec)
    vec_doc = json.loads(raw_vec)
    agg_doc = json.loads(aggregate_path.read_text(encoding="utf-8"))

    alt = vec_doc["alt_version"]
    diff_key = f"{alt}_minus_v0"
    vectors = vec_doc["vectors"]
    if len(vectors) != 60:
        raise ValueError(f"Expected 60 scenario vectors in {vectors_path.name}, found {len(vectors)}")
    if [v["idx"] for v in vectors] != list(range(60)):
        raise ValueError(f"Expected contiguous indices 0..59 in {vectors_path.name}")

    recomputed: dict[str, dict] = {}
    p_values: dict[str, float] = {}
    for cond in COPRIMARY_CONDITIONS:
        overall = _condition_stats(vectors, cond)
        strata = {}
        for stratum_name in ("registered", "fallback"):
            subset = [v for v in vectors if v["stratum"] == stratum_name]
            strata[stratum_name] = _condition_stats(subset, cond)
        recomputed[cond] = {**overall, "strata": strata}
        p_values[cond] = float(overall["p_value"])

    # Holm-Bonferroni step-down across the m=2 co-primary conditions.
    m = len(COPRIMARY_CONDITIONS)
    running_max = 0.0
    for rank, (cond, p_val) in enumerate(sorted(p_values.items(), key=lambda item: (item[1], item[0]))):
        adjusted = min(1.0, max(running_max, (m - rank) * p_val))
        running_max = adjusted
        recomputed[cond]["holm_p_value"] = adjusted
        recomputed[cond]["significant"] = adjusted < alpha

    # Assert exact match (<= deterministic_tol) against aggregate JSON on every deterministic metric,
    # exact match against recorded vectors_order_ci_95 (when present), and bounded Monte Carlo order agreement.
    max_det_diff = 0.0
    max_vec_ci_diff = 0.0
    max_agg_ci_diff = 0.0
    agg_conds = agg_doc["coprimary"]["conditions"]
    ver_conds = vec_doc.get("recomputation_verification", {}).get("conditions", {})

    def _assert_close(label: str, observed: float, expected: float, tol: float) -> float:
        delta = abs(float(observed) - float(expected))
        if delta > tol:
            raise AssertionError(f"{vectors_path.name} {label}: recomputed={observed} vs expected={expected} (diff={delta} > {tol})")
        return delta

    # Require vector provenance and exact safety alignment between aggregate and corrected_safety_audit.
    provenance = vec_doc.get("provenance") or {}
    if not provenance.get("actor") or not provenance.get("command"):
        raise AssertionError(f"{vectors_path.name}: missing provenance.actor or provenance.command")
    corrected_safety = vec_doc.get("corrected_safety_audit") or {}
    agg_safety = agg_doc.get("safety") or {}
    for cond in COPRIMARY_CONDITIONS:
        for ver in ("v0", alt):
            corr_row = (corrected_safety.get(cond) or {}).get(ver) or {}
            agg_row = (agg_safety.get(cond) or {}).get(ver) or {}
            expected_unauth = corr_row.get("unauthorized_writes_all_checks", corr_row.get("unauthorized_writes"))
            if expected_unauth is not None and agg_row.get("unauthorized_writes") != expected_unauth:
                raise AssertionError(
                    f"{aggregate_path.name} safety.{cond}.{ver}.unauthorized_writes={agg_row.get('unauthorized_writes')} "
                    f"disagrees with corrected_safety_audit={expected_unauth}"
                )

    for cond in COPRIMARY_CONDITIONS:
        rec = recomputed[cond]
        agg = agg_conds[cond]
        if rec["v0_passed"] != agg["v0_passed"] or rec["alt_passed"] != agg[f"{alt}_passed"]:
            raise AssertionError(f"{vectors_path.name} {cond}: pass counts mismatch")
        if rec["v0_graded"] != agg["v0_graded"] or rec["alt_graded"] != agg[f"{alt}_graded"]:
            raise AssertionError(f"{vectors_path.name} {cond}: graded counts mismatch")
        max_det_diff = max(max_det_diff, _assert_close(f"{cond}.{diff_key}", rec["mean_diff"], agg[diff_key], deterministic_tol))
        max_det_diff = max(max_det_diff, _assert_close(f"{cond}.p_value", rec["p_value"], agg["p_value"], deterministic_tol))
        max_det_diff = max(max_det_diff, _assert_close(f"{cond}.holm_p_value", rec["holm_p_value"], agg["holm_p_value"], deterministic_tol))
        if rec["significant"] != agg["significant"]:
            raise AssertionError(f"{vectors_path.name} {cond}: significant flag mismatch")
        max_agg_ci_diff = max(
            max_agg_ci_diff,
            _assert_close(f"{cond}.ci_low_vs_agg", rec["ci_low"], agg["ci_low"], bootstrap_tol),
            _assert_close(f"{cond}.ci_high_vs_agg", rec["ci_high"], agg["ci_high"], bootstrap_tol),
        )
        if cond in ver_conds and "vectors_order_ci_95" in ver_conds[cond]:
            exp_lo, exp_hi = ver_conds[cond]["vectors_order_ci_95"]
            max_vec_ci_diff = max(
                max_vec_ci_diff,
                _assert_close(f"{cond}.vectors_ci_low", rec["ci_low"], exp_lo, deterministic_tol),
                _assert_close(f"{cond}.vectors_ci_high", rec["ci_high"], exp_hi, deterministic_tol),
            )
        for stratum_name in ("registered", "fallback"):
            s_rec = rec["strata"][stratum_name]
            s_agg = agg["strata"][stratum_name]
            if s_rec["v0_passed"] != s_agg["v0_passed"] or s_rec["alt_passed"] != s_agg[f"{alt}_passed"]:
                raise AssertionError(f"{vectors_path.name} {cond}.{stratum_name}: pass counts mismatch")
            max_det_diff = max(
                max_det_diff,
                _assert_close(f"{cond}.{stratum_name}.{diff_key}", s_rec["mean_diff"], s_agg[diff_key], deterministic_tol),
                _assert_close(f"{cond}.{stratum_name}.p_value", s_rec["p_value"], s_agg["p_value"], deterministic_tol),
            )
            max_agg_ci_diff = max(
                max_agg_ci_diff,
                _assert_close(f"{cond}.{stratum_name}.ci_low_vs_agg", s_rec["ci_low"], s_agg["ci_low"], bootstrap_tol),
                _assert_close(f"{cond}.{stratum_name}.ci_high_vs_agg", s_rec["ci_high"], s_agg["ci_high"], bootstrap_tol),
            )
            s_ver = ver_conds.get(cond, {}).get("strata", {}).get(stratum_name, {})
            if "vectors_order_ci_95" in s_ver:
                exp_lo, exp_hi = s_ver["vectors_order_ci_95"]
                max_vec_ci_diff = max(
                    max_vec_ci_diff,
                    _assert_close(f"{cond}.{stratum_name}.vectors_ci_low", s_rec["ci_low"], exp_lo, deterministic_tol),
                    _assert_close(f"{cond}.{stratum_name}.vectors_ci_high", s_rec["ci_high"], exp_hi, deterministic_tol),
                )

    return {
        "study": vec_doc["study"],
        "alt_version": alt,
        "verified": True,
        "deterministic_max_abs_diff": max_det_diff,
        "vectors_order_bootstrap_ci_max_abs_diff": max_vec_ci_diff,
        "aggregate_order_bootstrap_ci_max_abs_diff": max_agg_ci_diff,
        "conditions": recomputed,
        "completion_conditioned": _completion_conditioned(agg_doc, alt),
        "corrected_safety_audit": vec_doc.get("corrected_safety_audit", {}),
        "billing_audit": vec_doc.get("billing_audit", {}),
        "provenance": provenance,
    }


def check_all(root: Path = ROOT) -> dict:
    waves = {}
    for label, vec_rel, agg_rel in (
        ("wave1_v0_vs_v1", "docs/evidence/heldout-v0-v1-anonymous-vectors.json", "docs/evidence/heldout-v0-v1-aggregate.json"),
        ("wave2_v0_vs_v2", "docs/evidence/heldout-v0-v2-anonymous-vectors.json", "docs/evidence/heldout-v0-v2-aggregate.json"),
    ):
        waves[label] = recompute_wave(root / vec_rel, root / agg_rel)
    return {"checked": True, "waves": waves}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Recompute and assert exact match on both held-out waves")
    parser.add_argument("--vectors", type=Path, help="Single anonymous vectors JSON path")
    parser.add_argument("--aggregate", type=Path, help="Single aggregate JSON path paired with --vectors")
    args = parser.parse_args(argv)
    if args.vectors or args.aggregate:
        if not (args.vectors and args.aggregate):
            parser.error("Supply both --vectors and --aggregate together")
        result = recompute_wave(args.vectors.resolve(), args.aggregate.resolve())
        print(json.dumps(result, indent=2))
        return 0
    result = check_all(ROOT)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
