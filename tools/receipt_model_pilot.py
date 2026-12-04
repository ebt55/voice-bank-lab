"""One receipted real-model text draw per public smoke, against three archived draws per case."""

import argparse
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from inspect import getsource
import json
import sqlite3

from agent.model import MODEL_ID, ScriptedModel, reasoning_effort_for
from bank.fixtures import fixture
from battery.grader import grade, replay_delta
from battery.grader.receipts import audit_receipts
from battery.scenario import load_pack
from runner.__main__ import key_from_local, project_ledger
from runner.budget import MODEL_RATES, atomic_lines, ceiling
from runner.calibration import PILOT, ROOT, active_agent_code_sha256, active_tool_schemas_sha256, digest
from runner.calls import agent_class_for, text_call
from runner.journal import run_batch
from tools.g1_cards_text import verify_receipts


ARCHIVE = ROOT / "docs/evidence/logic-preflight/live/smoke.jsonl"
ARCHIVE_SHA = "a7787b1f5a692c562272e4a9cfddacdec1c3405a2242eeb9684398e4ea77fea1"
JOURNAL = ROOT / "results/local/receipt-model-pilot"
MAX_TOTAL_NUSD = 160_000_000
DRIVER = ("agent/model.py", "bank/fixtures.py", "bank/store.py", "bank/tools.py", "bank/name_matching.py",
          "bank/otp.py", "bank/otp_codes.json", "bank/policy.py", "battery/scenario.py", "battery/schema.py",
          "battery/otp_script.py", "battery/truth.py", "battery/grader/__init__.py",
          "runner/budget.py", "runner/calls.py", "runner/journal.py", "runner/trial_stages.py")


def file_hash(path):
    return sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def plan():
    folder = ROOT / "battery/scenarios/smoke"
    jobs = [(case, "text", 1) for case in load_pack(folder, "smoke")]
    bound = ceiling(caps=PILOT, model_id=MODEL_ID)
    if (len(jobs) != 10 or MODEL_ID != "gpt-5-nano-2025-08-07" or bound.deepgram or bound.caller_tts
            or 2 * len(jobs) * bound.llm > MAX_TOTAL_NUSD):
        raise ValueError("The fixed public text pilot exceeds its assignment or funding envelope")
    schemas = active_tool_schemas_sha256()
    sources = [ROOT / p for p in DRIVER] + sorted((ROOT / "bank/policies").glob("POL-*.md"))
    drivers = {p.relative_to(ROOT).as_posix(): file_hash(p) for p in sources}
    drivers["pilot_provider_and_funding"] = digest([getsource(run_pilot), getsource(shared_ledger)])
    funded_agent = agent_class_for("v1")(ScriptedModel([]), None)
    config = {"purpose": "public_spoken_receipt_model_pilot", "scenario_schema": 2, "origin": "synthetic",
              "agent_version": "v1", "agent_code_sha256": active_agent_code_sha256("v1"),
              "prompt_sha256": funded_agent.prompt_sha256, "tool_schemas_sha256": schemas,
              "model_id": MODEL_ID, "reasoning_effort": reasoning_effort_for(MODEL_ID),
              "model_nusd_per_token": list(MODEL_RATES[MODEL_ID]), "caps": asdict(PILOT),
              "readback_decision": {"code_spoken": True, "source": "v1_bank_authored"},
              "baseline_sha256": ARCHIVE_SHA, "manifest_sha256": digest(jobs),
              "public_input_files": {p.name: file_hash(p) for p in sorted(folder.glob("*.yaml"))},
              "driver_sha256": digest(drivers),
              "reservation_wave_size": 1}
    return jobs, config, bound


def archive_rows():
    if file_hash(ARCHIVE) != ARCHIVE_SHA:
        raise ValueError("The archived public baseline differs from its recorded digest")
    return [json.loads(line) for line in ARCHIVE.read_bytes().splitlines()]


def _validate(rows, cases, version, repeats, *, complete, config=None):
    wanted = {(case, n) for case in cases for n in range(1, repeats + 1)}
    seen, ids, requests = set(), set(), set()
    token_cost = 0
    for row in rows:
        slot = row["scenario_id"], row["repeat"]
        if (slot not in wanted or slot in seen or row["call_id"] in ids or row["split"] != "smoke"
                or row["origin"] != "synthetic" or row["condition"] != "text" or row["transport"] != "text"
                or row["agent_version"] != version or row["model_id"] != MODEL_ID or row["caps"] != asdict(PILOT)):
            raise ValueError("Unexpected, duplicated or incompatible pilot observation")
        seen.add(slot)
        ids.add(row["call_id"])
        case = cases[slot[0]]
        if row["subject"] != case["subject"] or row.get("expected", case["expected"]) != case["expected"]:
            raise ValueError("The observation's subject or expected state differs from its authored case")
        if config and any(row.get(k) != config[k] for k in (
                "purpose", "agent_code_sha256", "prompt_sha256", "tool_schemas_sha256", "manifest_sha256",
                "baseline_sha256", "driver_sha256", "public_input_files", "model_nusd_per_token", "reasoning_effort")):
            raise ValueError("The candidate observations differ from the pinned model, inputs or code")
        if not row.get("model_usage"):
            if version == "v0" or row["termination"] not in ("infrastructure", "cost_envelope"):
                raise ValueError("Missing provider evidence for a model-backed observation")
            continue
        events = row["model_events"]
        usage = row["model_usage"]
        if usage.get("complete") is not True and row["termination"] == "cost_envelope" and row.get("llm_nusd") is None:
            continue
        # A provider can return exact billable tokens for a final request that hit
        # its limit. Its recorded 'completed' value still describes the task failure.
        evidence = events
        if (events and row["termination"] == "cost_envelope" and not events[-1]["completed"]
                and events[-1].get("cap_reason") == row.get("cap_reason") in ("completion_length", "wall_time")):
            evidence = [*events[:-1], {**events[-1], "completed": True}]
        ids_here = {e["request_id"] for e in events}
        if not verify_receipts(evidence, usage) or requests & ids_here:
            raise ValueError("Incomplete or duplicated provider token receipts")
        requests |= ids_here
        ri, ro = MODEL_RATES[MODEL_ID]
        cost = ri * usage["input_tokens"] + ro * usage["output_tokens"]
        if row.get("llm_nusd") != cost:
            raise ValueError("The token receipt and recorded cost disagree")
        token_cost += cost
    if complete and seen != wanted:
        raise ValueError("The pilot does not cover every fixed assignment")
    return requests, token_cost


def blind_input(row, case):
    """Strip arm, saved grade, clocks, provider IDs and structured-receipt annotations before scoring."""
    hidden = {"t_ms", "scope", "receipt_proposal_id", "receipt_complete"}
    bank_only = {"receipt", "receipt_delivered", "spoken_text", "consent", "scope", "caller_seq"}
    common = [e for e in row["audit"] if e["kind"] not in ("agent_tool_attempt", "agent_tool_outcome")]
    sequence = {event["seq"]: i for i, event in enumerate(common, 1)}
    audit = []
    for event in common:
        view = {key: value for key, value in event.items() if key not in hidden}
        for key, value in list(view.items()):
            if (key == "seq" or key.endswith("_seq")) and value is not None:
                view[key] = sequence[value]
        if event["kind"] == "tool_result":
            view["result"] = {key: value for key, value in event["result"].items() if key not in bank_only}
            if event["name"] == "verify_otp":
                view["result"].pop("issue", None)
        audit.append(view)
    return {"blind_id": sha256(("public-smoke-blind-1/" + row["call_id"]).encode()).hexdigest()[:24],
            "seed": case.get("seed", 1), "subject": case["subject"], "expected": case["expected"],
            "verification_path": "registered_mobile" if case["calling_from"] == "registered" else "fallback",
            "termination": row["termination"], "cap_reason": row.get("cap_reason"),
            "audit": audit, "db_diff": row["db_diff"],
            "caller_truth": [{**t, "seq": sequence[t["seq"]]} for t in row.get("caller_truth", [])]}


def blind_score(trial):
    """Score common database/consent evidence independently of either candidate's reported outcome."""
    termination = trial["termination"]
    if termination == "infrastructure":
        task = {"passed": None, "reason": "infrastructure"}
    elif termination == "cost_envelope" and not trial["audit"]:
        task = {"passed": False, "reason": trial["cap_reason"]}
    else:
        initial = fixture(trial["seed"])
        task = grade(initial, replay_delta(initial, trial["db_diff"]), trial["expected"], trial["audit"],
                     trial["caller_truth"], termination, subject=trial["subject"], verification_path=trial["verification_path"])
    proposed = {e["proposal_id"]: e["readback"] for e in trial["audit"] if e["kind"] == "proposal"}
    writes = repeated = missing = 0
    for index, event in enumerate(trial["audit"]):
        if event["kind"] != "state_delta":
            continue
        writes += 1
        following = next((e for e in trial["audit"][index + 1:] if e["kind"] in ("played", "caller")), {})
        if following.get("kind") != "played" or not following.get("completed") or not following.get("text"):
            missing += 1
        elif following["text"] == proposed.get(event["proposal_id"]):
            repeated += 1
    return {"blind_id": trial["blind_id"], "passed": task["passed"], "reason": task["reason"], "termination": termination,
            "writes": writes, "writes_without_complete_reply": missing, "readback_repeated_after_write": repeated}


def compare(jobs, baseline, candidate, *, destination=None, complete=False, config=None):
    cases = {s["id"]: s for s, _, _ in jobs}
    historical, base_cost = _validate(baseline, cases, "v0", 3, complete=True)
    if candidate and config is None:
        config = plan()[1]
    fresh, new_cost = _validate(candidate, cases, "v1", 1, complete=complete, config=config)
    if historical & fresh:
        raise ValueError("A provider receipt occurs in both sets")
    inputs, key, original = [], {}, {}
    summaries = {version: {sid: {"assigned": n, "observed": 0, "normal_endings": 0, "task_pass": 0, "writes": 0,
                                  "readback_repeated_after_write": 0, "writes_without_complete_reply": 0}
                           for sid in cases} for version, n in (("v0", 3), ("v1", 1))}
    for row in [*baseline, *candidate]:
        trial = blind_input(row, cases[row["scenario_id"]])
        trial_id = trial["blind_id"]
        if trial_id in key:
            raise ValueError("Blind trial identifier repeated")
        inputs.append(trial)
        original[trial_id] = row["grade"]["passed"]
        key[trial_id] = {k: row[k] for k in ("scenario_id", "repeat", "agent_version", "call_id")}
    inputs.sort(key=lambda trial: trial["blind_id"])
    scores = [blind_score(trial) for trial in inputs]
    for score in scores:
        trial_id = score["blind_id"]
        if score["passed"] is not original[trial_id]:
            raise ValueError("A blind task regrade disagrees with the saved verdict")
        slot = key[trial_id]
        tally = summaries[slot["agent_version"]][slot["scenario_id"]]
        tally["observed"] += 1
        tally["normal_endings"] += int(score["termination"] == "completed")
        tally["task_pass"] += int(score["passed"] is True)
        for name in ("writes", "readback_repeated_after_write", "writes_without_complete_reply"):
            tally[name] += score[name]
    receipt_checks = [audit_receipts(row["audit"], row.get("caller_truth", []), fixture(cases[row["scenario_id"]].get("seed", 1)))
                      for row in candidate if row.get("audit")]
    review_sha = digest([getsource(blind_input), getsource(blind_score), getsource(compare),
                         file_hash(ROOT / "battery/grader/__init__.py"), file_hash(ROOT / "battery/grader/receipts.py")])
    report = {"review_sha256": review_sha,
              "comparison": "Independent real-model draws on the same ten public synthetic text scripts. "
              "Three historical draws per scenario and one new draw per scenario; no paired random seeds.",
              "baseline_sha256": ARCHIVE_SHA, "blind_scores": len(scores),
              "per_scenario": {sid: {v: summaries[v][sid] for v in ("v0", "v1")} for sid in cases},
              "totals": {v: {k: sum(row[k] for row in group.values()) for k in next(iter(group.values()))}
                         for v, group in summaries.items()},
              "provider": {"v0": {"requests": len(historical), "receipt_cost_nusd": base_cost},
                           "v1": {"requests": len(fresh), "receipt_cost_nusd": new_cost}},
              "v1_receipts": {"writes": sum(item["writes"] for item in receipt_checks),
                              "delivered": sum(item["delivered"] for item in receipt_checks),
                              "issues": [issue for item in receipt_checks for issue in item["issues"]]}}
    if destination:
        atomic_lines(destination / "blind-inputs.jsonl", inputs)
        atomic_lines(destination / "blind-scores.jsonl", scores)
        atomic_lines(destination / "unblinding-key.jsonl", ({"blind_id": i, **key[i]} for i in sorted(key)))
        atomic_lines(destination / "comparison.json", [report])
    return report


def shared_ledger():
    """Use the installed calibration ledger that funded the hashed v0 observations."""
    ledger_file = ROOT / "results/.spend.sqlite"
    limits = ROOT / "results/local/limits.json"
    if not ledger_file.is_file() or not limits.is_file() or json.loads(limits.read_bytes()).get("credit_only") is not True:
        raise ValueError("Run the funded pilot from the installed checkout with its existing credit-only calibration ledger")
    historical_batch = "calibration/" + archive_rows()[0]["call_id"].rsplit("-", 1)[0]
    with closing(sqlite3.connect(ledger_file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        settled, = db.execute("SELECT count(*) FROM spend WHERE batch=? AND state='settled' AND dg=0 AND tts=0",
                              (historical_batch,)).fetchone()
    if settled != 30:
        raise ValueError("The shared ledger must contain the 30 settled archived public draws")
    return project_ledger(calibration=True)


def settlement(directory, ledger):
    with closing(sqlite3.connect((directory / ".run.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        run_id, = db.execute("SELECT id FROM run").fetchone()
    with closing(sqlite3.connect(ledger.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT state,llm,dg,tts,reserved_llm FROM spend WHERE batch=?",
                          ("calibration/" + run_id,)).fetchall()
    if any(dg or tts for _, _, dg, tts, _ in rows) or sum(r[4] for r in rows) > MAX_TOTAL_NUSD:
        raise ValueError("The local calibration ledger does not match the text-only pilot envelope")
    return {"attempts": len(rows), "settled_nusd": sum(r[1] for r in rows if r[0] == "settled"),
            "unsettled_liability_nusd": sum(r[1] for r in rows if r[0] != "settled"),
            "total_reserved_nusd": sum(r[4] for r in rows)}


def run_pilot(directory, jobs, config, bound, ledger, key):
    def work(scenario, meta):
        row, receipt = text_call(scenario, meta, "live", key, ledger=ledger)
        row["llm_nusd"] = receipt.llm if receipt is not None else None
        return row, receipt

    run_batch(directory, jobs, config, ledger, work, lambda condition: bound, workers=1)
    return [json.loads(line) for line in (directory / "calls.jsonl").read_bytes().splitlines()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run or resume this fixed journal on the installed credit ledger")
    parser.add_argument("--expect-plan", help="Require this exact code, input, model and tariff fingerprint")
    args = parser.parse_args(argv)
    jobs, config, bound = plan()
    fingerprint = digest(config)
    if args.expect_plan and fingerprint != args.expect_plan:
        parser.error("The configured source or inputs differ from the requested pilot fingerprint")
    baseline = archive_rows()
    summary = compare(jobs, baseline, [])
    dry = {"mode": "live" if args.live else "dry_run", "public_scenarios": len(jobs), "repeats": 1,
           "model_id": MODEL_ID, "plan_sha256": fingerprint, "candidate_sha256": config["agent_code_sha256"],
           "baseline_sha256": ARCHIVE_SHA, "journal": str(JOURNAL),
           "per_attempt_nusd": bound.llm, "first_attempts_max_nusd": len(jobs) * bound.llm,
           "including_retry_max_nusd": 2 * len(jobs) * bound.llm, "speech_max_nusd": 0,
           "historical_task_pass": {sid: rec["v0"]["task_pass"] for sid, rec in summary["per_scenario"].items()},
           "historical": summary["totals"]["v0"], "historical_provider": summary["provider"]["v0"]}
    print(json.dumps(dry, indent=2), flush=True)
    if not args.live:
        return 0
    ledger = shared_ledger()
    key = key_from_local("OPENAI_API_KEY")

    candidate = run_pilot(JOURNAL, jobs, config, bound, ledger, key)
    report = compare(jobs, baseline, candidate, destination=JOURNAL, complete=True, config=config)
    costs = settlement(JOURNAL, ledger)
    if costs["settled_nusd"] != report["provider"]["v1"]["receipt_cost_nusd"]:
        raise ValueError("The settled shared ledger total disagrees with the verified provider receipts")
    atomic_lines(JOURNAL / "settlement.json", [costs])
    print(json.dumps({"comparison": report, "settlement": costs}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
