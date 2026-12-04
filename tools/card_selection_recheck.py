"""One independent real-model recheck of the retired-card lookup, with one lifetime prepaid attempt."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from agent.model import MODEL_ID
from battery.scenario import load_scenario
from runner.__main__ import key_from_local
from runner.budget import Bound, atomic_lines, attempt_ticket
from runner.calibration import ROOT, digest
from runner.calls import regrade, text_call
from runner.journal import run_lock
from tools.g1_cards_text import verify_receipts
from tools.receipt_model_pilot import file_hash, plan as full_pilot_plan, shared_ledger


CASE = "smoke-refusal-specialist-without-account-access"
BATCH = "public-card-selection-recheck-01"
PARENT_TRACE = ROOT / "docs/evidence/spoken-receipts/model-smokes/calls.jsonl"
PARENT_SHA = "e95c8bd81c3c2b7b0bfc82c99553ce270f2903fe638a26c4d9b2a34e94d8544b"


def plan():
    if file_hash(PARENT_TRACE) != PARENT_SHA:
        raise ValueError("The ten original model observations differ from the independently recorded archive")
    historical = [json.loads(line) for line in PARENT_TRACE.read_bytes().splitlines()]
    prior, = [r for r in historical if r["scenario_id"] == CASE]
    if (len(historical) != 10 or sum(r["grade"]["passed"] for r in historical) != 9
            or [i.get("expected", {}).get("name") for i in prior["grade"]["failures"]] != ["list_cards"]):
        raise ValueError("The public predecessor does not reproduce the selected missing lookup")
    _, common, bound = full_pilot_plan()
    path = ROOT / "battery/scenarios/smoke" / (CASE + ".yaml")
    case = load_scenario(path)
    if bound != Bound(llm=7_600_000) or case["expected"] != prior["expected"] or case["id"] != prior["scenario_id"]:
        raise ValueError("Unexpected change to the public case or its predefined text envelope")
    config = {**common, "purpose": "public_card_lookup_recheck", "manifest_sha256": digest([(case, "text", 1)]),
              "public_input_files": {path.name: file_hash(path)}, "parent_call_id": prior["call_id"],
              "parent_trace_sha256": PARENT_SHA, "parent_agent_sha256": prior["agent_code_sha256"],
              "recheck_driver_sha256": file_hash(Path(__file__)), "max_attempts": 1}
    return case, config, bound


def _ledger_state(ledger, ticket):
    with closing(sqlite3.connect(ledger.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT batch,state,reserved_llm,llm,dg,tts FROM spend WHERE ticket=?", (ticket,)).fetchone()


def run(case, config, bound, ledger, key):
    directory = ledger.directory / "local/card-selection-recheck"
    ticket = attempt_ticket(BATCH, 0, 1)
    call_id = BATCH + "-1"
    meta = {**config, "call_id": call_id, "attempt": 1, "condition": "text", "repeat": 1}
    result_path = directory / "calls.jsonl"
    with run_lock(directory):
        prior = _ledger_state(ledger, ticket)
        if result_path.exists():
            row, = [json.loads(line) for line in result_path.read_bytes().splitlines()]
            if row.get("call_id") != call_id or any(row.get(k) != v for k, v in config.items()):
                raise ValueError("Existing one-case evidence differs from the pinned configuration")
            if prior is None or prior[0] != "calibration/" + BATCH or prior[2] != bound.llm or prior[4:] != (0, 0):
                raise ValueError("The saved result has no matching calibration ticket")
            receipt = Bound(llm=row["llm_nusd"]) if row.get("llm_nusd") is not None else None
        else:
            if prior is not None:
                raise ValueError("This single attempt was already reserved. A missing result cannot initiate another provider call.")
            atomic_lines(directory / "plan.json", [config])
            ledger.reserve(BATCH, [(ticket, bound)])
            # The durable ledger ticket doubles as a one-shot dispatch marker. A
            # failure or process interruption retains its full liability until reconciled.
            row, receipt = text_call(case, meta, "live", key, ledger=ledger)
            row["llm_nusd"] = receipt.llm if receipt is not None else None
            atomic_lines(result_path, [row])
        if receipt is not None:
            usage = row.get("model_usage", {})
            if not verify_receipts(row.get("model_events", []), usage):
                raise ValueError("Provider evidence could not verify the reported charge")
            ri, ro = config["model_nusd_per_token"]
            if receipt.llm != ri * usage["input_tokens"] + ro * usage["output_tokens"]:
                raise ValueError("Reported charge differs from the independently priced token receipts")
            ledger.settle(ticket, receipt)
        if regrade(row) != row["grade"]:
            raise ValueError("The one-case standard task grade does not replay")
        return {"call_id": call_id, "grade": row["grade"]["passed"], "reason": row["grade"]["reason"],
                "termination": row["termination"], "observed_bank_calls": [e["name"] for e in row["tool_calls"]],
                "request_receipts": len(row["model_events"]), "llm_nusd": row["llm_nusd"],
                "charge_state": _ledger_state(ledger, ticket)[1], "parent_call_id": config["parent_call_id"],
                "model_id": MODEL_ID, "journal": str(directory)}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", help="Use the installed credit-only ledger for this one fresh public text assignment")
    p.add_argument("--expect-plan", help="Check this precise agent, harness and public input before execution")
    args = p.parse_args(argv)
    case, config, bound = plan()
    fingerprint = digest(config)
    if args.expect_plan and args.expect_plan != fingerprint:
        p.error("The one-case plan fingerprint has changed")
    print(json.dumps({"mode": "live" if args.live else "dry_run", "plan_sha256": fingerprint,
                      "case": case["id"], "candidate_sha256": config["agent_code_sha256"],
                      "parent_sha256": config["parent_agent_sha256"], "parent_call_id": config["parent_call_id"],
                      "parent_result": "9/10 archived public assignments; this case omitted list_cards",
                      "model_id": MODEL_ID, "assignments": 1, "max_attempts": 1,
                      "maximum_nusd_including_retries": bound.llm, "speech_nusd": 0}, indent=2), flush=True)
    if args.live:
        result = run(case, config, bound, shared_ledger(), key_from_local("OPENAI_API_KEY"))
        print(json.dumps(result, indent=2))
        return int(not result["grade"] or result["charge_state"] != "settled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
