"""Reproduce the fresh-caller design using only published aggregate evidence."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import hashlib
import json
from math import ceil, isfinite, sqrt
from pathlib import Path
import random
from statistics import NormalDist, mean, variance


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/evidence"
PACK_COUNTS = {"single": 18, "multi": 9, "policy": 7, "refusal": 8, "correction": 6, "barge": 6, "hinglish": 6}
CONDITIONS = ("clean", "noise_codec")
ARMS = ("v0", "v2.2")
SEED = 20261204
SCENARIOS = 4 * sum(PACK_COUNTS.values())
NORMAL = NormalDist()


def read(path):
    return json.loads(path.read_bytes())


def wave_plan(seed=SEED):
    """Anonymous ordinals. The custodian binds each ordinal to its sealed script once."""
    rng = random.Random(seed)
    waves = []
    for repeat in (1, 2):
        packs = [[(pack, case) for case in range(1, 61)] for pack in range(1, 5)]
        for pack in packs:
            rng.shuffle(pack)
        blocks = []
        for same_rank in zip(*packs):
            group = list(same_rank)
            rng.shuffle(group)
            for pack, case in group:
                index = len(blocks)
                block = []
                for j in range(2):
                    condition = (index + repeat + j) % 2
                    first_arm = (index // 2 + condition + repeat) % 2
                    for arm in (first_arm, 1 - first_arm):
                        block.append((repeat, pack, case, CONDITIONS[condition], ARMS[arm]))
                blocks.append(block)
        # A four-call block contains both complete pairs. The last wave stops at the round boundary.
        for offset in range(0, len(blocks), 37):
            waves.append([slot for block in blocks[offset:offset + 37] for slot in block])
    return waves


def historical_budget(first, last, repeats):
    calls = SCENARIOS * len(ARMS) * len(CONDITIONS) * repeats
    multiplier = Decimal(calls) / Decimal(last["terminal_calls"])
    billing = last["billing"]
    speech = Decimal(billing["deepgram_wave"]["posted_nusd"]) / Decimal(10**9) * multiplier
    model = Decimal(str(billing["openai_llm_all_attempts_usd"])) * multiplier
    caller = Decimal(str(first["billing"]["caller_tts_usd"])) * 4
    return {key: round(float(value), 6) for key, value in {
        "deepgram": speech, "openai_agent": model, "openai_caller": caller, "total": speech + model + caller
    }.items()}


def per_condition_power(effect, sd, alpha):
    boundary = NORMAL.inv_cdf(1 - alpha / 2)
    shift = effect * sqrt(SCENARIOS) / sd
    return NORMAL.cdf(shift - boundary) + NORMAL.cdf(-shift - boundary)


def power_table(vectors):
    rows = {}
    if len(vectors) != 60 or any(x["repeats"] != 3 for x in vectors):
        raise ValueError("The variance estimate requires the original 60 three-repeat paired observations")
    for col in ("clean", "noise"):
        pairs = [(v[col + "_v0_passes"], v[col + "_alt_passes"]) for v in vectors]
        # k(3-k)/6 is the unbiased within-scenario single-trial Bernoulli variance.
        between_and_within = variance((b - a) / 3 for a, b in pairs)
        within = mean((a * (3 - a) + b * (3 - b)) / 6 for a, b in pairs)
        for repeats in (2, 3):
            sd = sqrt(between_and_within + (1 / repeats - 1 / 3) * within)
            # Approximate cluster sensitivity assumes 4.8 scripts per fictional customer.
            cluster_sd = sd * sqrt(1 + (SCENARIOS / 50 - 1) * .10)
            rows[f"{col}_{repeats}"] = {
                "scenario_sd": round(sd, 6),
                "power_alpha_025_at_3_5_8pp": [round(per_condition_power(d, sd, .025), 4) for d in (.03, .05, .08)],
                "power_alpha_05_at_8pp": round(per_condition_power(.08, sd, .05), 4),
                "power_alpha_025_at_8pp_customer_icc_10pct": round(per_condition_power(.08, cluster_sd, .025), 4),
                "approx_mde_80pct_pp": round(100 * (NORMAL.inv_cdf(.9875) + NORMAL.inv_cdf(.8)) * sd / sqrt(SCENARIOS), 2),
            }
    return rows


def matched_usage(report):
    """Price transport-specific public calls. Keep early endings and never impute a missing cell."""
    pairs = defaultdict(list)
    for row in report["calls"]:
        if row["repeat"] in (1, 2):
            pairs[row["pair_id"]].append(row)
    usage = defaultdict(list)
    for rows in pairs.values():
        arms = {row["arm"] for row in rows}
        cells = {(row["case"], row["type"], row["condition"]) for row in rows}
        if len(rows) != 2 or arms != set(ARMS) or len(cells) != 1:
            continue
        if not all(row["session_bound"] and row["meter_complete"] and row["billing"] == "settled"
                   and all(type(row[k]) is int and row[k] >= 0 for k in
                           ("aura_submitted_chars", "nova_rounded_seconds", "openai_nusd", "deepgram_nusd"))
                   for row in rows):
            continue
        for row in rows:
            usage[row["type"], row["condition"], row["arm"]].append(row)
    fields = ("aura_submitted_chars", "nova_rounded_seconds", "openai_nusd", "deepgram_nusd")
    totals = dict.fromkeys(fields, 0.)
    missing = []
    for kind, count in PACK_COUNTS.items():
        for condition in CONDITIONS:
            for arm in ARMS:
                group = usage[kind, condition, arm]
                if not group:
                    missing.append([kind, condition, arm])
                    continue
                for key in fields:
                    totals[key] += mean(r[key] for r in group) * (4 * count * 2)
    return {"matched_metered_pairs": sum(map(len, usage.values())) // 2, "missing_cells": missing,
            "projected_1920_calls_excludes_fixed_caller_tts": None if missing else
            {key: round(val) for key, val in totals.items()}}


def _resource_limits(rows, existing_caps, *, all_preflights=False):
    fields = {"input_tokens": "input_tokens", "output_tokens": "output_tokens", "request_output": "max_request_output_tokens",
              "audio_seconds": "nova_rounded_seconds", "wall_seconds": "wall_seconds", "input_preflight": "input_token_preflight",
              "aura_chars": "aura_submitted_chars", "generated_chars": "generated_agent_chars"}
    all_eligible = [row for row in rows if row["termination"] == "completed"
                    and row.get("eligible_for_type_maxima") is True and row.get("resource_observation_complete") is True
                    and row.get("speech_meter_complete") is True and row.get("openai_nusd") is not None
                    and all(type(row.get(k)) in (int, float) and isfinite(row[k]) and row[k] >= 0 for k in fields.values())]
    limit_table = {}
    for kind in PACK_COUNTS:
        eligible = [row for row in all_eligible if row["type"] == kind]
        observed = {arm: sum(r["arm"] == arm for r in eligible) for arm in ARMS}
        pool = [arm for arm in ARMS if not observed[arm]]
        selected = eligible + [r for r in all_eligible if r["arm"] in pool]
        proposal = None
        if {r["arm"] for r in selected} == set(ARMS):
            maxima = {name: max(r[key] for r in selected) for name, key in fields.items()}
            preflight = maxima.pop("input_preflight")
            maxima["agent_chars"] = max(maxima.pop("aura_chars"), maxima.pop("generated_chars"))
            proposal = {k: max(existing_caps[kind][k], ceil(2 * v)) for k, v in maxima.items()}
            if all_preflights:
                preflight = max([preflight] + [r["input_token_preflight"] for r in rows if r["type"] == kind
                                and type(r.get("input_token_preflight")) is int])
            proposal["input_tokens"] = max(proposal["input_tokens"], ceil(preflight))
        limit_table[kind] = {"normally_completed_and_metered": observed,
                             "common_reservation_floor": None if pool else proposal,
                             "pooled_arms": pool, "provisional_caps": proposal}
    result = {"direct_only_cap_review": limit_table}
    if all_preflights:
        coverage = Counter((r["type"], r["arm"], r["condition"]) for r in all_eligible)
        result["normally_completed_by_condition"] = {
            kind: {arm: {condition: coverage[kind, arm, condition] for condition in CONDITIONS} for arm in ARMS}
            for kind in PACK_COUNTS
        }
    if all(entry["provisional_caps"] for entry in limit_table.values()):
        from runner.budget import Caps, ceiling
        blocks = []
        for kind, entry in limit_table.items():
            bound = ceiling(True, caps=Caps(**entry["provisional_caps"]), model_id="gpt-6-luna")
            blocks.extend([(4 * bound.llm, 4 * bound.deepgram)] * (4 * PACK_COUNTS[kind]))
        result["provisional_first_attempt_nusd"] = {
            "all_1920_openai": 2 * sum(a for a, b in blocks), "all_1920_deepgram": 2 * sum(b for a, b in blocks),
            "maximum_148_call_wave_combined": sum(sorted((a + b for a, b in blocks), reverse=True)[:37])}
    return result


def public_sizing(reports):
    """Size the common limits across distinct matched cohorts, including denied input preflights."""
    if not reports or len({r["plan_sha256"] for r in reports}) != len(reports):
        raise ValueError("Choose distinct public qualification cohorts")
    rows = []
    for report in reports:
        if (report["mode"] != "live_direct_pcm" or report["arm_identities"] != reports[0]["arm_identities"]
                or report["type_caps_sha256"] != reports[0]["type_caps_sha256"]):
            raise ValueError("Size from the same direct transport, two policies and installed cap table")
        assignments = Counter((r["case"], r["type"], r.get("repeat", 1), r["condition"], r["arm"]) for r in report["calls"])
        expected = {(case, kind, repeat, condition, arm) for case, kind, repeat, _, _ in assignments
                    for condition in CONDITIONS for arm in ARMS}
        if not expected or set(assignments) != expected or set(assignments.values()) != {1}:
            raise ValueError("An enrolled public case or repeat lacks matched arms and conditions")
        if any(kind not in PACK_COUNTS for _, kind, _, _, _ in assignments):
            raise ValueError("Unknown task type in sizing inputs")
        rows.extend(report["calls"])
    caps = read(EVIDENCE / "paired-luna-sizing-review/review.json")["sizing_policy"]["caps_by_type"]
    return {"assignments": len(rows), "cohorts": [r["plan_sha256"] for r in reports],
            **_resource_limits(rows, caps, all_preflights=True)}


def direct_estimate(report, existing_caps):
    """Reweight one matched direct-PCM pair per type/condition. The provider settles the entire window."""
    rows = report["calls"]
    cells = {(r["type"], r["condition"], r["arm"]) for r in rows}
    expected = {(kind, condition, arm) for kind in PACK_COUNTS for condition in CONDITIONS for arm in ARMS}
    if cells != expected or len(rows) != len(expected):
        raise ValueError("Direct calibration needs one assigned observation in every type, condition and arm")
    dispositions = {arm: dict(Counter(r["termination"] for r in rows if r["arm"] == arm)) for arm in ARMS}
    result = {"assigned": len(rows), "terminations": dispositions, "expected_study_usage": None,
              **_resource_limits(rows, existing_caps)}
    posted = report.get("deepgram_posted_nusd")
    if (report.get("billing") != "posted" or type(posted) is not int or posted <= 0
            or not all(r.get("speech_meter_complete") is True and all(type(r.get(k)) is int and r[k] >= 0
                       for k in ("openai_nusd", "aura_submitted_chars", "nova_rounded_seconds")) for r in rows)):
        return result
    multiplier = [4 * PACK_COUNTS[r["type"]] * 2 for r in rows]
    def projected(key):
        return sum(r[key] * weight for r, weight in zip(rows, multiplier, strict=True))

    # Only the aggregate Deepgram debit is observed. Unit prices determine how the
    # mix changes the projection, never a per-call or per-model actual invoice.
    def scaled_speech(stt_nusd_per_minute):
        costs = [Decimal(r["aura_submitted_chars"] * 30_000) +
                 Decimal(r["nova_rounded_seconds"] * stt_nusd_per_minute) / 60 for r in rows]
        total = sum(costs)
        if total <= 0:
            raise ValueError("The posted speech window has no metered units")
        return round(Decimal(posted) * sum(cost * w for cost, w in zip(costs, multiplier, strict=True)) / total)

    result["expected_study_usage"] = {
        "nova_seconds": projected("nova_rounded_seconds"), "aura_chars": projected("aura_submitted_chars"),
        "openai_agent_nusd": projected("openai_nusd"),
        "deepgram_nusd_mix_weighted_at_multilingual_list": scaled_speech(5_800_000),
        "deepgram_nusd_mix_weighted_at_monolingual_list": scaled_speech(4_800_000),
        "deepgram_nusd_mix_weighted_at_reservation_tariff": scaled_speech(9_200_000),
    }
    return result


def build(browser=None, direct=None):
    waves = wave_plan()
    first, last = (read(EVIDENCE / f"heldout-v0-{arm}-aggregate.json") for arm in ("v1", "v2"))
    vectors = read(EVIDENCE / "heldout-v0-v2-anonymous-vectors.json")["vectors"]
    assignments = [slot for wave in waves for slot in wave]
    digest = hashlib.sha256(json.dumps(waves, separators=(",", ":")).encode()).hexdigest()
    output = {
        "scenario_count": SCENARIOS, "first_attempts": len(assignments), "wave_sizes": list(map(len, waves)),
        "per_round": dict(Counter(slot[0] for slot in assignments)), "anonymous_schedule_sha256": digest,
        "historical_length_estimate_usd": {r: historical_budget(first, last, r) for r in (2, 3)},
        "per_condition_planning_power": power_table(vectors),
    }
    if browser:
        output["public_chrome_proxy"] = matched_usage(read(browser))
    if direct:
        earlier = read(EVIDENCE / "paired-luna-sizing-review/review.json")["sizing_policy"]["caps_by_type"]
        pilot = direct_estimate(read(direct), earlier)
        output["public_direct_pcm"] = pilot
        rates = {arm: {name: counts.get(name, 0) / sum(counts.values()) for name in ("cost_envelope", "desync")}
                 for arm, counts in pilot["terminations"].items()}
        flags = []
        for name, limit, gap_limit in (("cost_envelope", .10, .10), ("desync", .30, .15)):
            flags.extend(f"{arm}:{name}" for arm in ARMS if rates[arm][name] > limit)
            if abs(rates[ARMS[0]][name] - rates[ARMS[1]][name]) > gap_limit:
                flags.append(f"arm_gap:{name}")
        pilot["proposed_readiness_screen"] = {"arm_rates": rates, "thresholds_exceeded": flags}
        usage = pilot["expected_study_usage"]
        if usage is not None:
            billion = Decimal(10**9)
            speech = Decimal(usage["deepgram_nusd_mix_weighted_at_multilingual_list"]) / billion
            agent = Decimal(usage["openai_agent_nusd"]) / billion
            caller = 4 * Decimal(str(first["billing"]["caller_tts_usd"]))
            pilot["current_voice_forecast_usd"] = {k: round(float(v), 6) for k, v in {
                "deepgram_speech": speech, "openai_agent": agent, "openai_caller_once": caller,
                "total": speech + agent + caller, "variable_work_plus_20pct": (speech + agent) * Decimal("1.20") + caller,
                "variable_work_plus_30pct": (speech + agent) * Decimal("1.30") + caller}.items()}
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser-summary", type=Path, help="Scrubbed, session-bound public calibration report")
    parser.add_argument("--direct-summary", type=Path, help="Public seven-type paired audio calibration and posted cohort debit")
    parser.add_argument("--sizing-summaries", type=Path, nargs="+", help="Combine matched public cohorts for cap sizing only")
    args = parser.parse_args()
    output = build(args.browser_summary, args.direct_summary)
    if args.sizing_summaries:
        output["combined_public_sizing"] = public_sizing([read(path) for path in args.sizing_summaries])
    print(json.dumps(output, indent=2))
