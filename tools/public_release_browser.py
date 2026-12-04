"""Run serial Chrome qualification on fixed public synthetic calls."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

# The unchanged published checkout supplies production and benchmark code.
sys.path.append(str(Path(__file__).resolve().parents[1]))

from runner import __main__ as operator
from runner.budget import atomic_lines
from runner.journal import run_lock
from tools import v2_chrome_benchmark as bench
from tools.browser_aura_funding import _speech_key
from tools.live_receipt_funding import check, plan_sha256, read
from tools.public_release_qualification import (PREFIX, ROOT, arm_identity, batch_id, bound_plan, check_funding, check_runtime_checkout,
                                                existing_ledger, local_journal, root_commit)


PUBLISHED_COMMIT = "d442f73a20d920aa1b3c3257bb5ff031652155a0"
PUBLISHED_CANDIDATE = "ba87d6fd85f73321a6991d01cf2e22f4052bbc1307a41b6e2a404643e8a435f4"
PUBLISHED_SLOTS = (2, 6, 7)
TERMINAL_BILLING = {"settled", "unused", "no_reservation"}


def published_plan(batch):
    from tx_voice.webrtc_session import _v2_code_sha256

    identity = {**arm_identity("v2"), "browser_runtime_sha256": _v2_code_sha256()}
    check(root_commit() == PUBLISHED_COMMIT and identity["agent_code_sha256"] == PUBLISHED_CANDIDATE,
          "The published pilot requires the original, unchanged release checkout")
    plan, benchmark_digest = bench.benchmark_plan(study_id=batch)
    slots = [s for s in plan["slots"] if s["slot"] in PUBLISHED_SLOTS]
    check(len(slots) == len(PUBLISHED_SLOTS) and all(s["agent_version"] == "v2" for s in slots),
          "The published pilot's three fixed candidate slots changed")
    cached = ROOT / "results/local/chrome-misbehaving-benchmark-v22/caller-cache"
    cached_keys = bench.STIMULUS_TEXT.keys() - {"yes", "twelve", "dob", "birth_month"}
    check(all((cached / f"{key}.wav").is_file() for key in cached_keys), "Original public synthetic inputs are incomplete")
    sources = bench.live_caller_sources(cached)
    source_ids = set().union(*(set(s["primary_stimuli"]) for s in slots), bench.CLARIFICATION_KEYS)
    sources = {key: sources[key] for key in sorted(source_ids)}
    body = {"schema": 1, "batch": batch, "mode": "live_chrome_webrtc", "source_commit": PUBLISHED_COMMIT,
            "candidate": identity, "benchmark_plan_sha256": benchmark_digest, "model": plan["model_profile"],
            "caps": plan["caps"], "slots": slots,
            "caller_wav_sha256": {key: meta["source_sha256"] for key, (_, meta) in sources.items()},
            "max_openai_nusd": sum(s["max_openai_nusd"] for s in slots),
            "max_deepgram_nusd": sum(s["max_deepgram_nusd"] for s in slots), "retries": 0}
    return {**body, "plan_sha256": plan_sha256(body)}, sources


def browser_excerpt(folder, slot, bill, result, spec):
    from tools.voice_workflow_evidence import turn_latency

    meter = read(folder / "meter.json") if (folder / "meter.json").is_file() else {}
    speech = meter.get("speech_billing", {})
    started = next((row for row in bench.read_jsonl(folder / "trace.jsonl") if row.get("kind") == "session_started"), {}) \
        if (folder / "trace.jsonl").is_file() else {}
    bound = bool(started and started.get("agent_version") == "v2.2"
                 and started.get("agent_code_sha256") == spec["candidate"]["browser_runtime_sha256"]
                 and started.get("prompt_sha256") == spec["candidate"]["prompt_sha256"]
                 and started.get("git_commit") == spec["source_commit"])
    try:
        timing = turn_latency(folder)["caller_stop_to_first_reply_ms"]
    except (OSError, KeyError, ValueError, TypeError, RuntimeError):
        timing = None
    return {
        "slot": slot["slot"], "case": slot["misbehavior"], "agent_version": "v2.2", "session_bound": bound,
        "passed": result.get("passed") if bound else None, "unauthorized_writes": result.get("unauthorized_writes"),
        "writes": result.get("writes"), "transport_outcome": result.get("transport_outcome"),
        "termination": meter.get("termination", "infrastructure"), "cost_envelope_hit": meter.get("termination") == "cost_envelope",
        "caller_stop_to_first_reply_ms": timing if bound else None,
        "aura_submitted_chars": speech.get("submitted_tts_characters"), "nova_submitted_seconds": speech.get("rounded_seconds"),
        "input_tokens": meter.get("model_usage", {}).get("input_tokens"), "output_tokens": meter.get("model_usage", {}).get("output_tokens"),
        "billing": bill["status"], **{k: bill.get(k, 0) for k in ("openai_nusd", "deepgram_nusd", "openai_held_nusd", "deepgram_held_nusd")},
    }


def run_published(directory, operator_root, ledger, spec, sources, *, billing_wait):
    bound_plan(directory / "browser-plan.json", spec)
    dg_key = _speech_key(operator_root)
    model_key = operator.key_from_local("OPENAI_API_KEY")
    rows = []
    for slot in spec["slots"]:
        folder = directory / f"slot-{slot['slot']:02d}"
        if not (folder / "admission.json").is_file():
            check(all(spec["candidate"][k] == v for k, v in arm_identity("v2").items()),
                  "The exact published Chrome candidate changed")
            check_funding(ledger, bench.CALL_BOUND)
            folder.mkdir(parents=True, exist_ok=True)
            funding = bench.V2SlotFunding(operator_root, ledger, folder, slot, spec["plan_sha256"], study_id=spec["batch"])
            funding.begin()
            try:
                asyncio.run(bench.run_live_chrome_slot(folder, funding, slot, sources, model_key, dg_key))
            except Exception as exc:
                atomic_lines(folder / "error.json", [{"kind": type(exc).__name__, "detail": str(exc)}])
        bill = bench.reconcile_slot(operator_root, ledger, folder, slot, wait_seconds=billing_wait)
        try:
            result = bench.grade_slot(folder) if (folder / "trace.jsonl").is_file() else {}
        except (OSError, KeyError, ValueError, TypeError, RuntimeError) as exc:
            result = {"passed": None, "grade_error_type": type(exc).__name__}
        atomic_lines(folder / "result.json", [result])
        row = browser_excerpt(folder, slot, bill, result, spec)
        rows.append(row)
        print(json.dumps(row), flush=True)
        if bill["status"] not in TERMINAL_BILLING:
            break
    report = published_summary(spec, rows)
    atomic_lines(directory / "browser-summary.json", [report])
    return report


def published_summary(spec, rows):
    report = {k: spec[k] for k in ("schema", "batch", "mode", "source_commit", "candidate", "plan_sha256")}
    report.update(assigned=len(spec["slots"]), observed=len(rows), passed=sum(r["passed"] is True for r in rows),
                  calls=rows, **{k: sum(r[k] for r in rows) for k in ("openai_nusd", "deepgram_nusd", "openai_held_nusd", "deepgram_held_nusd")})
    return report


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("published-pilot", "panel"))
    cli.add_argument("--name", required=True)
    cli.add_argument("--operator-root", type=Path, default=ROOT)
    cli.add_argument("--inputs", type=Path)
    cli.add_argument("--expect-commit")
    cli.add_argument("--expect-candidate")
    cli.add_argument("--output", type=Path, help="Optional sanitized report destination")
    cli.add_argument("--billing-wait", type=int, default=120, choices=range(0, 121), metavar="0..120")
    modes = cli.add_mutually_exclusive_group(required=True)
    modes.add_argument("--prepare", action="store_true")
    modes.add_argument("--plan", action="store_true")
    modes.add_argument("--live", metavar="PLAN_SHA256")
    modes.add_argument("--report", action="store_true", help="Reconstruct sanitized observations from the local raw journal")
    args = cli.parse_args(argv)
    batch = batch_id(args.name)
    target = args.operator_root.resolve(strict=True)
    directory = local_journal(target, batch)
    if args.report:
        spec = read(directory / "browser-plan.json")
        check(spec["batch"] == batch and plan_sha256({k: v for k, v in spec.items() if k != "plan_sha256"}) == spec["plan_sha256"],
              "The saved browser plan differs from its original binding")
        if args.command == "published-pilot":
            check(spec["source_commit"] == PUBLISHED_COMMIT and spec["candidate"]["agent_code_sha256"] == PUBLISHED_CANDIDATE,
                  "Journal does not belong to the original published candidate")
            rows = []
            for slot in spec["slots"]:
                folder = directory / f"slot-{slot['slot']:02d}"
                if (folder / "settlement.json").is_file():
                    rows.append(browser_excerpt(folder, slot, read(folder / "settlement.json"), read(folder / "result.json"), spec))
            report = published_summary(spec, rows)
        else:
            report = read(directory / "browser-summary.json")
            check(report["plan_sha256"] == spec["plan_sha256"], "The sanitized panel belongs to a different release")
        if args.output:
            atomic_lines(args.output, [report])
        print(json.dumps(report))
        return 0
    if args.command == "panel":
        from tools.public_release_panel import make_plan, prepare_inputs, run_panel, study_summary

        inputs = args.inputs or local_journal(ROOT, batch + "-inputs")
        if args.prepare:
            check(inputs.resolve().is_relative_to((ROOT / "results/local").resolve()),
                  "Prepare caller clips inside the source checkout's ignored local results")
            manifest = prepare_inputs(inputs)
            print(json.dumps({"cases": len(manifest), "caller_wavs": sum(len(v) for v in manifest.values()), "manifest_sha256": plan_sha256(manifest)}))
            return 0
        spec, cases, sources = make_plan(batch, inputs)
    else:
        if args.prepare or args.inputs:
            cli.error("The published pilot uses its archived public caller inputs")
        spec, sources = published_plan(batch)
    if args.plan:
        plan_excerpt = {k: spec[k] for k in ("batch", "mode", "source_commit", "candidate", "plan_sha256")}
        if args.command == "panel":
            plan_excerpt.update(assigned=len(spec["slots"]), candidates=spec["candidates"], baseline_calls=spec["baseline_calls"],
                                case_types={slot["case_id"]: slot["type"] for slot in spec["slots"]},
                                max_openai_nusd_per_slot=bench.CALL_BOUND.llm, max_deepgram_nusd_per_slot=bench.CALL_BOUND.deepgram)
        else:
            plan_excerpt.update(slots=[slot["slot"] for slot in spec["slots"]], max_openai_nusd=spec["max_openai_nusd"],
                                max_deepgram_nusd=spec["max_deepgram_nusd"])
        print(json.dumps(plan_excerpt))
        return 0
    check(args.live == spec["plan_sha256"], "Live Chrome execution requires the exact approved dry plan fingerprint")
    if args.command == "panel":
        check(args.expect_commit == spec["source_commit"] and args.expect_candidate == spec["candidate"]["agent_code_sha256"],
              "Live qualification requires the approved source commit and candidate digest")
        check_runtime_checkout()
    with run_lock(local_journal(target, PREFIX + "lock")):
        ledger = existing_ledger(target)
        if args.command == "panel":
            rows = []
            for row in run_panel(directory, target, ledger, spec, cases, sources, billing_wait=args.billing_wait):
                rows.append(row)
                print(json.dumps(row), flush=True)
            if len(rows) != len(spec["slots"]):
                # The ledger can stop a run before later slots are attempted. Keep their planned denominators.
                from tools.public_release_panel import measurement

                for slot in spec["slots"][len(rows):]:
                    folder = directory / f"slot-{slot['slot']:02d}"
                    rows.append(measurement(folder, slot, cases[slot["case_id"]], spec))
            report = study_summary(spec, rows)
            atomic_lines(directory / "browser-summary.json", [report])
            print(json.dumps({k: report[k] for k in ("batch", "plan_sha256", "arms", "billing_totals_nusd")}))
            return 0 if all(row["billing"] in TERMINAL_BILLING for row in rows) else 2
        report = run_published(directory, target, ledger, spec, sources, billing_wait=args.billing_wait)
    print(json.dumps(report))
    return 0 if report["observed"] == report["assigned"] and not report["deepgram_held_nusd"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
