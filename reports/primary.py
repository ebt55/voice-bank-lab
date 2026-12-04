"""Preregistered equal-scenario estimates for the primary and co-primary acoustic conditions."""

from collections import defaultdict
import math
import random
from statistics import NormalDist, fmean

from .metrics import percentile


SCENARIOS = 60
REPEATS = 3
VERSIONS = ("v0", "v1")
COPRIMARY_CONDITIONS = ("clean", "noise_codec")
STRATA_PLANNED = {"registered": 42, "fallback": 18}


def detectable_change(sd=.40, n=SCENARIOS):
    """Planning assumption for paired scenario differences, two-sided 5%, 80% power."""
    normal = NormalDist()
    return (normal.inv_cdf(.975) + normal.inv_cdf(.8)) * sd / math.sqrt(n)


def _betacf(a, b, x):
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


def _betainc(a, b, x):
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                     + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _paired_t_pvalue(differences):
    """Two-sided paired Student-t p-value for mean(differences) == 0."""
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


def _call_stratum(row):
    path = row.get("verification_path")
    if path == "registered_mobile":
        return "registered"
    if path == "fallback":
        return "fallback"
    calling = row.get("calling_from") or row.get("assigned_calling_from")
    if calling == "registered":
        return "registered"
    if calling == "other":
        return "fallback"
    return None


def _estimate_core(calls, condition="noise_codec", *, scenarios_planned=SCENARIOS, stratum=None):
    slots = defaultdict(dict)
    counts = {v: {"passed": 0, "graded": 0, "capped": 0, "unavailable": 0} for v in VERSIONS}
    for call in calls.values():
        r = call.data
        if (r["split"], r["condition"], r.get("transport"), r["origin"], r["purpose"]) != (
                "heldout", condition, "direct_pcm", "synthetic", "battery"):
            continue
        if stratum is not None and _call_stratum(r) != stratum:
            continue
        version = r["agent_version"]
        if version not in VERSIONS:
            continue
        index = (version, r["repeat"])
        case = slots[r["scenario_id"]]
        if type(r["repeat"]) is not int or not 1 <= r["repeat"] <= REPEATS or index in case:
            raise ValueError("Duplicate or invalid primary trial slot.")
        outcome = call.task_outcome
        case[index] = outcome
        c = counts[version]
        c["capped"] += int(call.capped)
        if outcome is None:
            c["unavailable"] += 1
        else:
            c["graded"] += 1
            c["passed"] += int(outcome)
    if len(slots) > scenarios_planned:
        raise ValueError(f"Primary observations exceed the frozen {scenarios_planned}-scenario assignment.")
    differences = []
    for _, group in sorted(slots.items()):
        if len(group) == 2 * REPEATS and all(value is not None for value in group.values()):
            scores = [sum(group[v, i] for i in range(1, REPEATS + 1)) / REPEATS for v in VERSIONS]
            differences.append(scores[1] - scores[0])
    total = scenarios_planned * REPEATS
    v0, v1 = (counts[v] for v in VERSIONS)
    low = (v1["passed"] - v0["passed"] - (total - v0["graded"])) / total
    high = (v1["passed"] + (total - v1["graded"]) - v0["passed"]) / total
    complete = len(differences) == scenarios_planned
    point = fmean(differences) if differences else None
    draws = []
    if complete:
        rng = random.Random(20261119)
        draws = [fmean(rng.choices(differences, k=scenarios_planned)) for _ in range(2000)]
    row = {
        "scenarios_planned": scenarios_planned, "scenarios_observed": len(slots), "complete_pairs": len(differences),
        "trials_per_version": total, "v1_minus_v0": point if complete else None,
        "ci_low": percentile(draws, .025), "ci_high": percentile(draws, .975),
        "complete_pair_sensitivity": point, "all_slot_low": low, "all_slot_high": high,
        "planning_sd": .40, "planning_mde": detectable_change(n=scenarios_planned),
    }
    for v, c in counts.items():
        row.update({f"{v}_{key}": n for key, n in c.items()})
        row[f"{v}_missing"] = total - c["graded"] - c["unavailable"]
    return row, differences, complete


def estimate(calls, condition="noise_codec"):
    row, _, _ = _estimate_core(calls, condition=condition, scenarios_planned=SCENARIOS)
    return row


def estimate_coprimary(calls, *, alpha=0.05):
    """Co-primary paired estimates for clean + noise_codec with registered/fallback strata and Holm-Bonferroni."""
    raw = {}
    p_values = {}
    for cond in COPRIMARY_CONDITIONS:
        row, diffs, complete = _estimate_core(calls, condition=cond, scenarios_planned=SCENARIOS)
        p_val = _paired_t_pvalue(diffs) if complete else None
        strata = {}
        for name, planned in STRATA_PLANNED.items():
            s_row, s_diffs, s_complete = _estimate_core(calls, condition=cond, scenarios_planned=planned, stratum=name)
            strata[name] = {**s_row, "stratum": name, "p_value": _paired_t_pvalue(s_diffs) if s_complete else None}
        raw[cond] = {**row, "condition": cond, "p_value": p_val, "holm_p_value": None,
                     "significant": None, "strata": strata}
        if p_val is not None:
            p_values[cond] = p_val
    # Holm-Bonferroni step-down across the m=len(COPRIMARY_CONDITIONS) pre-registered co-primary endpoints.
    m = len(COPRIMARY_CONDITIONS)
    ordered = sorted(p_values.items(), key=lambda item: (item[1], item[0]))
    running_max = 0.0
    for rank, (cond, p_val) in enumerate(ordered):
        adjusted = min(1.0, max(running_max, (m - rank) * p_val))
        running_max = adjusted
        raw[cond]["holm_p_value"] = adjusted
        raw[cond]["significant"] = adjusted < alpha
    return {
        "correction": "holm_bonferroni",
        "alpha": alpha,
        "coprimary_conditions": list(COPRIMARY_CONDITIONS),
        "strata_planned": dict(STRATA_PLANNED),
        "conditions": raw,
    }


if __name__ == "__main__":
    for sd in (.25, .40, .50):
        print(f"60 paired scenarios, SD {sd:.2f}: approximate detectable change {100*detectable_change(sd):.1f} pp")
