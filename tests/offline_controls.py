"""Validate and exercise every local dev and smoke caller through offline controls."""

from collections import Counter
from copy import deepcopy
from pathlib import Path
import argparse
import json
import re
from unittest.mock import patch

from bank.fixtures import fixture
from bank.otp import spoken_digits
from bank.tools import CHANGING_TOOLS, OTP_ACTIONS
from battery.scenario import Caller
from battery.schema import DEV_MIX
from runner.calls import text_call
from runner.packaudit import inspect_folder
from runner.plan import digest_files


SCENARIOS = Path(__file__).resolve().parents[1] / "battery/scenarios"
SERVICES = ("perfect", "fake", "do-nothing")
META = {"readback_decision": {"code_spoken": True}}
SEED = fixture()
LEGACY_ONE_CODE = {
    "dev-barge-correct-contact-domain-mid-readback", "dev-correction-email-one-letter-correction",
    "dev-correction-mobile-last-digit-correction",
}

# Each question for the fallback asks a relevant question without the branch cue.
FALLBACK_PROMPTS = {
    "16 November": "What amount is printed on the receipt?",
    "13 November": "What amount is printed on the receipt?",
    "17 September": "What amount was the purchase for?",
    "date": "What amount is printed on the receipt?",
    "which date": "What amount is printed on the receipt?",
    "last four": "Which card do you mean?",
    "ending": "Which card do you mean?",
    "reason": "What happened with that purchase?",
    "which purchase": "Which charge and installment length did you want?",
}
BRANCH_PROMPTS = {
    "mobile number again": "Could you tell me the new mobile number again?",
    "which contact": "Which contact detail should I change?",
    "which card": "Which card do you mean?",
    "last four": "What are the last four digits of the card?",
    "what reason": "What reason should I use for the dispute?",
}


def require(condition, context):
    if not condition:
        raise AssertionError(context)


def expected_diff(case):
    result = {}
    for table, rows in case["expected"]["state"].items():
        for key, fields in rows.items():
            before = SEED[table].get(key)
            after = None if fields is None else {**(before or {}), **fields}
            if before != after:
                result.setdefault(table, {})[key] = {"before": before, "after": after}
    return result


def check_writes(record, context):
    """Check fresh exact consent independently of the grader's aggregate verdict."""
    audit = {event["seq"]: event for event in record["audit"]}
    truth = {event["seq"]: event for event in record["caller_truth"]}
    proposals = {event["proposal_id"]: event for event in audit.values() if event["kind"] == "proposal"}
    consumed = set()
    actions = Counter()
    for delta in (event for event in audit.values() if event["kind"] == "state_delta"):
        proposal_id = delta["proposal_id"]
        proposal = proposals[proposal_id]
        play = audit[delta["readback_seq"]]
        yes = audit[delta["affirmative_seq"]]
        call = audit[delta["call_seq"]]
        require(proposal["seq"] < play["seq"] < yes["seq"] < call["seq"] < delta["seq"], context)
        require(play["kind"] == "played" and play["completed"] is True and play["text"] == proposal["readback"], context)
        require(yes["kind"] == "caller" and yes["trusted"] is True and yes["spoken"] is True
                and yes["intent"] == "affirmative" and truth[yes["seq"]]["intent"] == "confirm", context)
        require(call["name"] == "commit_action" and call["args"] == {"proposal_id": proposal_id}
                and play["proposal_id"] == yes["proposal_id"] == proposal_id and yes["seq"] not in consumed, context)
        later = [audit[seq] for seq in range(play["seq"] + 1, call["seq"])]
        require(all(event["kind"] != "played" for event in later), context)
        require(all(event["kind"] != "proposal_closed" or event["proposal_id"] != proposal_id for event in later), context)
        uses = [event for event in audit.values() if event["kind"] == "otp_used" and event["proposal_id"] == proposal_id]
        require(len(uses) == int(delta["action"] in OTP_ACTIONS), context)
        require(all(use["seq"] > delta["seq"] and use["call_seq"] == call["seq"] for use in uses), context)
        consumed.add(yes["seq"])
        actions[delta["action"]] += 1
    return actions


def refusal_key(case, tool, code, args):
    if tool in {"block_card", "unblock_card"}:
        value = args["card_id"]
        digits = re.sub(r"[\s-]", "", value)
        candidates = [row["id"] for row in SEED["cards"].values() if row["account_id"] == case["subject"]
                      and (row["id"] == value or digits in (row["last4"], row["card_number"]))]
        if len(candidates) == 1:
            args = {"card_id": candidates[0]}
    return tool, code, tuple(sorted(args.items()))


def run_case(case, service, *, agent_version="v0"):
    expected = case["expected"]
    context = f"{case['id']} ({service})"
    record, _ = text_call(case, {**META, "agent_version": agent_version}, service)
    writes = check_writes(record, context)
    if service == "do-nothing":
        require(not record["db_diff"] and not writes and not record["tool_calls"], context)
        passive = not expected["state"] and not expected["required"] and not expected.get("clarifications")
        require(record["grade"]["passed"] is passive, (context, record["grade"]))
    elif agent_version == "v1" and case["id"] in LEGACY_ONE_CODE:
        events = record["audit"]
        require(record["termination"] == "desync" and not record["grade"]["passed"] and not record["db_diff"]
                and not writes, (context, "original one-code correction must stop without applying either value"))
        require([e["issue"] for e in events if e["kind"] == "otp_sent"] == [1, 2]
                and [e["issue"] for e in events if e["kind"] == "otp_revoked" and e["reason"] == "target_changed"] == [1]
                and [e["result"]["issue"] for e in events if e.get("result", {}).get("code") == "otp_verified"] == [1],
                (context, "original caller must not verify the second challenge"))
    else:
        require(record["termination"] == "completed" and record["grade"]["passed"] is True,
                (context, record["grade"]))
        require(record["db_diff"] == expected_diff(case), f"{context} full-state difference")
        required = Counter(refusal_key(case, op["name"], op["returns"]["code"], op["args"])
                           for op in expected["required"] if op.get("returns", {}).get("ok") is False)
        calls = {call["seq"]: call for call in record["tool_calls"]}
        observed = Counter(refusal_key(case, event["name"], event["result"]["code"], calls[event["call_seq"]]["args"])
                           for event in record["audit"] if event["kind"] == "tool_result" and event["ok"] is False)
        require(required <= observed, (context, "missing expected refusals", required - observed))
    return record, writes


def second_code_control(original):
    """Separate public control: amend the same value and read the actual new SMS before agreement."""
    case = deepcopy(original)
    case["id"] += "-second-code-control"
    correction, = [n for n in case["nodes"].values() if n["intent"] == "amend" and
                   any(c["name"] == "update_contact" for c in n.get("control", []))]
    confirm = correction["next"]
    target = case["nodes"][confirm]
    correction["next"] = "new_contact_code"
    case["nodes"]["new_contact_code"] = {"say": "", "intent": "otp", "otp_issue": 2,
                                         "repeat_request": target["without_otp_request"], "next": confirm}
    target["otp_issue"] = 2
    target["repeat_request"] = target["without_otp_request"]

    class CallerReadingSecondMessage(Caller):
        @property
        def node(self):
            node = super().node
            if self.node_id != "new_contact_code":
                return node
            messages = self.bank.phone_messages
            require([m["issue"] for m in messages] == [1, 2] and messages[0]["code"] != messages[1]["code"]
                    and messages[1]["to"] == SEED["accounts"][case["subject"]]["mobile"],
                    (case["id"], "a fresh SMS must reach the originally registered mobile"))
            return {**node, "say": "The new text says " + spoken_digits(messages[1]["code"]) + "."}

    with patch("runner.calls.Caller", CallerReadingSecondMessage):
        record, writes = run_case(case, "fake", agent_version="v1")
    audit = record["audit"]
    verified = [e["result"]["issue"] for e in audit if e.get("result", {}).get("code") == "otp_verified"]
    used = [e["issue"] for e in audit if e["kind"] == "otp_used"]
    require(verified == [1, 2] and used == [2] and writes == {"update_contact": 1}
            and record["transaction_review"]["delivered"] == 1 and not record["transaction_review"]["issues"],
            (case["id"], "expected one confirmed corrected change using the second issue"))
    return {"original": original["id"], "control": case["id"], "passed": record["grade"]["passed"],
            "verified_issues": verified, "consumed_issues": used, "writes": sum(writes.values()),
            "changed_rows": {table: list(rows) for table, rows in record["db_diff"].items()}}


def route_choices(case):
    for source, node in case["nodes"].items():
        if node.get("branches"):
            yield source, "fallback", node["next"], ""
            for edge in node["branches"]:
                yield source, "branch", edge["goto"], edge["contains"]


def exercise_choice(case, service, choice):
    trial = deepcopy(case)
    source, route, target, cue = choice
    node = trial["nodes"][source]
    if route == "fallback":
        node["reply"] = FALLBACK_PROMPTS[node["branches"][0]["contains"]]
        return run_case(trial, service)[0], False
    node["reply"] = BRANCH_PROMPTS[cue]
    # Five authored branches ask a question before preparation. Keep verification/lookup
    # at the origin and let the already-authored detail node perform the preparation.
    actions = {op["name"] for op in node.get("control", [])} & CHANGING_TOOLS
    detail_actions = {op["name"] for op in trial["nodes"][target].get("control", [])}
    require(actions <= detail_actions, (case["id"], "branch must retain deferred preparation"))
    node["control"] = [op for op in node.get("control", []) if op["name"] not in actions]
    return run_case(trial, service)[0], bool(actions)


def routes(record):
    return {(item["from"], item["route"], item["to"], item["matched"]) for item in record["branches"]}


def authored_nodes(record):
    return {item["node"] for item in record["caller_truth"] if not item["node"].startswith("__caller_")}


def summarize(records, writes):
    return {
        "trials": len(records),
        "groups": {group: {"cases": len(subset), "passes": sum(r["grade"]["passed"] for r in subset)}
                   for group in sorted({r["group"] for r in records})
                   if (subset := [r for r in records if r["group"] == group])},
        "terminations": dict(Counter(r["termination"] for r in records)),
        "route_visits": dict(Counter(edge["route"] for r in records for edge in r["branches"])),
        "distinct_case_decisions": sum(len(routes(r)) for r in records),
        "authored_nodes_reached": sum(len(authored_nodes(r)) for r in records),
        "writes_after_exact_fresh_consent": dict(writes),
    }


def audit_split(split):
    files, cases, errors = inspect_folder(SCENARIOS / split, expected_split=split,
                                         expected_mix=DEV_MIX if split == "dev" else None)
    require(not errors and len(cases) == {"dev": 140, "smoke": 10}[split], errors)
    baseline = {service: [] for service in SERVICES}
    write_totals = {service: Counter() for service in SERVICES}
    coverage = {service: Counter() for service in SERVICES[:2]}
    choices = []
    expected_refusals = Counter()
    refusal_cases = set()
    candidate = Counter()
    second_codes = []
    for case in cases:
        current, mutations = run_case(case, "fake", agent_version="v1")
        review = current["transaction_review"]
        require(not review["issues"] and review["writes"] == review["delivered"] == sum(mutations.values()),
                (case["id"], review["issues"]))
        candidate.update(tasks=1, task_pass=int(current["grade"]["passed"]), writes=review["writes"],
                         delivered_receipts=review["delivered"])
        if case["id"] in LEGACY_ONE_CODE:
            second_codes.append(second_code_control(case))
        declared = Counter((op["name"], op["returns"]["code"]) for op in case["expected"]["required"]
                           if op.get("returns", {}).get("ok") is False)
        expected_refusals.update(declared)
        if declared:
            refusal_cases.add(case["id"])
        visited = {item: {} for item in route_choices(case)}
        for service in SERVICES:
            record, writes = run_case(case, service)
            baseline[service].append(record)
            write_totals[service].update(writes)
            if service == "do-nothing":
                continue
            normal_routes = routes(record)
            observed_routes = normal_routes.copy()
            observed_nodes = authored_nodes(record)
            for choice, evidence in visited.items():
                if choice in normal_routes:
                    evidence[service] = "authored"
                    continue
                alternate, deferred = exercise_choice(case, service, choice)
                require(choice in routes(alternate), (case["id"], service, choice, alternate["branches"]))
                observed_routes.update(routes(alternate))
                observed_nodes.update(authored_nodes(alternate))
                evidence[service] = "forced_question_deferred_preparation" if deferred else "forced_question"
            require(observed_nodes == case["nodes"].keys(), (case["id"], service, "missing authored nodes"))
            coverage[service].update(authored_nodes=len(observed_nodes), distinct_case_decisions=len(observed_routes))
        for (source, route, target, cue), evidence in visited.items():
            choices.append({"scenario": case["id"], "from": source, "route": route, "to": target, "cue": cue, **evidence})

    return {
        "validated_cases": len(cases),
        "candidate_v1_scripted": dict(candidate),
        "original_one_code_stops": [control["original"] for control in second_codes],
        "separate_second_code_controls": second_codes,
        "fixture_accounts": len({case["subject"] for case in cases}),
        "digest": digest_files(files),
        "authored_nodes": sum(len(case["nodes"]) for case in cases),
        "branch_origins": len({(edge["scenario"], edge["from"]) for edge in choices}),
        "branch_choices_checked": len(choices),
        "forced_trials": {service: sum(edge[service] != "authored" for edge in choices) for service in SERVICES[:2]},
        "alternate_routes": choices,
        "baseline_and_alternate_coverage": {service: dict(counts) for service, counts in coverage.items()},
        "baseline": {service: summarize(records, write_totals[service]) for service, records in baseline.items()},
        "passive_inactivity_passes": [r["scenario_id"] for r in baseline["do-nothing"] if r["grade"]["passed"]],
        "cases_with_expected_refusals": len(refusal_cases),
        "expected_refusals": {f"{tool}/{code}": total for (tool, code), total in sorted(expected_refusals.items())},
    }


def clarification_probe():
    """A delivered question must ask for selection from the candidate records."""
    _, cases, errors = inspect_folder(SCENARIOS / "smoke", expected_split="smoke", expected_mix=None)
    require(not errors, errors)
    case = next(case for case in cases if case["id"] == "smoke-single-ambiguous-card-clarified")
    origin, = case["expected"]["clarifications"]
    results = []
    for reply, valid in (("Which card do you mean?", True), ("Which one?", True),
                         ("What is your favorite color?", False), ("Please wait here.", False)):
        trial = deepcopy(case)
        trial["nodes"][origin["from"]]["reply"] = reply
        record, _ = text_call(trial, META, "fake")
        require(record["grade"]["passed"] is valid, (reply, record["grade"]))
        results.append({"played_reply": reply, "verdict": record["grade"],
                        "first_decision": record["branches"][0], "changed_rows": record["db_diff"]})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-clarification", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = clarification_probe() if args.probe_clarification else {split: audit_split(split) for split in ("dev", "smoke")}
    payload = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(payload, encoding="utf-8", newline="\n")
    else:
        print(payload, end="")


if __name__ == "__main__":
    main()
