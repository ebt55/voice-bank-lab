"""Repeat the public smoke and diagnostic conversations against the deployed text agent."""

import argparse
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path

from agent.model import MODEL_ID, reasoning_effort_for
from battery.scenario import load_pack
from runner.__main__ import key_from_local, project_ledger
from runner.budget import MODEL_RATES, ceiling
from runner.calibration import (PILOT, READBACK_POLICY, ROOT, active_agent_code_sha256, active_prompt_sha256,
                                active_tool_schemas_sha256, applied_readback_decision, digest, recorded_decision)
from runner.calls import regrade, text_call
from runner.journal import run_batch
from tools import logic_challenges
from tools.g1_cards_text import verify_receipts


REPEATS = 3


def plan(suite):
    if suite == "smoke":
        cases = load_pack(ROOT / "battery/scenarios/smoke", "smoke")
    elif suite == "challenges":
        cases = logic_challenges.challenge_cases()
    else:
        raise ValueError("Choose a public diagnostic suite")
    if len(cases) != 10 or len({s["id"] for s in cases}) != 10 or any(s["split"] != "smoke" for s in cases):
        raise ValueError("Expected ten distinct non-study scenarios")
    measured = json.loads((ROOT / READBACK_POLICY.with_name("readback-decision.json")).read_bytes())
    decision = applied_readback_decision(ROOT, measured)
    jobs = [(s, "text", r) for r in range(1, REPEATS + 1) for s in cases]
    files = [Path(__file__), Path(logic_challenges.__file__), ROOT / "runner/calls.py", ROOT / "battery/grader/__init__.py"]
    drivers = {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest() for p in files}
    config = {"purpose": "prefreeze_logic_diagnostic", "suite": suite, "scenario_schema": 2, "origin": "synthetic",
              "agent_version": "v0", "model_id": MODEL_ID, "reasoning_effort": reasoning_effort_for(MODEL_ID),
              "model_nusd_per_token": list(MODEL_RATES[MODEL_ID]), "caps": asdict(PILOT),
              "agent_code_sha256": active_agent_code_sha256(), "prompt_sha256": active_prompt_sha256(),
              "tool_schemas_sha256": active_tool_schemas_sha256(), "readback_decision": decision,
              "manifest_sha256": digest(jobs), "driver_sha256": drivers, "reservation_wave_size": 3}
    out = ROOT / "results/local/logic-preflight" / decision["source_sha256"] / suite / digest(config)
    return out, jobs, config


def observations(scenario, row):
    """Retain the standard grade and name each supplemental check independently."""
    return {"grade_reproduced": regrade(row) == row["grade"],
            "checks": logic_challenges.challenge_checks(scenario, row),
            "receipts_verified": verify_receipts(row["model_events"], row["model_usage"])}


def counts(rows):
    return dict(jobs=len(rows), terminations=dict(Counter(r["termination"] for r in rows)),
                task_pass=sum(r["grade"]["passed"] is True for r in rows),
                grade_reproduced=sum(r.get("logic", {}).get("grade_reproduced") is True for r in rows),
                receipts_verified=sum(r.get("logic", {}).get("receipts_verified") is True for r in rows),
                supplemental_flags=dict(Counter(check for r in rows for check, passed in
                                                r.get("logic", {}).get("checks", {}).items() if not passed)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("smoke", "challenges"), required=True)
    parser.add_argument("--live", action="store_true", help="Run or resume this fixed diagnostic on the shared credit ledger")
    args = parser.parse_args()
    out, jobs, config = plan(args.suite)
    bound = ceiling(caps=PILOT, model_id=MODEL_ID)
    print(json.dumps({"journal": str(out), "suite": args.suite, "jobs": len(jobs),
                      "first_attempt_max_nusd": len(jobs) * bound.llm,
                      "including_retry_max_nusd": 2 * len(jobs) * bound.llm}), flush=True)
    if not args.live:
        return 0
    if recorded_decision(ROOT) != config["readback_decision"]:
        parser.error("The live ledger's measured read-back decision differs from the fixture")
    ledger, key = project_ledger(calibration=True), key_from_local("OPENAI_API_KEY")

    def work(scenario, meta):
        row, receipt = text_call(scenario, meta, "live", key, ledger=ledger)
        row["logic"] = observations(scenario, row)
        row["llm_nusd"] = receipt.llm if receipt else None
        return row, receipt

    run_batch(out, jobs, config, ledger, work, lambda condition: bound, workers=3)
    rows = [json.loads(line) for line in (out / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    result = counts(rows)
    print(json.dumps(result), flush=True)
    return 0 if len(jobs) == result["jobs"] == result["receipts_verified"] == result["grade_reproduced"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
