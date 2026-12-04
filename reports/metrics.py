"""Summarize observed records without mixing conditions, origins or transports."""

from collections import Counter, defaultdict
import math
import random

from .records import failure_names


DIMENSIONS = ("origin", "purpose", "agent_version", "split", "condition", "transport", "group")
STAGES = ("client_audio_ms", "barge_stop_ms", "stt_final_ms", "llm_first_token_ms",
          "llm_done_ms", "tts_first_audio_ms")


def percentile(values, q):
    """Linear interpolation between adjacent sorted observations."""
    if not values:
        return None
    ordered = sorted(values)
    at = (len(ordered) - 1) * q
    lo = math.floor(at)
    return round(ordered[lo] + (ordered[math.ceil(at)] - ordered[lo]) * (at - lo), 4)


def summarize(calls):
    groups = defaultdict(list)
    trials = defaultdict(dict)
    latency = defaultdict(list)
    failures = Counter()
    endings = Counter()
    desync_rows = []
    for call in calls.values():
        row = call.data
        outcome = call.task_outcome
        key = tuple(row.get(field, "unknown") for field in DIMENSIONS)
        groups[key].append(call)
        groups[key[:-1] + ("all groups",)].append(call)
        if call.capped:
            endings[key + (row.get("cap_reason") or "unspecified",)] += 1
        if row.get("desync"):
            events = [edge for edge in row.get("branches", []) if edge.get("route") in {"hold","restate","otp_restate","reject_repeat","desync"}]
            desync_rows.append({**dict(zip(DIMENSIONS, key)), "call_id":call.id,
                                "scenario_id":row["scenario_id"], "events":len(events),
                                "terminal":row.get("termination")=="desync", "passed":outcome})
        if outcome is False:
            checks = ["cost_envelope"] if call.capped else failure_names(call) or ["unclassified"]
            for check in checks:
                failures[key + (check,)] += 1
        if row["purpose"] == "battery" and row["origin"] == "synthetic":
            scenario = key + (row["scenario_id"],)
            if row["repeat"] not in (1, 2, 3) or row["repeat"] in trials[scenario]:
                raise ValueError(f"invalid or duplicate battery repeat for {call.id}")
            trials[scenario][row["repeat"]] = call
        if row["purpose"] == "serial" and row["origin"] == "synthetic":
            for turn in row.get("latencies", []):
                for metric in STAGES:
                    value = turn.get(metric)
                    latency[key + (turn.get("tool_turn"), metric)].append(value)

    summary = []
    for key, members in sorted(groups.items()):
        values = [call.task_outcome for call in members]
        passed, failed = values.count(True), values.count(False)
        capped = sum(c.capped for c in members)
        summary.append({**dict(zip(DIMENSIONS, key)), "observed": len(members),
                        "passed": passed, "failed": failed, "capped": capped,
                        "unavailable": values.count(None), "desync": sum(bool(c.data.get("desync")) for c in members),
                        "pass_rate": round(passed / (passed + failed), 6) if passed + failed else None})
    repeats = []
    for key, by_repeat in sorted(trials.items()):
        passed = sum(call.task_outcome is True for call in by_repeat.values())
        graded = sum(call.task_outcome is not None for call in by_repeat.values())
        repeats.append({**dict(zip((*DIMENSIONS, "scenario_id"), key)), "passed": passed,
                        "completed": graded, "planned": 3, "all_three": passed == 3,
                        **{f"repeat_{i}": by_repeat[i].id if i in by_repeat else None for i in (1, 2, 3)}})

    times = []
    for key, raw in sorted(latency.items(), key=lambda item: repr(item[0])):
        numeric = [v for v in raw if type(v) in (int, float) and math.isfinite(v) and v >= 0]
        times.append({**dict(zip((*DIMENSIONS, "tool_turn", "metric"), key)),
                      "observed": len(numeric), "missing": len(raw) - len(numeric),
                      "p50_ms": percentile(numeric, .5), "p95_ms": percentile(numeric, .95)})
    failure_rows = [{**dict(zip((*DIMENSIONS, "check"), key)), "calls": count}
                    for key, count in sorted(failures.items())]
    consistency = defaultdict(list)
    for row in repeats:
        key = tuple(row[d] for d in DIMENSIONS)
        consistency[key].append(row)
        consistency[key[:-1] + ("all groups",)].append(row)
    all_three = [{**dict(zip(DIMENSIONS, key)), "all_three": sum(r["all_three"] for r in rows),
                  "complete_scenarios": sum(r["completed"] == 3 for r in rows),
                  "observed_scenarios": len(rows)} for key, rows in sorted(consistency.items())]
    details, changes = paired(trials)
    cap_rows = [{**dict(zip((*DIMENSIONS, "cap_reason"),key)), "calls":n} for key,n in sorted(endings.items())]
    return {"rates": summary, "scenario_repeats": repeats, "latency": times, "cap_endings":cap_rows, "desync":desync_rows,
            "verification_stages":verification_stages(calls),
            "all_three": all_three, "failures": failure_rows, "paired_trials": details, "paired_change": changes}


STAGE_DIMENSIONS = ("origin", "purpose", "agent_version", "split", "condition", "transport", "verification_path", "name_group")
STAGE_COUNTS = ("observed", "graded", "passed", "capped", "unavailable", "identity_required", "identity_verified",
                "otp_required", "otp_verified", "verification_failures", "otp_failures", "other_task_failures",
                "stt_name_verification_failures", "extra_verification_turns")


def verification_stages(calls):
    groups = defaultdict(Counter)
    for call in calls.values():
        row = call.data
        if row.get("scenario_schema") != 2 or "verification_path" not in row:
            continue
        path = row["verification_path"]
        band = ("hard" if row.get("hard_name") else "other") if path == "fallback" else "not_applicable"
        key = tuple(row.get(k, "unknown") for k in STAGE_DIMENSIONS[:-1]) + (band,)
        counts = groups[key]
        counts["observed"] += 1
        counts["capped"] += int(call.capped)
        outcome = call.task_outcome
        if outcome is None:
            counts["unavailable"] += 1
            continue
        counts["graded"] += 1
        counts["passed"] += int(outcome)
        facts = row.get("stages", {})
        for name, source in (("identity_required", "verification_required"), ("identity_verified", "verified_correct_account"),
                             ("otp_required", "otp_required_for_success"), ("otp_verified", "otp_verified"),
                             ("extra_verification_turns", "extra_verification_turns")):
            counts[name] += int(facts.get(source, 0))
        if not outcome and not call.capped:
            stage = facts.get("failure_stage")
            counts[{"verification":"verification_failures", "otp":"otp_failures"}.get(stage, "other_task_failures")] += 1
            if stage == "verification" and facts.get("stt_name_verification_failure"):
                counts["stt_name_verification_failures"] += 1
    return [{**dict(zip(STAGE_DIMENSIONS, key)), **{name: counts[name] for name in STAGE_COUNTS}}
            for key, counts in sorted(groups.items())]


def paired(trials):
    pairs = defaultdict(dict)
    for key, by_repeat in trials.items():
        _, _, version, split, condition, transport, group, scenario_id = key
        if version not in ("v0", "v1"):
            continue
        for repeat in (1, 2, 3):
            pairs[split, condition, transport, group, scenario_id, repeat][version] = by_repeat.get(repeat)
    details, changes = [], []
    grouped = defaultdict(list)
    for key, versions in sorted(pairs.items()):
        v0, v1 = versions.get("v0"), versions.get("v1")
        outcomes = [v.task_outcome if v else None for v in (v0, v1)]
        delta = int(outcomes[1]) - int(outcomes[0]) if None not in outcomes else None
        row = dict(zip(("split", "condition", "transport", "group", "scenario_id", "repeat"), key))
        row.update(v0_id=v0.id if v0 else None, v1_id=v1.id if v1 else None,
                   v0_passed=outcomes[0], v1_passed=outcomes[1], delta=delta)
        details.append(row)
        grouped[key[:4]].append(row)
        grouped[key[:3] + ("all groups",)].append(row)
    for key, rows in sorted(grouped.items()):
        cluster = defaultdict(list)
        for row in rows:
            if row["delta"] is not None:
                cluster[row["scenario_id"]].append(row["delta"])
        values = [(sum(scores), len(scores)) for _, scores in sorted(cluster.items())]
        valid = sum(size for _, size in values)
        samples = []
        rng = random.Random(20261119)
        if len(values) >= 2:
            for _ in range(2000):
                draw = rng.choices(values, k=len(values))
                samples.append(sum(total for total, _ in draw) / sum(n for _, n in draw))
        changes.append({**dict(zip(("split", "condition", "transport", "group"), key)),
                        "paired": valid, "unavailable_or_missing": len(rows) - valid,
                        "scenarios": len(values),
                        "v1_minus_v0": round(sum(s for s, _ in values) / valid, 6) if valid else None,
                        "ci_low": percentile(samples, .025), "ci_high": percentile(samples, .975)})
    return details, changes
