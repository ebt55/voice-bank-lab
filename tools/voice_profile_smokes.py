"""Qualify the active voice profile on ten public text smokes or regrade historical comparisons."""

import argparse
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

from agent.model import VOICE_DECISION_PROFILES
from battery.scenario import load_pack
from runner.__main__ import key_from_local
from runner.budget import Bound, MODEL_RATES, USD, atomic_lines, ceiling, prepaid_ticket
from runner.calibration import PILOT, ROOT, active_agent_code_sha256
from runner.calls import regrade, text_call
from runner.journal import run_lock
from runner.plan import corpus_digest
from tools.g1_cards_text import verify_receipts
from tools.live_receipt_funding import LATENCY_PROFILES, WORKFLOW_WINDOW, check, checked_admission, luna_responses_profile, plan_sha256, read, save
from tools.receipt_model_pilot import DRIVER, file_hash


BATCH = "voice-profile-smokes-v1"
JOURNAL = ROOT / "results/local" / BATCH
LUNA_BATCH = "voice-luna-responses-smokes"
LUNA_REPAIR_BATCH = "voice-luna-repair-smokes"
CONTROL = "nano-low"
SMOKE_DIGEST = "27277ad5ec5301da5c903d83a04ce9c7c56872cc772f5e1ae62087be1833fc3d"
MAX_ATTEMPTS = 20
MAX_OPENAI_NUSD = 355_500_000


def sources():
    paths = (*DRIVER, "agent/v0.py", "agent/v1.py", "agent/otp_input.py", "agent/identity_questions.py",
             "agent/spoken_input.py", "agent/voice/dob_words.py", "bank/RULES.md", "bank/spoken_session.py",
             "bank/receipts.py", "battery/grader/receipts.py", "battery/grader/voice_evidence.py",
             "tools/g1_cards_text.py", "tools/live_receipt_funding.py", "tools/voice_profile_smokes.py")
    files = [ROOT / name for name in paths] + sorted((ROOT / "bank/policies").glob("POL-*.md"))
    return {p.relative_to(ROOT).as_posix(): file_hash(p) for p in files}


def plan(candidate, *, responses=False, repair=False):
    check(candidate in LATENCY_PROFILES, "Choose one of the latency round candidate profiles")
    folder = ROOT / "battery/scenarios/smoke"
    cases = load_pack(folder, "smoke")
    check(len(cases) == MAX_ATTEMPTS // 2 and corpus_digest(folder) == SMOKE_DIGEST, "The ten original public scripts are required")
    profiles = {}
    check(not repair or responses, "The repaired public assignment requires Responses")
    if responses:
        check(candidate == "luna-none", "The Responses assignment requires Luna at none effort")
    for name in ([candidate] if responses else [CONTROL, candidate]):
        model, effort = VOICE_DECISION_PROFILES[name]
        profiles[name] = {"model_id": model, "reasoning_effort": effort, "model_nusd_per_token": list(MODEL_RATES[model]),
                          "max_openai_nusd": ceiling(caps=PILOT, model_id=model).llm}
    if responses:
        current = luna_responses_profile()
        profiles[candidate].update(provider_api=current["provider_api"], store=current["store"],
                                   prompt_cache_options=current["prompt_cache_options"])
        jobs = [(case, candidate) for case in cases]
        batch, purpose, count, limit = LUNA_BATCH, "current_voice_responses_smokes", 10, 131_000_000
        if repair:
            batch, purpose = LUNA_REPAIR_BATCH, "purchase_and_dob_repair_smokes"
    else:
        jobs = [(case, name) for i, case in enumerate(cases)
                for name in ((CONTROL, candidate) if i % 2 == 0 else (candidate, CONTROL))]
        batch, purpose, count, limit = BATCH, "public_voice_profile_smokes", MAX_ATTEMPTS, MAX_OPENAI_NUSD
    amount = sum(profiles[name]["max_openai_nusd"] for _, name in jobs)
    check(len(jobs) == count and 0 < amount <= limit, "Public smokes exceed the fixed budget")
    return jobs, {"batch": batch, "purpose": purpose, "candidate": candidate, "profiles": profiles,
                  "agent_version": "v1", "caps": asdict(PILOT), "max_attempts": count, "retries": 0,
                  "max_openai_nusd": amount, "max_deepgram_nusd": 0, "max_caller_tts_nusd": 0,
                  "smoke_sha256": SMOKE_DIGEST, "assignments": [[case["id"], name] for case, name in jobs],
                  "agent_code_sha256": active_agent_code_sha256("v1"), "source_sha256_lf": sources()}


def assignment(index, job, config):
    case, name = job
    return {**config["profiles"][name], "profile": name, "plan_sha256": config["plan_sha256"], "agent_version": "v1",
            "agent_code_sha256": config["agent_code_sha256"], "caps": config["caps"], "origin": "synthetic",
            "call_id": f"{config['batch']}-{index + 1}", "attempt": 1, "condition": "text", "repeat": 1,
            "scenario_id": case["id"], "split": "smoke", "subject": case["subject"],
            "readback_decision": {"code_spoken": True, "source": "v1_bank_authored"}}


def failed_record(meta, reason, error=None):
    record = {**meta, "transport": "text", "termination": "infrastructure", "grade": {"passed": None, "reason": reason},
              "model_events": [], "llm_nusd": None}
    if error is not None:
        record.update(provider_diagnostic=getattr(error, "diagnostic", {}), provider_request_id=getattr(error, "request_id", None))
    return record


def paid_receipt(row, case, meta, seen):
    check(all(row.get(k) == v for k, v in meta.items()) and row.get("transport") == "text",
          "Observation differs from its fixed text assignment")
    events = row["model_events"]
    ids = [event["request_id"] for event in events if event.get("request_id")]
    ids += [row["provider_request_id"]] if row.get("provider_request_id") else []
    check(len(set(ids)) == len(ids) and not seen.intersection(ids), "A provider request appears in multiple receipts")
    seen.update(ids)
    if row["termination"] == "infrastructure":
        check(row["grade"]["passed"] is None and not events and row["llm_nusd"] is None, "Invalid infrastructure observation")
        return None
    check(row["expected"] == case["expected"] and row["grade"] == regrade(row),
          "Recorded task grade differs from its original script or standard grader")
    if any((r.get("requested_model_id"), r.get("model_id"), r.get("reasoning_effort")) !=
           (meta["model_id"], meta["model_id"], meta["reasoning_effort"]) for r in events):
        return None
    if meta.get("provider_api") == "responses":
        responses = [r.get("response_id") for r in events]
        if (any(r.get("provider_api") != "responses" or r.get("cached_input_tokens") != 0
                or r.get("cache_write_tokens") != 0 for r in events)
                or any(not isinstance(rid, str) or not rid.startswith("resp_") for rid in responses)
                or len(set(responses)) != len(responses) or seen.intersection(responses)):
            return None
        seen.update(responses)
    usage, amount = row.get("model_usage", {}), row["llm_nusd"]
    if type(amount) is not int or not 0 <= amount <= meta["max_openai_nusd"] or usage.get("complete") is not True:
        return None
    if not events:
        return 0 if usage.get("input_tokens") == usage.get("output_tokens") == amount == 0 else None
    # A terminal cap can fail the task and still return a complete billable receipt.
    if (row["termination"] == "cost_envelope" and events[-1].get("completed") is False
            and events[-1].get("cap_reason") == row.get("cap_reason") in ("completion_length", "wall_time")):
        events = [*events[:-1], {**events[-1], "completed": True}]
    if not verify_receipts(events, usage, model_id=meta["model_id"], reasoning_effort=meta["reasoning_effort"]):
        return None
    ri, ro = meta["model_nusd_per_token"]
    return amount if amount == ri * usage["input_tokens"] + ro * usage["output_tokens"] else None


def observations(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()] if path.is_file() else []


def ledger_rows(ledger, batch=BATCH):
    uri = Path(ledger.path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return {ticket: (state, llm, reserve, dg, tts, reserve_dg, reserve_tts)
                for ticket, state, llm, reserve, dg, tts, reserve_dg, reserve_tts in db.execute(
                    "SELECT ticket,state,llm,reserved_llm,dg,tts,reserved_dg,reserved_tts FROM spend WHERE batch=?",
                    ("calibration/" + batch,))}


def summarize(records, costs, config):
    check(len(records) == len(costs) == config["max_attempts"], "The fixed text smoke assignment is incomplete")
    arms = {}
    for name in config["profiles"]:
        arm = [(r, amount) for r, amount in zip(records, costs, strict=True) if r["profile"] == name]
        arms[name] = {
            "assigned": len(arm), "task_pass": sum(r["grade"]["passed"] is True for r, _ in arm),
            "receipted_task_pass": sum(r["grade"]["passed"] is True and amount is not None for r, amount in arm),
            "misses": [{"case": r["scenario_id"], "reason": r["grade"]["reason"], "termination": r["termination"]}
                       for r, _ in arm if r["grade"]["passed"] is not True],
            "unverified_receipts": [r["scenario_id"] for r, amount in arm if amount is None],
            "provider_requests": sum(sum(bool(e.get("request_id")) for e in r["model_events"])
                                     + bool(r.get("provider_request_id")) for r, _ in arm),
            "openai_settled_nusd": sum(amount for _, amount in arm if amount is not None),
            "openai_held_nusd": sum(r["max_openai_nusd"] for r, amount in arm if amount is None),
        }
    return {"plan_sha256": config["plan_sha256"], "assigned": len(records), "arms": arms,
            "openai_settled_nusd": sum(a["openai_settled_nusd"] for a in arms.values()),
            "openai_held_nusd": sum(a["openai_held_nusd"] for a in arms.values()),
            "deepgram_nusd": 0, "caller_tts_nusd": 0}


def run(directory, jobs, config, ledger, key):
    check(ledger.calibration and 0 < ledger.caps[2] <= 72 * USD, "An existing OpenAI credit-only calibration ledger is required")
    with run_lock(directory):
        path = directory / "calls.jsonl"
        rows = observations(path)
        batch = config["batch"]
        existing = ledger_rows(ledger, batch)
        metadata = [assignment(i, job, config) for i, job in enumerate(jobs)]
        tickets = [prepaid_ticket(meta) for meta in metadata]
        check(existing.keys() <= set(tickets) and len(rows) <= len(jobs), "The ledger or journal contains an extra attempt")
        if (directory / "admission.json").is_file():
            check(checked_admission(directory, batch) == config, "The one-use smokes already have a different signed plan")
        else:
            check(not (existing or rows), "An existing ticket or observation needs its original admission")
            save(directory / "admission.json", config)
        maximum = sum(m["max_openai_nusd"] for m, t in zip(metadata, tickets, strict=True) if t not in existing)
        remaining = ledger.balances()
        check(maximum <= min(remaining["calibration"], remaining["openai"]), "The full remaining text assignment does not fit available credit")
        seen, costs, expected_ledger = set(), [], {}
        for i, ((case, name), meta, ticket) in enumerate(zip(jobs, metadata, tickets, strict=True)):
            limit = meta["max_openai_nusd"]
            held = ("reserved", limit, limit, 0, 0, 0, 0)
            prior = existing.get(ticket)
            if i < len(rows):
                row = rows[i]
            else:
                if prior is None:
                    check(sources() == config["source_sha256_lf"], "The installed driver differs from the checked assignment")
                    ledger.reserve(batch, [(ticket, Bound(llm=limit))])
                    prior = held
                    try:
                        row, receipt = text_call(case, meta, "live", key, ledger=ledger,
                                                 reasoning_effort=meta["reasoning_effort"], provider_api=meta.get("provider_api"))
                        row["llm_nusd"] = receipt.llm if receipt is not None else None
                    except (OSError, RuntimeError) as error:
                        row = failed_record(meta, type(error).__name__, error)
                else:
                    check(prior == held, "A prior spend has no attributable observation")
                    row = failed_record(meta, "interrupted_after_reservation")
                rows.append(row)
                atomic_lines(path, rows)
            amount = paid_receipt(row, case, meta, seen)
            costs.append(amount)
            terminal = held if amount is None else ("settled", amount, limit, 0, 0, 0, 0)
            check(prior in (held, terminal), "Local data differs from the canonical prepaid ticket")
            if prior != terminal:
                ledger.settle(ticket, Bound(llm=amount))
                ledger.export()
            expected_ledger[ticket] = terminal
            print(json.dumps({"case": case["id"], "profile": name, "passed": row["grade"]["passed"],
                              "openai_settled_nusd": amount}), flush=True)
        check(ledger_rows(ledger, batch) == expected_ledger, "Settled amounts differ from the recorded provider receipts")
        check(sources() == config["source_sha256_lf"], "The installed driver changed during the comparison")
        report = summarize(rows, costs, config)
        destination = directory / "summary.json"
        if destination.is_file():
            check(read(destination) == report, "Existing smoke result differs from reconstruction")
        else:
            save(destination, report)
        return report


def check_archive(folder):
    batch = read(folder / "admission.json")["batch"]
    check(batch in (BATCH, LUNA_BATCH, LUNA_REPAIR_BATCH), "Unknown text smoke cohort")
    config = checked_admission(folder, batch)
    jobs, fixed = plan(config["candidate"], responses=batch != BATCH, repair=batch == LUNA_REPAIR_BATCH)
    mutable_sources = {"source_sha256_lf", "agent_code_sha256"}
    check(all(config.get(k) == v for k, v in fixed.items() if k not in mutable_sources), "Archived text assignment differs from the fixed plan")
    rows = observations(folder / "calls.jsonl")
    seen = set()
    costs = [paid_receipt(row, job[0], assignment(i, job, config), seen)
             for i, (row, job) in enumerate(zip(rows, jobs, strict=True))]
    report = summarize(rows, costs, config)
    check(read(folder / "summary.json") == report, "Archived text smoke summary differs from reconstruction")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--check", type=Path, metavar="ARCHIVE")
    cohort = parser.add_mutually_exclusive_group()
    cohort.add_argument("--luna-responses", action="store_true", help="The first ten Luna Responses calls")
    cohort.add_argument("--luna-repair", action="store_true", help="Repeat the ten public cases after the purchase and birthday repair")
    cohort.add_argument("--candidate", choices=LATENCY_PROFILES)
    parser.add_argument("--expect-plan")
    args = parser.parse_args(argv)
    if args.check:
        if args.candidate or args.expect_plan or args.luna_responses or args.luna_repair:
            parser.error("Archive checks read the candidate and hash from the recorded plan")
        print(json.dumps(check_archive(args.check)))
        return 0
    current = args.luna_responses or args.luna_repair
    if not (args.candidate or current):
        parser.error("Choose --luna-responses, --luna-repair or a historical --candidate")
    if args.live and not current:
        parser.error("The earlier model comparisons are archived. Choose a Luna cohort for the supported model.")
    jobs, config = plan(args.candidate or "luna-none", responses=current, repair=args.luna_repair)
    journal = ROOT / "results/local" / config["batch"]
    fingerprint = plan_sha256(config)
    print(json.dumps({k: config[k] for k in ("candidate", "profiles", "max_attempts", "max_openai_nusd", "max_deepgram_nusd")}
                     | {"plan_sha256": fingerprint, "journal": str(journal)}), flush=True)
    if not args.live:
        return 0
    if args.expect_plan != fingerprint:
        parser.error("Live smokes require the checked dry plan hash")
    from web.check_receipt_model_journey import canonical_ledger

    with run_lock(ROOT / WORKFLOW_WINDOW):
        report = run(journal, jobs, {**config, "plan_sha256": fingerprint}, canonical_ledger(), key_from_local("OPENAI_API_KEY"))
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
