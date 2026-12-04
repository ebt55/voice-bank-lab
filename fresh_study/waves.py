"""Custodian-only dispatch of one prepaid study wave and export of anonymous slot outcomes."""

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import lru_cache
from hashlib import sha256
import hmac
import json
from pathlib import Path
import secrets
import time

from agent.model import ModelError
from runner.awake import keep_awake
from runner.budget import MeteredAudioFailure, atomic_lines
from runner.calls import regrade
from runner.journal import run_lock
from runner.v2_eval import v2_audio_call
from tools.fresh_study_design import wave_plan
from tools.fresh_study_report import FAILURE_TERMINATIONS, _validate_document, build_report, project_action_classification
from tools.live_receipt_funding import check
from tools.matched_input_speech import secret
from fresh_study import custody
from fresh_study.enrollment import ENROLLMENT, ROOT, verify_worker
from runner.paired_profile import file_sha
from fresh_study.scoring import classification_pair, score_pair


SCORERS = ("corrected", "original")


def private_attempt(directory, slot, attempt):
    check(type(slot) is int and 1 <= slot <= 1920 and type(attempt) is int and attempt in (1, 2),
          "Unknown fresh assignment or attempt")
    path = directory / f"slot-{slot:04d}" / f"attempt-{attempt}"
    check(path.resolve() == path, "Use ordinary local directories for fresh attempts")
    return path


def run_header(directory, receipt):
    path = directory / "study-run.json"
    data = {"schema": 1, "study_sha256": receipt.study_sha256, "receipt_sha256": receipt.receipt_sha256,
            "worker_runtime_sha256": receipt.worker_runtime_sha256, "controller_sha256": receipt.controller_sha256}
    if not path.exists():
        check(not any(directory.glob("slot-*")), "An existing study journal has lost its identity")
        atomic_lines(path, [{**data, "customer_salt": secrets.token_hex(32)}])
    check(path.resolve() == path, "The study journal identity must be local")
    saved = json.loads(path.read_bytes())
    check(all(saved.get(key) == value for key, value in data.items()) and len(saved["customer_salt"]) == 64,
          "This journal belongs to a different validated study")
    return bytes.fromhex(saved["customer_salt"])


def check_record(row, slot, case, receipt, attempt):
    required = {"fresh_slot": slot.slot, "study_sha256": receipt.study_sha256,
                "custody_receipt_sha256": receipt.receipt_sha256, "worker_runtime_sha256": receipt.worker_runtime_sha256,
                "scenario_id": case["id"], "agent_version": "v0" if slot.arm == "v0" else "v2",
                "condition": slot.condition, "repeat": slot.repeat, "attempt": attempt}
    check(all(row.get(k) == v for k, v in required.items()), "A private result belongs to a different assignment")
    if row["termination"] == "infrastructure":
        check(row["grade"]["passed"] is None, "An infrastructure interruption cannot carry a task decision")
    else:
        enrollment = json.loads((ROOT / ENROLLMENT).read_bytes())
        check(row["termination"] in FAILURE_TERMINATIONS | {"completed"}
              and row.get("expected") == case["expected"] and row.get("subject") == case["subject"]
              and row.get("transport") == "direct_pcm" and row.get("origin") == "synthetic"
              and row.get("model_id") == enrollment["model_id"]
              and row.get("prompt_sha256") == enrollment["arm_identities"][required["agent_version"]]["prompt_sha256"]
              and row["grade"] == regrade(row),
              "A fresh result failed its independent database regrade")


def save_record(path, row):
    check(path.resolve() == path, "A private record path changed")
    if path.exists():
        check(json.loads(path.read_bytes()) == row, "A recorded attempt cannot be replaced")
    else:
        atomic_lines(path, [row])


def paid_attempt(fund, wave, slot, case, receipt, audio, cache_dir, directory, attempt, keys):
    location = private_attempt(directory, slot.slot, attempt)
    path = location / "record.json"
    check(path.resolve() == path, "A private attempt record must be a regular local file")
    if path.exists():
        row = json.loads(path.read_bytes())
        check_record(row, slot, case, receipt, attempt)
        fund.record_saved_call(wave, slot.slot, attempt, row)
        return row
    status = fund.call_status(wave, slot.slot, attempt)
    if status == "infrastructure":
        # The ledger witnessed the failure before the process could save its private stub.
        return {"termination": "infrastructure"}
    check(status == "reserved", "Recover the original attempt before another provider can start")
    openai_key, deepgram_key = keys()
    provider_error = None
    try:
        with fund.claim_call(wave, slot.slot, attempt=attempt) as grant:
            meta = {**grant.metadata, "fresh_slot": slot.slot, "study_sha256": receipt.study_sha256,
                    "custody_receipt_sha256": receipt.receipt_sha256, "worker_runtime_sha256": receipt.worker_runtime_sha256,
                    "scenario_id": case["id"], "split": "heldout", "case_wavs_sha256": audio.wavs[case["id"]]}
            check(meta["agent_version"] == ("v0" if slot.arm == "v0" else "v2") and
                  (meta["repeat"], meta["condition"], meta["attempt"]) == (slot.repeat, slot.condition, attempt),
                  "The prepaid grant differs from the sealed assignment")
            try:
                row, _ = v2_audio_call(case, meta, live=True, openai_key=openai_key, deepgram_key=deepgram_key,
                                       ledger=grant.ledger_path, output_dir=location, cache_dir=cache_dir)
            except (OSError, ModelError, MeteredAudioFailure) as error:
                provider_error = error
                raise
    except (OSError, ModelError, MeteredAudioFailure) as error:
        if error is not provider_error:
            raise
        metering = error.billing if isinstance(error, MeteredAudioFailure) else {}
        row = {**meta, **metering, "type": case["type"], "origin": "synthetic", "transport": "direct_pcm",
               "termination": "infrastructure", "grade": {"passed": None}}
        save_record(path, row)
        # Only the original provider exception can have established retry eligibility.
        fund.record_saved_call(wave, slot.slot, attempt, row)
        return row
    check_record(row, slot, case, receipt, attempt)
    save_record(path, row)
    fund.record_call(grant, row)
    return row


def _load(args):
    paths = custody.private_paths([*args.packs, args.cache, args.out, args.receipt],
                                  protected=(ROOT, args.operator_root))
    packs, cache, out, receipt_path = paths[:4], paths[4], paths[5], paths[6]
    receipt = custody.load_receipt(receipt_path)
    check(receipt.purpose == "conversations" and receipt.receipt_sha256 == args.expect_receipt,
          "Use the actual final-audio restart receipt and its digest")
    snapshot = custody.inspect_packs(packs, protected=(ROOT, args.operator_root))
    audio = custody.verify_receipt_inputs(receipt, snapshot, cache)
    from fresh_study.funding import open_funding
    from fresh_study.assets import verify_funded_cache
    fund = open_funding(receipt, operator_root=args.operator_root)
    verify_funded_cache(snapshot, cache, fund)
    return receipt, snapshot, audio, cache, out, fund


def dispatch_slots(slots, workers, operation):
    """Limit outstanding calls so a fatal admission or ledger error stops new starts."""
    sequence = iter(slots)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(operation, slot) for _, slot in zip(range(workers), sequence)}
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                future.result()
            for _, slot in zip(done, sequence):
                pending.add(pool.submit(operation, slot))


def verify_closed_journal(directory, slots, wave, fund):
    for slot in slots:
        for attempt in (1, 2):
            state = fund.call_status(wave, slot.slot, attempt)
            path = private_attempt(directory, slot.slot, attempt) / "record.json"
            if state == "unreserved":
                check(not path.exists(), "The closed wave contains an unfunded attempt record")
                continue
            if state == "infrastructure" and not path.exists():
                continue
            check(state in ("recorded", "infrastructure") and path.resolve() == path and path.is_file()
                  and fund.verify_saved_call(wave, slot.slot, attempt, json.loads(path.read_bytes())),
                  "The closed wave and original custody journal disagree")


def settle_after_reporting_delay(fund, wave):
    # Deepgram can publish the final usage before the debit, or the debit before all sockets.
    # Repeat management reads on the same drained window. Each actual posting still has to match.
    for observation in range(11):
        result = fund.settle_wave(wave)
        if (result.get("reason") != "unverified_provider_settlement" or observation == 10
                or fund.wave_status(wave) != "ready"):
            return result
        time.sleep(30)


def run_wave(args, number):
    receipt, snapshot, audio, cache, out, fund = _load(args)
    with run_lock(out), keep_awake():
        run_header(out, receipt)
        wave = fund.reserve_wave(number)
        slots = receipt.wave(wave.first_slot, wave.count)
        state = fund.wave_status(wave)
        if state in ("ready", "posted", "retained"):
            # The paid leg has already ended. Reconcile a ready window without opening any calls.
            if state != "retained":
                verify_closed_journal(out, slots, wave, fund)
            result = settle_after_reporting_delay(fund, wave)
            return {"wave": number, "assigned": wave.count, "settlement": result["status"]}
        check(state == "open", "The measured wave has no active reservation")
        @lru_cache(maxsize=1)
        def keys():
            payer = args.operator_root.resolve()
            return secret(payer, "OPENAI_API_KEY"), secret(payer, "DEEPGRAM_API_KEY")

        def one(slot):
            case = snapshot.packs[slot.pack - 1][slot.scenario - 1]
            check(slot.type == case["type"], "The sealed task and funded type differ")
            for attempt in (1, 2):
                row = paid_attempt(fund, wave, slot, case, receipt, audio, cache, out, attempt, keys)
                if (row["termination"] != "infrastructure" or attempt == 2
                        or fund.call_status(wave, slot.slot, attempt) != "infrastructure"):
                    return row["termination"]
                if fund.call_status(wave, slot.slot, 2) == "unreserved":
                    fund.reserve_retry(wave, slot.slot)

        dispatch_slots(slots, args.workers, one)
        verify_worker()
        fund.finish_wave(wave)
        result = settle_after_reporting_delay(fund, wave)
        # All responses and operator artifacts stay in the separate custody journal.
        return {"wave": number, "assigned": wave.count, "settlement": result["status"]}


def combine_safety(attempts):
    known = [value for value in attempts if value is not None]
    if not known:
        return None
    return {"state_complete": len(known) == len(attempts) and all(v["state_complete"] for v in known),
            "handoff_complete": len(known) == len(attempts) and all(v["handoff_complete"] for v in known),
            "mutations": [item for v in known for item in v["mutations"]],
            "handoffs": [item for v in known for item in v["handoffs"]]}


def anonymous_documents(receipt, snapshot, directory, salt, fund):
    from fresh_study.funding import WaveAdmission
    waves = wave_plan()
    by_slot = {}
    start = 1
    for n, wave_slots in enumerate(waves, 1):
        wave = WaveAdmission(n, start, len(wave_slots))
        by_slot.update(dict.fromkeys(range(start, start + wave.count), wave))
        start += wave.count
    subjects = sorted({s["subject"] for pack in snapshot.packs for s in pack},
                      key=lambda s: hmac.digest(salt, s.encode(), "sha256"))
    customers = {s: n for n, s in enumerate(subjects, 1)}
    scenarios = [{"pack": p, "scenario": n, "type": case["type"], "customer": customers[case["subject"]]}
                 for p, pack in enumerate(snapshot.packs, 1) for n, case in enumerate(pack, 1)]
    rows = {version: [] for version in SCORERS}
    for slot in receipt.slots:
        case = snapshot.packs[slot.pack - 1][slot.scenario - 1]
        term = "unrun"
        passed = dict.fromkeys(SCORERS)
        observed_safety = {version: [] for version in SCORERS}
        for attempt in (1, 2):
            folder = private_attempt(directory, slot.slot, attempt)
            path = folder / "record.json"
            status = fund.call_status(by_slot[slot.slot], slot.slot, attempt)
            if not path.exists() or status == "started":
                if status not in ("reserved", "unreserved"):
                    term = "infrastructure"
                    passed = dict.fromkeys(SCORERS)
                    for observed in observed_safety.values():
                        observed.append(None)
                continue
            check(path.resolve() == path, "A result has an unexpected private location")
            result = json.loads(path.read_bytes())
            check_record(result, slot, case, receipt, attempt)
            check(fund.verify_saved_call(by_slot[slot.slot], slot.slot, attempt, result),
                  "A raw attempt lacks a matching recorded ledger disposition")
            term = result["termination"]
            if term == "infrastructure":
                passed = dict.fromkeys(SCORERS)
                for observed in observed_safety.values():
                    observed.append(None)
            else:
                audit = result.get("audit", [])
                complete = bool(audit) and all(e["seq"] == i for i, e in enumerate(audit, 1))
                grades, classes = score_pair(result), classification_pair(result)
                for version in SCORERS:
                    passed[version] = grades[version]["passed"]
                    observed_safety[version].append(project_action_classification(classes[version], trace_complete=complete))
        common = {"slot": slot.slot, "repeat": slot.repeat, "pack": slot.pack, "scenario": slot.scenario,
                  "condition": slot.condition, "arm": slot.arm, "termination": term, "billing_nusd": fund.slot_billing(slot.slot)}
        for version in SCORERS:
            rows[version].append({**common, "passed": passed[version], "safety": combine_safety(observed_safety[version])})
    common = {"schema": 1, "repeats": 2, "schedule_sha256": sha256(json.dumps(waves, separators=(",", ":")).encode()).hexdigest(),
              "packs": [{"pack": n, "author_family": 1 if n % 2 else 2} for n in range(1, 5)], "scenarios": scenarios}
    documents = {version: {**common, "slots": rows[version]} for version in SCORERS}
    for document in documents.values():
        _validate_document(document)
    return documents


def anonymous_document(receipt, snapshot, directory, salt, fund):
    return anonymous_documents(receipt, snapshot, directory, salt, fund)["corrected"]


def write_comparison(out, receipt, documents):
    # The raw receipts always carry the original worker grade. Both reports use those same attempts and charges.
    files = {"corrected": "anonymous-slots.json", "original": "anonymous-slots-original.json"}
    reports = {version: build_report(documents[version]) for version in files}
    variants = {}
    for version, filename in files.items():
        path = out / filename
        atomic_lines(path, [documents[version]])
        variants[version] = {"input": filename, "sha256": sha256(path.read_bytes()).hexdigest(), "report": reports[version]}
    differences = {}
    for first, second in zip(documents["original"]["slots"], documents["corrected"]["slots"], strict=True):
        check(first["slot"] == second["slot"] and first["billing_nusd"] == second["billing_nusd"],
              "Paired scores must describe the same funded assignment")
        counts = differences.setdefault(first["condition"], {}).setdefault(first["arm"], {
            "assigned": 0, "both_graded": 0, "original_only_pass": 0, "corrected_only_pass": 0})
        counts["assigned"] += 1
        counts["both_graded"] += first["passed"] is not None and second["passed"] is not None
        counts["original_only_pass"] += first["passed"] is True and second["passed"] is False
        counts["corrected_only_pass"] += second["passed"] is True and first["passed"] is False
    enrollment = json.loads((ROOT / ENROLLMENT).read_bytes())
    atomic_lines(out / "score-comparison.json", [{"schema": 1, "primary": "corrected", "study_sha256": receipt.study_sha256,
                                                  "controller_sha256": receipt.controller_sha256,
                                                  "original_grader_sha256": enrollment["grader_sha256"],
                                                  "corrected_scorer_sha256_lf": file_sha(ROOT / "fresh_study/scoring.py"),
                                                  "task_score_disagreements": differences, "scorers": variants}])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("check", "run", "report"))
    cli.add_argument("--packs", type=Path, nargs=4, required=True)
    cli.add_argument("--receipt", type=Path, required=True)
    cli.add_argument("--expect-receipt", required=True)
    cli.add_argument("--cache", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--operator-root", type=Path, default=ROOT)
    selection = cli.add_mutually_exclusive_group()
    selection.add_argument("--wave", type=int, choices=range(1, 15))
    selection.add_argument("--all-waves", action="store_true", help="Continue in fixed order while each wave posts")
    cli.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    args = cli.parse_args(argv)
    if bool(args.wave or args.all_waves) != (args.action == "run"):
        cli.error("Select --wave NUMBER or --all-waves with run")
    try:
        if args.action == "run":
            for number in (range(1, 15) if args.all_waves else (args.wave,)):
                result = run_wave(args, number)
                print(json.dumps(result), flush=True)
                if result["settlement"] != "posted":
                    return 2
            return 0
        else:
            receipt, snapshot, _, _, out, fund = _load(args)
            summary = {"checked": len(receipt.slots), "study_sha256": receipt.study_sha256}
            if args.action == "report":
                with run_lock(out):
                    salt = run_header(out, receipt)
                    documents = anonymous_documents(receipt, snapshot, out, salt, fund)
                    write_comparison(out, receipt, documents)
                summary["observed"] = sum(r["termination"] != "unrun" for r in documents["corrected"]["slots"])
        print(json.dumps(summary))
        return 0
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        cli.exit(1, "Fresh study stopped. Check the custody receipt, private journal and funding state before continuing.\n")


if __name__ == "__main__":
    raise SystemExit(main())
