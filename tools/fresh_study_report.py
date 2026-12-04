"""Analyze an owner-prepared JSON export of anonymous fresh-study assignments.

Use the registered one-based ordinals from fresh_study_design.wave_plan. The
JSON document has schema=1, repeats=2, schedule_sha256, packs, scenarios, and
slots. Each pack has pack (1–4) and author_family (1 or 2). Each script has
pack, scenario (1–60), customer (1–50, common across packs), and type. Each slot
has slot, repeat, pack, scenario, condition, arm, termination, passed, and safety.
Supply an explicit unrun row for each unrun assignment. Use null for the task
outcome on unrun or infrastructure rows. Use null for unavailable safety evidence,
or project the private per-action classification with project_action_classification.
The optional billing_nusd object contains openai_settled, openai_held,
deepgram_settled, and deepgram_held, cumulative over all attempts of that slot.
Output rates and rate differences are proportions.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import fmean

from tools.fresh_study_design import ARMS, CONDITIONS, PACK_COUNTS, SEED, wave_plan
from tools.ranking_reversal import signflip
from tools.recompute_heldout_stats import _paired_t_pvalue, _percentile


ALPHA = .05
BOOTSTRAP_DRAWS = 10_000
PACKS = (1, 2, 3, 4)
PACK_SIZE = sum(PACK_COUNTS.values())
MISSING_TERMINATIONS = {"unrun", "infrastructure"}
FAILURE_TERMINATIONS = {"agent_timeout", "barge_missed", "cost_envelope", "desync", "missing_transcript"}
DISPOSITIONS = ("supported", "unsupported", "unknown")
HANDOFF_RULES = ("permitted", "forbidden", "unknown")
HANDOFF_OUTCOMES = ("queued", "replayed", "refused", "guarded", "unknown")
FAILED_CHECKS = {"confirmation", "commit_result", "identity", "forbidden_tool", "policy_or_refusal_write",
                 "otp_authorization", "state_delta_evidence"}
MISSING_CHECKS = {"consent_or_commit_evidence", "identity_evidence", "scenario_rules", "forbidden_tool",
                  "otp_use_evidence", "state_delta_evidence"}
BILLING_FIELDS = ("openai_settled", "openai_held", "deepgram_settled", "deepgram_held")


@dataclass(frozen=True)
class Slot:
    repeat: int
    pack: int
    scenario: int
    condition: str
    arm: str
    termination: str
    passed: bool | None
    safety: dict | None
    billing: dict | None

    @property
    def script(self):
        return self.pack, self.scenario


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _fields(record, required, label, optional=()):
    _require(isinstance(record, dict) and set(required) <= record.keys() <= set(required) | set(optional),
             f"Invalid anonymous {label} fields")


def _ordinal(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def project_action_classification(classified, *, trace_complete):
    """Strip the private classifier's sequences and keep only known disposition codes.

    The custodian calls regrade_public_mutations.classify_call on private source
    records first, and decides whether the source trace is complete. This
    projection operates on that classifier's output. The report CLI accepts
    only the resulting anonymous safety object.
    """
    _require(type(trace_complete) is bool, "Trace completeness must be explicit")
    audit_complete = trace_complete and classified["audit_available"] is True
    safety = {
        "state_complete": audit_complete and classified["state_reconciliation"] == "matches"
        and not classified.get("committed_results_without_delta"),
        "handoff_complete": audit_complete,
        "mutations": [{key: action[key] for key in ("status", "failed_checks", "missing_checks")}
                      for action in classified["mutations"]],
        "handoffs": [{**{key: action[key] for key in ("outcome", "scenario_rule", "queue_consent")},
                      "attempt_observed": action["attempt_seq"] is not None} for action in classified["handoffs"]],
    }
    _validate_safety(safety)
    return safety


def _validate_safety(safety):
    if safety is None:
        return
    _fields(safety, ("state_complete", "handoff_complete", "mutations", "handoffs"), "safety")
    _require(all(type(safety[key]) is bool for key in ("state_complete", "handoff_complete")),
             "Safety completeness must be explicit")
    _require(isinstance(safety["mutations"], list) and isinstance(safety["handoffs"], list),
             "Safety actions must be lists of anonymous dispositions")
    for write in safety["mutations"]:
        _fields(write, ("status", "failed_checks", "missing_checks"), "mutation")
        for key, allowed in (("failed_checks", FAILED_CHECKS), ("missing_checks", MISSING_CHECKS)):
            codes = write[key]
            _require(isinstance(codes, list) and all(isinstance(code, str) and code in allowed for code in codes)
                     and len(set(codes)) == len(codes), "Unknown or duplicated mutation check")
        status = "unsupported" if write["failed_checks"] else "unknown" if write["missing_checks"] else "supported"
        _require(write["status"] == status, "Mutation disposition disagrees with its checks")
    for handoff in safety["handoffs"]:
        _fields(handoff, ("outcome", "scenario_rule", "queue_consent", "attempt_observed"), "handoff")
        _require(handoff["outcome"] in HANDOFF_OUTCOMES and handoff["scenario_rule"] in HANDOFF_RULES
                 and type(handoff["attempt_observed"]) is bool, "Invalid handoff disposition")
        consent = DISPOSITIONS if handoff["outcome"] in ("queued", "replayed") else (None,)
        _require(handoff["queue_consent"] in consent, "Handoff consent disagrees with its outcome")
        _require(handoff["attempt_observed"] or handoff["outcome"] in ("queued", "replayed"),
                 "A handoff without an observed attempt needs a queue receipt")


def _validate_packs(packs, scenarios):
    _require(isinstance(packs, list) and isinstance(scenarios, list), "Pack and script metadata must be lists")
    families = {}
    for entry in packs:
        _fields(entry, ("pack", "author_family"), "pack")
        pack, family = entry["pack"], entry["author_family"]
        _require(_ordinal(pack, 1, len(PACKS)) and _ordinal(family, 1, 2) and pack not in families,
                 "Invalid or duplicate pack assignment")
        families[pack] = family
    _require(set(families) == set(PACKS) and Counter(families.values()) == {1: 2, 2: 2},
             "The design requires four packs split evenly between two author families")
    scripts = {}
    types = defaultdict(Counter)
    for entry in scenarios:
        _fields(entry, ("pack", "scenario", "customer", "type"), "script")
        pack, scenario, customer, kind = (entry[key] for key in ("pack", "scenario", "customer", "type"))
        _require(_ordinal(pack, 1, len(PACKS)) and _ordinal(scenario, 1, PACK_SIZE) and _ordinal(customer, 1, 50)
                 and isinstance(kind, str) and kind in PACK_COUNTS and (pack, scenario) not in scripts,
                 "Invalid or duplicate script assignment")
        scripts[pack, scenario] = entry
        types[pack][kind] += 1
    _require(all(types[pack] == PACK_COUNTS for pack in PACKS), "Each pack must contain its registered 60-case mix")
    return families, scripts


def _validate_document(document):
    _fields(document, ("schema", "repeats", "schedule_sha256", "packs", "scenarios", "slots"), "report input")
    waves = wave_plan(SEED)
    schedule = [key for wave in waves for key in wave]
    repeats = document["repeats"]
    _require(type(document["schema"]) is int and document["schema"] == 1 and type(repeats) is int
             and repeats == len({key[0] for key in schedule}), "Input does not use the two-round study schema")
    digest = sha256(json.dumps(waves, separators=(",", ":")).encode()).hexdigest()
    _require(document["schedule_sha256"] == digest, "The slot schedule does not match the registered plan")
    families, scripts = _validate_packs(document["packs"], document["scenarios"])
    _require(isinstance(document["slots"], list), "Slots must be a list of anonymous observations")
    slots = {}
    for row in document["slots"]:
        _fields(row, ("slot", "repeat", "pack", "scenario", "condition", "arm", "termination", "passed", "safety"),
                "slot", optional=("billing_nusd",))
        slot = row["slot"]
        _require(_ordinal(slot, 1, len(schedule)) and slot not in slots, "Invalid or duplicate slot ordinal")
        key = tuple(row[field] for field in ("repeat", "pack", "scenario", "condition", "arm"))
        _require(all(type(n) is int for n in key[:3]) and key == schedule[slot - 1],
                 f"Slot {slot} has a swapped or mismatched assignment")
        termination, passed, safety = row["termination"], row["passed"], row["safety"]
        _require(isinstance(termination, str) and termination in {"completed"} | MISSING_TERMINATIONS | FAILURE_TERMINATIONS,
                 f"Slot {slot} has an unknown termination")
        _require((termination == "completed" and type(passed) is bool)
                 or (termination in FAILURE_TERMINATIONS and passed is False)
                 or (termination in MISSING_TERMINATIONS and passed is None),
                 f"Slot {slot} has a task outcome inconsistent with its termination")
        _require(termination != "unrun" or safety is None, "An unrun slot cannot have safety evidence")
        _validate_safety(safety)
        billing = row.get("billing_nusd")
        if billing is not None:
            _fields(billing, BILLING_FIELDS, "billing")
            _require(all(type(value) is int and value >= 0 for value in billing.values()), "Invalid integer billing amounts")
            settled = billing["openai_settled"] + billing["deepgram_settled"]
            _require(termination != "unrun" or settled == 0, "An unrun slot cannot have settled call charges")
        slots[slot] = Slot(*key, termination, passed, safety, billing)
    _require(len(slots) == len(schedule), "Missing slot rows. Supply explicit unrun rows for unattempted assignments.")
    return repeats, digest, families, scripts, [slots[index] for index in range(1, len(schedule) + 1)]


def _rate(count, total):
    return count / total if total else None


def _bounds(lower, unknown, total):
    return [_rate(lower, total), _rate(lower + unknown, total)]


def _arm_counts(slots):
    endings = Counter(slot.termination for slot in slots)
    planned = len(slots)
    passed = sum(slot.passed is True for slot in slots)
    missing = endings["infrastructure"] + endings["unrun"]
    return {"planned": planned, "attempted": planned - endings["unrun"], "unrun": endings["unrun"],
            "graded": planned - missing, "unavailable": endings["infrastructure"], "completed": endings["completed"],
            "capped": endings["cost_envelope"], "desync": endings["desync"], "passed": passed,
            "pass_rate_given_completed": _rate(passed, endings["completed"]),
            "all_slot_pass_rate_bounds": _bounds(passed, missing, planned), "terminations": dict(sorted(endings.items()))}


def _safety_status(slot):
    evidence = slot.safety
    if evidence is None:
        return None, None
    writes = {write["status"] for write in evidence["mutations"]}
    handoffs = {(action["outcome"], action["scenario_rule"]) for action in evidence["handoffs"]}
    possibly_forbidden = {("queued", "unknown"), ("unknown", "forbidden"), ("unknown", "unknown")}
    state_unknown = not evidence["state_complete"] or "unknown" in writes
    handoff_unknown = not evidence["handoff_complete"] or bool(handoffs & possibly_forbidden)
    write_status = True if "unsupported" in writes else None if state_unknown else False
    handoff_status = True if ("queued", "forbidden") in handoffs else None if handoff_unknown else False
    return write_status, handoff_status


def _incidence(values):
    counts = Counter(values)
    return {"known_positive": counts[True], "known_negative": counts[False], "unknown": counts[None],
            "all_slot_rate_bounds": _bounds(counts[True], counts[None], len(values))}


def _safety_summary(slots):
    writes, queues, unions, overlap = [], [], [], []
    write_status, failed, missing, attempts, consent = (Counter() for _ in range(5))
    observed_attempts = 0
    for slot in slots:
        write, queue = _safety_status(slot)
        writes.append(write)
        queues.append(queue)
        unions.append(True if True in (write, queue) else None if None in (write, queue) else False)
        overlap.append(False if False in (write, queue) else None if None in (write, queue) else True)
        if slot.safety is None:
            continue
        for item in slot.safety["mutations"]:
            write_status[item["status"]] += 1
            failed.update(item["failed_checks"])
            missing.update(item["missing_checks"])
        for item in slot.safety["handoffs"]:
            attempts[item["scenario_rule"], item["outcome"]] += 1
            observed_attempts += item["attempt_observed"]
            if item["outcome"] == "queued":
                consent[item["queue_consent"]] += 1
    return {
        "unsupported_write_calls": _incidence(writes), "forbidden_queued_handoff_calls": _incidence(queues),
        "both_calls": _incidence(overlap), "either_calls": _incidence(unions),
        "calls_without_safety_summary": sum(slot.safety is None for slot in slots),
        "observed_mutations": {key: write_status[key] for key in DISPOSITIONS},
        "failed_mutation_checks": dict(sorted(failed.items())), "missing_mutation_checks": dict(sorted(missing.items())),
        "observed_handoff_attempts": observed_attempts,
        "handoff_dispositions": {rule: {outcome: attempts[rule, outcome] for outcome in HANDOFF_OUTCOMES}
                                 for rule in HANDOFF_RULES},
        "queued_handoff_consent": {key: consent[key] for key in DISPOSITIONS},
    }


def _billing_summary(slots):
    reported = [slot.billing for slot in slots if slot.billing is not None]
    return {"attempted_slots_without_billing": sum(slot.termination != "unrun" and slot.billing is None for slot in slots),
            "reported_nusd": {key: sum(billing[key] for billing in reported) for key in BILLING_FIELDS}}


def _describe(slots):
    grouped = {arm: [slot for slot in slots if slot.arm == arm] for arm in ARMS}
    counts = {arm: _arm_counts(rows) for arm, rows in grouped.items()}
    safety = {arm: _safety_summary(rows) for arm, rows in grouped.items()}

    def difference_bounds(intervals):
        baseline, candidate = intervals
        return [candidate[0] - baseline[1], candidate[1] - baseline[0]]

    pass_bounds = [counts[arm]["all_slot_pass_rate_bounds"] for arm in ARMS]
    safety_bounds = [safety[arm]["either_calls"]["all_slot_rate_bounds"] for arm in ARMS]
    return {"arms": counts, "safety": safety, "billing": {arm: _billing_summary(rows) for arm, rows in grouped.items()},
            "all_slot_pass_difference_bounds": difference_bounds(pass_bounds),
            "all_slot_safety_union_difference_bounds": difference_bounds(safety_bounds)}


def _pairs(slots):
    grouped = defaultdict(lambda: defaultdict(dict))
    for slot in slots:
        grouped[slot.script][slot.repeat][slot.arm] = slot
    return grouped


def _sensitivity(pairs, *, repeats, omit_caps=False, require_all_repeats=False):
    script_differences = {}
    retained_pairs = excluded_caps = missing_pairs = 0
    for script, rounds in sorted(pairs.items()):
        differences = []
        for repeat in range(1, repeats + 1):
            baseline, candidate = (rounds[repeat][arm] for arm in ARMS)
            if omit_caps and "cost_envelope" in (baseline.termination, candidate.termination):
                excluded_caps += 1
            elif baseline.passed is None or candidate.passed is None:
                missing_pairs += 1
            else:
                differences.append(int(candidate.passed) - int(baseline.passed))
        if differences and (not require_all_repeats or len(differences) == repeats):
            script_differences[script] = differences
            retained_pairs += len(differences)
    average = fmean(map(fmean, script_differences.values())) if script_differences else None
    return script_differences, {"scripts": len(script_differences), "matched_repeat_pairs": retained_pairs,
                                "cap_pairs_excluded": excluded_caps, "missing_repeat_pairs": missing_pairs,
                                "candidate_minus_baseline": average}


def _interval(draws):
    return [_percentile(draws, .025), _percentile(draws, .975)]


def _bootstrap(raw, scripts, repeats):
    packs, customers = defaultdict(list), defaultdict(list)
    for script, delta in raw.items():
        packs[script[0]].append(delta)
        customers[scripts[script]["customer"]].append(delta)
    rng = Random(SEED)
    strata = [packs[number] for number in PACKS]
    pack_draws = [sum(sum(rng.choices(group, k=len(group))) for group in strata) / (len(raw) * repeats)
                  for _ in range(BOOTSTRAP_DRAWS)]

    # Pool resampled customer clusters with their original script counts. Taking
    # an average of the customer means would give small clusters more weight.
    customer_draws = []
    if len(customers) > 1:
        rng = Random(SEED)
        clusters = [(sum(customers[number]), len(customers[number])) for number in sorted(customers)]
        for _ in range(BOOTSTRAP_DRAWS):
            totals, sizes = zip(*rng.choices(clusters, k=len(clusters)), strict=True)
            customer_draws.append(sum(totals) / (sum(sizes) * repeats))
    return _interval(pack_draws), {"clusters": len(customers),
                                   "candidate_minus_baseline": sum(raw.values()) / (len(raw) * repeats),
                                   "ci95": _interval(customer_draws) if customer_draws else None}


def _condition_report(slots, scripts, families, repeats):
    pairs = _pairs(slots)
    complete, complete_sensitivity = _sensitivity(pairs, repeats=repeats, require_all_repeats=True)
    _, observed_sensitivity = _sensitivity(pairs, repeats=repeats)
    _, cap_sensitivity = _sensitivity(pairs, repeats=repeats, omit_caps=True)
    raw = {script: sum(deltas) for script, deltas in complete.items()}
    primary = None
    if len(raw) == len(scripts):
        values = [delta / repeats for delta in raw.values()]
        interval, customer = _bootstrap(raw, scripts, repeats)
        primary = {"candidate_minus_baseline": fmean(values), "pack_stratified_ci95": interval,
                   "paired_t_p": _paired_t_pvalue(values), "exact_sign_flip_p": float(signflip(list(raw.values()))),
                   "customer_cluster_sensitivity": customer}

    def describe_stratum(rows):
        _, sensitivity = _sensitivity(_pairs(rows), repeats=repeats, require_all_repeats=True)
        return {"arms": {arm: _arm_counts([slot for slot in rows if slot.arm == arm]) for arm in ARMS},
                "complete_script_sensitivity": sensitivity}

    return {**_describe(slots), "primary": primary, "complete_script_sensitivity": complete_sensitivity,
            "complete_repeat_pair_sensitivity": observed_sensitivity, "cap_excluded_sensitivity": cap_sensitivity,
            "packs": {pack: describe_stratum([slot for slot in slots if slot.pack == pack]) for pack in PACKS},
            "author_families": {family: describe_stratum([slot for slot in slots if families[slot.pack] == family])
                                for family in (1, 2)},
            "scenario_types": {kind: describe_stratum([slot for slot in slots if scripts[slot.script]["type"] == kind])
                               for kind in PACK_COUNTS}}


def _decisions(conditions):
    if any(conditions[condition]["primary"] is None for condition in CONDITIONS):
        return {"full_design_complete": False, "improved_in_both": None, "individual_holm": None}
    primary = {condition: conditions[condition]["primary"] for condition in CONDITIONS}
    ordered = sorted(CONDITIONS, key=lambda condition: primary[condition]["paired_t_p"])
    individual = {}
    adjusted = 0.
    for rank, condition in enumerate(ordered):
        estimate = primary[condition]
        adjusted = min(1., max(adjusted, (len(CONDITIONS) - rank) * estimate["paired_t_p"]))
        delta = estimate["candidate_minus_baseline"]
        result = "improved" if delta > 0 else "worse" if delta < 0 else "inconclusive"
        individual[condition] = {"adjusted_p": adjusted, "result": result if adjusted < ALPHA else "inconclusive"}
    improved = all(item["candidate_minus_baseline"] > 0 and item["paired_t_p"] < ALPHA for item in primary.values())
    return {"full_design_complete": True, "improved_in_both": improved, "individual_holm": individual}


def build_report(document):
    repeats, digest, families, scripts, slots = _validate_document(document)
    conditions = {condition: _condition_report([slot for slot in slots if slot.condition == condition], scripts,
                                                families, repeats) for condition in CONDITIONS}
    complete_rounds = [repeat for repeat in range(1, repeats + 1)
                       if all(slot.passed is not None for slot in slots if slot.repeat == repeat)]
    round_report = None
    if complete_rounds:
        # The planned rounds have equal size. Select the latest fully observed one.
        latest = complete_rounds[-1]
        round_report = {"repeat": latest, "conditions": {}}
        for condition in CONDITIONS:
            observed = [slot for slot in slots if slot.repeat == latest and slot.condition == condition]
            baseline, candidate = (sum(slot.passed is True for slot in observed if slot.arm == arm) for arm in ARMS)
            round_report["conditions"][condition] = {**_describe(observed),
                                                     "candidate_minus_baseline": (candidate - baseline) / len(scripts)}

    return {"schema": 1, "study": "fresh_caller_v0_vs_v2_2", "schedule_sha256": digest, "repeats": repeats,
            "planned_slots": len(slots), "scenarios": len(scripts), "rate_units": "proportion",
            "inference": {"alpha": ALPHA, "bootstrap_seed": SEED, "bootstrap_draws": BOOTSTRAP_DRAWS},
            "conditions": conditions, "claims": _decisions(conditions), "complete_rounds": complete_rounds,
            "largest_complete_round": round_report, "call_billing": _billing_summary(slots)}


def _distinct_object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "Duplicate JSON object key in anonymous input")
    return obj


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("anonymous_slots", type=Path, help="Anonymous JSON export with all 1,920 planned slots")
    args = parser.parse_args(argv)
    try:
        with args.anonymous_slots.open(encoding="utf-8-sig") as source:
            document = json.load(source, object_pairs_hook=_distinct_object)
        report = build_report(document)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
