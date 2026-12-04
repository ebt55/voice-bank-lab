"""Fixed public text diagnostics for the historical v0 policy and repaired v1 on Luna."""

import argparse
from collections import Counter
import json
from pathlib import Path
import random

from battery.scenario import load_pack
from runner.budget import Bound, USD, atomic_lines, prepaid_ticket
from runner.calls import outcome_group, regrade, text_call
from runner.journal import run_lock
from runner.paired_profile import ROOT, model_contract, source_hashes
from runner.paired_selection import SEED, enrollment
from runner.plan import corpus_digest
from tools.live_receipt_funding import check, checked_admission, plan_sha256, read, save
from tools.voice_profile_smokes import (SMOKE_DIGEST, failed_record, ledger_rows, observations, paid_receipt)


COHORT = {"dev": "public-dev-paired-luna-text-v1", "smoke": "public-smoke-paired-luna-text-v1"}


def plan(root, suite):
    if suite == "dev":
        cases, selection = enrollment(root)
        repeats = 3
    elif suite == "smoke":
        folder = root / "battery/scenarios/smoke"
        check(corpus_digest(folder) == SMOKE_DIGEST, "Original ten public smokes required")
        cases = load_pack(folder, "smoke")
        check(len(cases) == 10, "Original smoke denominator required")
        selection = {"pack_sha256": SMOKE_DIGEST}
        repeats = 1
    else:
        raise ValueError("Unknown public paired suite")
    for case in cases:
        control, _ = text_call(case, {}, "perfect")
        check(control["grade"]["passed"] and regrade(control) == control["grade"], "Public achievability failed")
        if outcome_group(case) == "change":
            check(not text_call(case, {}, "do-nothing")[0]["grade"]["passed"], "Public inactivity control passed")
    assignments = [(case, repeat) for repeat in range(1, repeats + 1) for case in cases]
    random.Random(SEED + "/" + suite + "/order").shuffle(assignments)
    jobs = [(case, version, repeat) for i, (case, repeat) in enumerate(assignments)
            for version in (("v1", "v0") if i % 2 else ("v0", "v1"))]
    profile = model_contract(root)
    config = {"batch": COHORT[suite], "purpose": "public_paired_text_diagnostic",
              "suite": suite, "profile": profile, "selection": selection,
              "slots": [[s["id"], v, r] for s, v, r in jobs], "max_attempts": len(jobs),
              "max_openai_nusd": profile["max_openai_nusd"] * len(jobs), "max_deepgram_nusd": 0,
              "max_caller_tts_nusd": 0, "repeats_per_arm": repeats}
    return jobs, {**config, "plan_sha256": plan_sha256(config)}


def assignment(i, job, config):
    case, version, repeat = job
    profile = config["profile"]
    fields = ("model_id", "provider_api", "reasoning_effort", "store", "prompt_cache_options",
              "nUSD_per_token", "model_nusd_per_token", "paired_model_profile", "caps",
              "profile_sha256", "readback_decision", "grader_sha256", "max_openai_nusd")
    return {**{k: profile[k] for k in fields}, "plan_sha256": config["plan_sha256"], "purpose": config["purpose"],
            "agent_version": version, "origin": "synthetic", "condition": "text", "repeat": repeat,
            "scenario_id": case["id"], "split": case["split"], "subject": case["subject"], "attempt": 1,
            "call_id": f"{config['batch']}-{i + 1}"}


def validate_amount(row, case, meta, seen):
    if row["termination"] != "infrastructure":
        receipts = row.get("provider_receipts")
        check(isinstance(receipts, list) and len(receipts) == len(row["model_events"]),
              "Missing common provider receipts")
        observed = {r["request_id"]: r for r in receipts}
        check(len(observed) == len(receipts) and all(e.get("request_id") in observed and
              all(e.get(k) == v for k, v in observed[e["request_id"]].items()) for e in row["model_events"]),
              "Paired provider and agent receipts disagree")
    return paid_receipt(row, case, meta, seen)


def summary(rows, costs, config):
    arms = {}
    for version in ("v0", "v1"):
        arm = [(r, c) for r, c in zip(rows, costs, strict=True) if r["agent_version"] == version]
        arms[version] = {"assigned": config["max_attempts"] // 2, "observed": len(arm),
                         "passed": sum(r["grade"]["passed"] is True for r, _ in arm),
                         "infrastructure": sum(r["termination"] == "infrastructure" for r, _ in arm),
                         "terminations": dict(Counter(r["termination"] for r, _ in arm)),
                         "provider_requests": sum(len(r.get("model_events", ())) +
                                                  bool(r.get("provider_request_id")) for r, _ in arm),
                         "settled_openai_nusd": sum(c for _, c in arm if c is not None),
                         "held_openai_nusd": sum(r["max_openai_nusd"] for r, c in arm if c is None)}
    return {"batch": config["batch"], "plan_sha256": config["plan_sha256"], "suite": config["suite"],
            "assigned": config["max_attempts"], "observed": len(rows), "complete": len(rows) == config["max_attempts"],
            "arms": arms, "deepgram_nusd": 0, "caller_tts_nusd": 0}


def run(directory, jobs, config, ledger, key, *, limit=None, call=text_call, root=ROOT):
    check(ledger.calibration and 0 < ledger.caps[2] <= 72 * USD, "Existing canonical credit-only calibration ledger required")
    check(limit is None or type(limit) is int and limit > 0, "Call limit must be positive")
    with run_lock(directory):
        batch = config["batch"]
        observed = observations(directory / "calls.jsonl")
        prior = ledger_rows(ledger, batch)
        metadata = [assignment(i, job, config) for i, job in enumerate(jobs)]
        tickets = [prepaid_ticket(meta) for meta in metadata]
        check(len(observed) <= len(jobs) and set(prior) <= set(tickets[:len(observed) + 1]),
              "Unattributed public paired ticket or row")
        if (directory / "admission.json").is_file():
            check(checked_admission(directory, batch) == config, "Resume only the sealed public plan")
        else:
            check(not prior and not observed, "The original public admission is missing")
            save(directory / "admission.json", config)
        first = len(observed)
        final = len(jobs) if limit is None else min(len(jobs), first + limit)
        window = sum(m["max_openai_nusd"] for m, t in zip(metadata[:final], tickets[:final], strict=True) if t not in prior)
        balances = ledger.balances()
        check(window <= min(balances["calibration"], balances["openai"]), "Requested public tranche exceeds remaining credit")
        costs, seen, resulting = [], set(), {}
        for i, ((case, _, _), meta, ticket) in enumerate(zip(jobs[:final], metadata[:final], tickets[:final], strict=True)):
            bound = meta["max_openai_nusd"]
            held = ("reserved", bound, bound, 0, 0, 0, 0)
            previous = prior.get(ticket)
            if i < first:
                row = observed[i]
            else:
                if previous is not None:
                    check(previous == held, "A posted ticket has no observation")
                    row = failed_record(meta, "interrupted_after_reservation")
                else:
                    check(source_hashes(root) == config["profile"]["source_sha256_lf"], "Paired runtime changed")
                    ledger.reserve(batch, [(ticket, Bound(llm=bound))])
                    previous = held
                    try:
                        row, receipt = call(case, meta, "live", key, ledger=ledger,
                                            reasoning_effort=meta["reasoning_effort"], provider_api=meta["provider_api"])
                        row["llm_nusd"] = receipt.llm if receipt is not None else None
                    except (OSError, RuntimeError) as error:
                        row = failed_record(meta, type(error).__name__, error)
                observed.append(row)
                atomic_lines(directory / "calls.jsonl", observed)
            cost = validate_amount(row, case, meta, seen)
            posted = held if cost is None else ("settled", cost, bound, 0, 0, 0, 0)
            check(previous in (held, posted), "A paired observation does not match its ledger ticket")
            if previous != posted:
                ledger.settle(ticket, Bound(llm=cost))
                ledger.export()
            costs.append(cost)
            resulting[ticket] = posted
        check(ledger_rows(ledger, batch) == resulting, "Public paired ledger differs from reconciled observation prefix")
        report = summary(observed, costs, config)
        save(directory / "summary.json", report)
        return report


def review(directory):
    prior = read(directory / "admission.json")
    config = checked_admission(directory, COHORT[prior["suite"]])
    jobs, current = plan(ROOT, config["suite"])
    # Later code can regrade a sealed archive. Require the same scripts, assignment, transport,
    # baseline policy, and internal profile integrity, while every row still passes current regrade().
    for k in ("selection", "slots", "max_attempts", "max_openai_nusd", "purpose", "max_deepgram_nusd"):
        check(config.get(k) == current[k], "Archive differs from the original public assignment")
    for k, v in current["profile"].items():
        if k not in ("source_sha256_lf", "grader_sha256", "profile_sha256"):
            check(config["profile"].get(k) == v, "Archive differs from the common transport or baseline policy")
    profile = dict(config["profile"])
    archived_sources = profile.get("source_sha256_lf")
    check(isinstance(archived_sources, dict) and archived_sources, "Archive lacks its recorded source manifest")
    archived_grade = {k: v for k, v in archived_sources.items() if k.startswith("battery/grader/") or k == "runner/calls.py"}
    check(profile.get("grader_sha256") == plan_sha256(archived_grade), "Archived grader digest differs from its source manifest")
    check(profile.pop("profile_sha256") == plan_sha256(profile), "Public profile digest differs")
    rows = observations(directory / "calls.jsonl")
    check(len(rows) <= len(jobs), "Extra public paired rows")
    seen = set()
    costs = [validate_amount(row, job[0], assignment(i, job, config), seen)
             for i, (row, job) in enumerate(zip(rows, jobs[:len(rows)], strict=True))]
    report = summary(rows, costs, config)
    check(read(directory / "summary.json") == report, "Public paired summary differs from the receipts")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "qualify", "run", "review"))
    parser.add_argument("--suite", choices=COHORT, default="dev")
    parser.add_argument("--expect-plan")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args(argv)
    if args.live != (args.action == "run") or (args.limit is not None or args.expect_plan) and not args.live:
        parser.error("Only run accepts --live, --limit and --expect-plan")
    if args.archive and args.action != "review":
        parser.error("--archive applies to offline review only")
    directory = ROOT / "results/local" / COHORT[args.suite]
    if args.action == "review":
        print(json.dumps(review(args.archive or directory)))
        return 0
    jobs, config = plan(ROOT, args.suite)
    if args.action == "run":
        if args.expect_plan != config["plan_sha256"]:
            parser.error("Supply the digest from this installed public plan")
        from runner.__main__ import key_from_local
        from web.check_receipt_model_journey import canonical_ledger
        ledger = canonical_ledger()
        with run_lock(ROOT / ".work/measured-run"):
            report = run(directory, jobs, config, ledger, key_from_local("OPENAI_API_KEY"), limit=args.limit)
    elif args.action == "qualify":
        paired = [(case, version) for case, version, repeat in jobs if repeat == 1]
        rows = [text_call(case, {"agent_version": v, "readback_decision": config["profile"]["readback_decision"]},
                          "fake")[0] for case, v in paired]
        check(all(regrade(row) == row["grade"] for row in rows), "Offline grades differ")
        report = {"fixture_conversations": len(rows), "graded_by_version": dict(Counter(v for _, v in paired)),
                  "observed_fixture_passes": dict(Counter(row["agent_version"] for row in rows if row["grade"]["passed"])),
                  "paid_requests": 0, "plan_sha256": config["plan_sha256"]}
    else:
        report = {k: config[k] for k in ("batch", "plan_sha256", "max_attempts", "max_openai_nusd",
                                          "max_deepgram_nusd", "repeats_per_arm", "selection", "slots")}
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
