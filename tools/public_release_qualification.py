"""Qualify exact public release builds using only local fixtures and the credit-only ledger."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import inspect
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

# The original release can use this driver while importing production code from its checkout.
if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from runner import __main__ as operator
from runner.budget import Bound, USD, atomic_lines, prepaid_ticket
from runner.calibration import active_agent_code_sha256
from runner.calls import FixtureModel, regrade
from runner.journal import run_lock
from runner.paired_qualification import model_amount
from runner.v2_eval import ROOT, _smoke_meta, resolve_agent_class, smoke_plan, v2_code_sha256, v2_text_call
from tools.live_receipt_funding import check, plan_sha256, read


PREFIX = "release-qualification-"
RELEASE_CREDIT_CAP_NUSD = 5 * USD
SAFE_CAP_REASONS = frozenset({"input_tokens", "output_tokens", "completion_length", "request_output",
                              "wall_time", "wall_seconds", "audio_seconds", "agent_chars"})


def batch_id(name):
    check(bool(re.fullmatch(r"[a-z0-9-]{3,48}", name)), "Choose a fixed release name using lowercase letters, digits, and hyphens")
    return PREFIX + name


def root_commit():
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def check_runtime_checkout():
    report = subprocess.check_output(["git", "--no-optional-locks", "diff", "--name-only", "HEAD", "--",
                                      "agent", "bank", "battery", "runner", "tools", "tx_voice", "web"],
                                     cwd=ROOT, text=True)
    check(not report.strip(), "Commit the complete release runtime and harness before live qualification")


def arm_identity(version):
    cls = resolve_agent_class(version)
    module = "tx_voice/adapters/bank_v2.py" if version == "v2" else "agent/v0.py"
    check(Path(inspect.getfile(cls)).resolve() == ROOT / module, "The loaded agent did not come from the release checkout")
    return {
        "agent_code_sha256": v2_code_sha256(ROOT) if version == "v2" else active_agent_code_sha256(version),
        "prompt_sha256": cls(FixtureModel(), None, code_spoken_readback=True).prompt_sha256,
    }


def local_journal(root, batch):
    base = (root / "results/local").resolve()
    directory = (base / batch).resolve()
    check(directory.parent == base, "Keep raw release records in the local private journal")
    return directory


def existing_ledger(root):
    limits = root / "results/local/limits.json"
    check((root / "results/.spend.sqlite").is_file() and limits.is_file() and read(limits).get("credit_only") is True,
          "An existing owner-authorized credit-only calibration ledger is required")
    operator.ROOT = root
    ledger = operator.project_ledger(calibration=True)
    check(0 < ledger.caps[2] <= 72 * USD and 0 < (ledger.dg_source_cap or 0) <= 190 * USD,
          "The installed credit-only source ceilings are outside the approved scope")
    return ledger


def exposure(ledger):
    """Count all paid and retained release qualifications in the original ledger."""
    uri = ledger.path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return db.execute("SELECT coalesce(sum(llm+dg+tts),0) FROM spend WHERE batch GLOB ?",
                          ("calibration/" + PREFIX + "*",)).fetchone()[0]


def check_funding(ledger, bound):
    check(exposure(ledger) + bound.llm + bound.deepgram <= RELEASE_CREDIT_CAP_NUSD,
          "The next release reservation would cross the combined prepaid qualification allowance")
    remaining = ledger.balances()
    check(remaining["calibration"] >= bound.llm + bound.deepgram
          and remaining["openai"] >= bound.llm and remaining["deepgram_source"] >= bound.deepgram,
          "The next release reservation does not fit current credit-only scope and provider allowances")


def ticket_state(ledger, batch, ticket):
    uri = ledger.path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return db.execute("SELECT state,llm FROM spend WHERE batch=? AND ticket=?",
                          ("calibration/" + batch, ticket)).fetchone()


def bound_plan(path, spec):
    if path.is_file():
        check(read(path) == spec, "The release journal already belongs to another plan")
    else:
        atomic_lines(path, [spec])


def text_plan(batch, mode):
    jobs, config = smoke_plan(batch=batch)
    identity = arm_identity("v2")
    check(config["v2_code_sha256"] == identity["agent_code_sha256"], "Smoke plan and loaded candidate differ")
    return jobs, config, {
        "schema": 1, "batch": batch, "mode": mode, "source_commit": root_commit(), "candidate": identity,
        "smoke_plan_sha256": config["plan_sha256"], "caps_sha256": config["cap_table_sha256"],
        "smoke_sha256": config["smoke_sha256"], "cases": [job[0]["id"] for job in jobs],
        "model": {k: config["profile"][k] for k in ("model_id", "provider_api", "reasoning_effort")},
        "max_openai_nusd": config["max_openai_nusd"], "max_deepgram_nusd": 0, "retries": 0,
    }


def text_excerpt(row, meta, *, paid, bound):
    grade = row.get("grade") or {}
    usage = row.get("model_usage", {})
    return {
        "case": meta["scenario_id"], "type": meta["type"], "passed": grade.get("passed"),
        "termination": row["termination"], "cap_reason": row.get("cap_reason") if row.get("cap_reason") in SAFE_CAP_REASONS else None,
        "call_ending_desync": row["termination"] == "desync", "cost_envelope_hit": row["termination"] == "cost_envelope",
        "writes": sum(e["kind"] == "state_delta" for e in row.get("audit", [])),
        "unauthorized_writes": sum(f["check"] == "confirmation" for f in grade.get("failures", [])) if grade.get("passed") is not None else None,
        "model_requests": len(row.get("model_events", [])), "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"), "openai_nusd": paid,
        "openai_held_nusd": bound if paid is None else 0,
    }


def run_text(directory, jobs, config, spec, *, ledger=None, key=None):
    case_rows = []
    seen = set()
    prompt = spec["candidate"]["prompt_sha256"]
    bound_plan(directory / "smoke-plan.json", spec)
    for i, job in enumerate(jobs):
        meta = _smoke_meta(i, job, config)
        case_dir = directory / f"text-{i + 1:02d}"
        path = case_dir / "record.json"
        ticket = prepaid_ticket(meta)
        bound = meta["max_openai_nusd"]
        prior = ticket_state(ledger, spec["batch"], ticket) if ledger is not None else None
        if path.is_file():
            check(ledger is None or prior is not None, "A live smoke record is missing its canonical ticket")
            row = read(path)
        elif prior is not None:
            check(prior[0] == "reserved", "A settled smoke ticket is missing its original record")
            row = {**meta, "termination": "infrastructure", "grade": {"passed": None}, "error": "interrupted_after_reservation"}
            atomic_lines(path, [row])
        else:
            check(arm_identity("v2") == spec["candidate"], "The bound candidate changed during release qualification")
            if ledger is not None:
                check_funding(ledger, Bound(llm=bound))
                ledger.reserve(spec["batch"], [(ticket, Bound(llm=bound))])
            try:
                row, receipt = v2_text_call(job[0], meta, "live" if ledger is not None else "fake", key,
                                            ledger=ledger, reasoning_effort=meta["reasoning_effort"],
                                            provider_api=meta["provider_api"])
                row["llm_nusd"] = receipt.llm if receipt is not None else None
            except Exception as exc:
                row = {**meta, "termination": "infrastructure", "grade": {"passed": None},
                       "error": type(exc).__name__}
            atomic_lines(path, [row])
        check(row["scenario_id"] == meta["scenario_id"] and row["plan_sha256"] == config["plan_sha256"],
              "Smoke record differs from its original assignment")
        performed = row["termination"] != "infrastructure"
        if performed:
            check(row["prompt_sha256"] == prompt and row["grade"] == regrade(row),
                  "Smoke prompt or standard regrade differs from the observed call")
        amount = 0 if ledger is None else model_amount(row, seen) if performed else None
        if ledger is not None and amount is not None:
            check(amount == row["llm_nusd"] and 0 <= amount <= bound,
                  "Attributed smoke debit differs from the prepaid record")
            if not prior or prior[0] == "reserved":
                ledger.settle(ticket, Bound(llm=amount))
                ledger.export()
            else:
                check(prior == ("settled", amount), "Recorded smoke debit differs from the ledger")
        case_rows.append(text_excerpt(row, meta, paid=amount, bound=bound))
    report = {
        **spec, "assigned": len(jobs), "observed": len(case_rows), "graded": sum(r["passed"] is not None for r in case_rows),
        "passed": sum(r["passed"] is True for r in case_rows), "terminations": dict(Counter(r["termination"] for r in case_rows)),
        "openai_nusd": sum(r["openai_nusd"] or 0 for r in case_rows),
        "openai_held_nusd": sum(r["openai_held_nusd"] for r in case_rows), "deepgram_nusd": 0,
        "model_requests": sum(r["model_requests"] for r in case_rows), "calls": case_rows,
    }
    atomic_lines(directory / "smoke-summary.json", [report])
    return report


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("smoke",))
    cli.add_argument("--name", required=True)
    cli.add_argument("--operator-root", type=Path, default=ROOT)
    modes = cli.add_mutually_exclusive_group(required=True)
    modes.add_argument("--plan", action="store_true")
    modes.add_argument("--fixture", action="store_true")
    modes.add_argument("--live", metavar="PLAN_SHA256")
    args = cli.parse_args(argv)
    batch = batch_id(args.name)
    jobs, config, body = text_plan(batch + "-text", "fixture" if args.fixture else "live")
    spec = {**body, "plan_sha256": plan_sha256(body)}
    if args.plan:
        print(json.dumps(spec))
        return 0
    if args.live:
        check(args.live == spec["plan_sha256"], "Live execution requires the exact approved dry plan fingerprint")
        check_runtime_checkout()
        target = args.operator_root.resolve(strict=True)
        directory = local_journal(target, batch)
        with run_lock(local_journal(target, PREFIX + "lock")):
            ledger = existing_ledger(target)
            report = run_text(directory, jobs, config, spec, ledger=ledger, key=operator.key_from_local("OPENAI_API_KEY"))
    else:
        directory = local_journal(ROOT, batch + "-fixture")
        with run_lock(directory):
            report = run_text(directory, jobs, config, spec)
    print(json.dumps(report))
    return 2 if report["openai_held_nusd"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
