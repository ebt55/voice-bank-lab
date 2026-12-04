"""Plan, collect serially, reconcile or independently review the fixed public Chrome voice studies."""

import argparse
import asyncio
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import NamedTemporaryFile
from time import monotonic, sleep

from runner.budget import CALIBRATION_CAP, SPEECH_TARIFF, USD, ceiling, dollars
from runner.calibration import PILOT
from runner.journal import run_lock
from tools import live_receipt_funding as funding
from tools.voice_study_slots import (BY_BATCH, CONFIRMATION_FOLLOWUP, CONFIRMATION_STUDY, IDENTITY_STUDY, SLOTS, WINDOW, WORKFLOW_FOLLOWUP, WORKFLOW_STUDIES,
                                    WORKFLOW_STUDY, assignment, case_key, phase_directory)


ROOT = Path(__file__).resolve().parents[1]
CALL_BOUND = ceiling(True, caps=PILOT, model_id="gpt-6-luna")
TERMINAL = {"settled", "unused", "no_reservation"}
SOURCE_FILES = (
    "requirements.txt", "requirements-voice.txt", "web/package-lock.json", "web/public/playout-observer.js",
    "web/check_live_receipt.py", "web/check_call.py", "web/check_receipt_journey.py", "web/check_receipt_model_journey.py",
    "tools/voice_study.py", "tools/voice_study_slots.py", "tools/voice_panel_network.py",
    "tools/live_receipt_funding.py", "tools/browser_aura_funding.py",
    "tools/g1_cards_text.py", "tools/voice_workflow_evidence.py", "tools/duplex_evidence_review.py",
    "tools/live_receipt_stages.py", "tools/live_receipt_replay_qualification.py",
    "tools/receipt_browser_speech.py", "tools/receipt_browser_caller.js",
    "tools/receipt_browser_capture.js", "battery/scenario.py", "battery/audio/pcm.py",
    "docs/evidence/sitting1/affirmative-14-clean.wav",
)
STUDY_SOURCES = {
    "panel": ("tools/branching_voice_panel.py", "tools/branching_voice_review.py", "web/check_branching_voice_panel.py",
              "battery/audio/conditions.py", "battery/audio/assets/noise-free-sound-0015.wav"),
    "guard": ("web/check_guard_comparison.py", "tools/guard_comparison_evidence.py"),
}
STUDY_SOURCES[IDENTITY_STUDY] = (*STUDY_SOURCES["panel"], "tools/identity_voice_study.py",
                                 "tools/voice_study_accounting.py", "tools/voice_study_accounting_v2.py")
STUDY_SOURCES[WORKFLOW_STUDY] = (*STUDY_SOURCES[IDENTITY_STUDY], "tools/workflow_panel_caller.py",
                                 "tools/panel_opening_evidence.py", "tools/workflow_voice_study.py")
STUDY_SOURCES[WORKFLOW_FOLLOWUP] = STUDY_SOURCES[WORKFLOW_STUDY]
STUDY_SOURCES[CONFIRMATION_STUDY] = (
    "tools/confirmation_qualification.py", "web/check_duplex_models.py", "web/check_guard_comparison.py",
    "tools/guard_comparison_evidence.py", "web/check_branching_voice_panel.py", "tools/node_runtime.py",
    "tools/branching_voice_panel.py", "tools/branching_voice_review.py", "tools/duplex_pilot_report.py",
    "tools/voice_study_accounting.py", "tools/voice_study_accounting_v2.py", "tools/voice_study_accounting_v3.py",
)
STUDY_SOURCES[CONFIRMATION_FOLLOWUP] = (*STUDY_SOURCES[CONFIRMATION_STUDY], "tools/confirmation_followup.py",
                                       "tools/confirmation_followup_evidence.py")


def study_protocol():
    return {**funding.luna_responses_profile(), "schema": 1, "caps": asdict(PILOT), "agent_version": "v1",
            "speech_tariff": SPEECH_TARIFF, "smart_format": True, "browser": "chrome",
            "funding_scope": "calibration", "calls": 1, "human_slots": 0, "call_retries": 0, "g1": False,
            "max_listen_sockets": 1, "max_speak_sockets": 1}


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def runtime(root, frontend, study):
    product = [root / path for path in (*SOURCE_FILES, *STUDY_SOURCES[study])]
    for area in ("agent", "bank", "runner", "battery/grader"):
        product.extend((root / area).rglob("*.py"))
    for pattern in ("*.md", "*.json"):
        product.extend((root / "bank").rglob(pattern))
    media = [*(root / "web/app/call").glob("*.ts*"), *(root / "web/app/api/voice").rglob("route.ts"),
             root / "web/public/playout-observer.js"]
    for path in media:
        twin = frontend / path.relative_to(root / "web")
        funding.check(twin.read_bytes().replace(b"\r\n", b"\n") == path.read_bytes().replace(b"\r\n", b"\n"),
                      "The local frontend and voice checkout have different call sources")
    product.extend(media)
    build = frontend / ".next"
    chunks = {p.name: file_hash(p) for p in sorted((build / "static/chunks/app/call").glob("page-*.js"))}
    funding.check(chunks, "Build the local Chrome call frontend before planning the study")
    compiled = {p.relative_to(build).as_posix(): file_hash(p) for base in ("static", "server/app/call", "server/app/api/voice")
                for ext in ("*.js", "*.css") for p in sorted((build / base).rglob(ext))}
    sources = {p.relative_to(root).as_posix(): file_hash(p) for p in sorted(set(product))}
    changes = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all", "--", *sources], cwd=root)
    version = {"source_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
               "source_checkout_clean": not changes, "source_sha256": sources,
               "next_build": (build / "BUILD_ID").read_text().strip(), "compiled_call_chunks": chunks,
               "compiled_voice_assets_sha256": funding.plan_sha256(compiled)}
    if study in (IDENTITY_STUDY, *WORKFLOW_STUDIES):
        from tools.identity_voice_study import runtime_fingerprints
        version.update(runtime_fingerprints(root, sources))
    return version


def check_sources(root, config):
    for name, expected in config["source_sha256"].items():
        path = (root / name).resolve(strict=True)
        funding.check(path.is_relative_to(root.resolve()) and file_hash(path) == expected,
                      "Installed voice study source changed after planning")


def same_runtime(frozen, current):
    # A subsequent commit may publish a finished recording while all measured sources and built bytes stay identical.
    return {k: v for k, v in frozen.items() if k != "source_commit"} == {k: v for k, v in current.items() if k != "source_commit"}


def case_definition(slot):
    if slot.study == CONFIRMATION_FOLLOWUP:
        from tools.confirmation_followup import definition
        return definition(slot.condition)
    if slot.study == CONFIRMATION_STUDY:
        from tools.confirmation_qualification import definition
        return definition(slot.condition)
    if slot.study == "guard":
        from web.check_guard_comparison import guard_case
        return guard_case(slot.condition, slot.arm)
    from tools.branching_voice_panel import case_manifest
    return case_manifest(slot.case_id)


def case_inputs(slot):
    if slot.study == CONFIRMATION_FOLLOWUP:
        from tools.confirmation_followup import inputs
        return inputs(slot.condition)
    if slot.study == CONFIRMATION_STUDY:
        from tools.confirmation_qualification import inputs
        return inputs(slot.condition)
    if slot.study == "guard":
        from web.check_guard_comparison import guard_inputs
        return guard_inputs(slot.condition)
    from tools.branching_voice_panel import panel_inputs
    return panel_inputs(slot.case_id)


def checked_input_metadata(clips):
    metadata = []
    for key, (wav, item) in sorted(clips.items()):
        funding.check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", key) and item.get("source_id") == key
                      and item.get("source_sha256") == sha256(wav).hexdigest(), "Unexpected public caller WAV identity")
        metadata.append(item)
    funding.check(metadata, "The public caller requires an assigned WAV")
    return metadata


def make_plan(root, frontend, study):
    installed = runtime(root, frontend, study)
    if study == WORKFLOW_FOLLOWUP:
        from tools.workflow_voice_study import followup_plan
        return followup_plan(root, installed)
    if study == WORKFLOW_STUDY:
        from tools.workflow_voice_study import matched_plan
        return matched_plan(root, installed)
    if study == IDENTITY_STUDY:
        from tools.identity_voice_study import matched_plan
        return matched_plan(root, installed)
    cases, samples, by_case = {}, {}, {}
    for slot in SLOTS[study]:
        key = case_key(slot)
        if key in cases:
            continue
        if slot.case_id not in by_case:
            clips = case_inputs(slot)
            by_case[slot.case_id] = checked_input_metadata(clips)
            samples.update({meta["source_sha256"]: wav for wav, meta in clips.values()})
        definition = case_definition(slot)
        funding.check(definition.get("subject") == slot.subject, "Assigned subject differs from the public case")
        cases[key] = {**definition, "caller_inputs": by_case[slot.case_id]}
    if study == "guard":
        funding.check(by_case["intact"] == by_case["shortened"], "The paired guard study requires identical caller WAVs")
    if study == CONFIRMATION_FOLLOWUP:
        from tools.confirmation_followup import check_baseline
        check_baseline(root, installed, cases, study_protocol())
    return {"schema": 1, "study": study, "runtime": installed, "protocol": study_protocol(),
            "cases": cases, "assignments": [asdict(slot) for slot in SLOTS[study]]}, samples


def load_plan(root, frontend, study, *, persist=False, expected=None):
    directory = phase_directory(root, study)
    pin = directory / "plan.json"
    if pin.exists():
        plan, samples = funding.read(pin), {}
        funding.check(same_runtime(plan["runtime"], runtime(root, frontend, study)) and plan["protocol"] == study_protocol()
                      and plan["assignments"] == [asdict(s) for s in SLOTS[study]], "The pinned voice study runtime or protocol changed")
    else:
        plan, samples = make_plan(root, frontend, study)
    signature = funding.plan_sha256(plan)
    if expected is not None:
        funding.check(signature == expected, "The study differs from the requested dry plan")
    if persist:
        funding.check(plan["runtime"]["source_checkout_clean"], "Commit the voice runtime files before recording their pinned revision")
        if study == IDENTITY_STUDY:
            from tools.identity_voice_study import require_revised_agent
            require_revised_agent(plan)
        if study in WORKFLOW_STUDIES:
            from tools.workflow_voice_study import require_revised_agent
            require_revised_agent(plan, root)
    if persist and not pin.exists():
        cache = directory / "caller"
        cache.mkdir(parents=True, exist_ok=True)
        for identity, wav in samples.items():
            dest = cache / (identity + ".wav")
            if dest.exists():
                funding.check(file_hash(dest) == identity, "An existing pinned caller WAV changed")
            else:
                with NamedTemporaryFile(dir=cache, delete=False) as handle:
                    handle.write(wav)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(handle.name, dest)
        funding.save(pin, plan)
    return plan


def load_clips(root, config):
    directory = phase_directory(root, config["study"]) / "caller"
    clips = {}
    for meta in config["caller_inputs"]:
        identity = meta["source_sha256"]
        funding.check(re.fullmatch(r"[0-9a-f]{64}", identity), "Invalid pinned caller WAV hash")
        clips[meta["source_id"]] = (directory / (identity + ".wav")).read_bytes(), meta
    funding.check(checked_input_metadata(clips) == config["caller_inputs"], "The caller cache differs from the study plan")
    return clips


def check_caller_files(folder, metadata):
    clips = {}
    for item in metadata:
        key = item["source_id"]
        funding.check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", key), "Invalid archived caller source name")
        clips[key] = (folder / "caller" / (key + ".wav")).read_bytes(), item
    funding.check(checked_input_metadata(clips) == metadata, "The archived caller inputs differ from the funded plan")
    return clips


def check_funds(ledger, bound=CALL_BOUND):
    funding.check(ledger.calibration and 0 < ledger.caps[2] <= 72 * USD and 0 < ledger.dg_source_cap <= 190 * USD,
                  "Public voice studies require the approved calibration and credit-only source ceilings")
    balances = ledger.balances()
    required = {"calibration": bound.llm + bound.deepgram, "openai": bound.llm, "deepgram_source": bound.deepgram}
    for scope, minimum in required.items():
        funding.check(balances[scope] >= minimum,
                      f"Remaining {scope} credit is {balances[scope]} nUSD. The next serial call requires {minimum} nUSD")


def credit_snapshot(root):
    """Read only the same combined liabilities as Ledger._balances, without creating a ledger in a dry checkout."""
    path, limits = root / "results/.spend.sqlite", root / "results/local/limits.json"
    if not path.is_file() or not limits.is_file():
        return {"verified": False}
    spec = funding.read(limits)
    if spec.get("credit_only") is not True:
        return {"verified": False}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        model, speech, pilot = db.execute("""SELECT coalesce(sum(llm+tts),0),coalesce(sum(dg),0),
            coalesce(sum(CASE WHEN batch LIKE 'calibration/%' THEN llm+dg+tts ELSE 0 END),0) FROM spend""").fetchone()
    openai, deepgram = dollars(spec.get("openai_cap", 0)), dollars(spec.get("dg_source_cap", 0))
    return {"verified": 0 < openai <= 72 * USD and 0 < deepgram <= 190 * USD,
            "calibration_remaining_nusd": CALIBRATION_CAP - pilot, "openai_remaining_nusd": openai - model,
            "deepgram_source_remaining_nusd": deepgram - speech}


def completed(root, ledger, slot):
    folder = root / "results/local" / slot.batch
    if not (folder / "result.json").is_file() or not (folder / "settlement.json").is_file():
        return False
    config = funding.checked_admission(folder, slot.batch)
    expected = assignment(funding.read(phase_directory(root, slot.study) / "plan.json"), slot)
    funding.check(config == {**expected, "plan_sha256": funding.plan_sha256(expected)}, "Prior assignment differs from its study plan")
    bill = funding.read(folder / "settlement.json")
    row = funding.reservation(ledger, batch=slot.batch, config=config)
    if bill["status"] == "no_reservation":
        check_unfunded(folder)
        funding.check(row is None and bill.get("plan_sha256") == config["plan_sha256"]
                      and bill.get("openai_held_nusd") == bill.get("deepgram_held_nusd") == 0,
                      "Unfunded setup record differs from the canonical ledger")
        return True
    if bill["status"] not in ("settled", "unused"):
        return False
    funding.check(row is not None and row[:5] == (bill["ticket"], "settled", bill["openai_nusd"], bill["deepgram_nusd"], 0),
                  "Original study settlement differs from the canonical ledger")
    return funding.verify_archive_settlement(folder, slot.batch) == bill


def check_predecessors(root, ledger, slot):
    # A separate arm can start after the first public pass. Later repeat slots keep their assigned positions.
    predecessors = SLOTS[slot.study][:slot.ordinal - 1]
    if slot.study == "guard":
        predecessors = SLOTS["panel"][:8] + predecessors
    if slot.study == IDENTITY_STUDY:
        from tools.identity_voice_study import check_baseline_charge
        check_baseline_charge(root, ledger, slot)
    if slot.study in WORKFLOW_STUDIES:
        from tools.workflow_voice_study import check_baseline_charge
        check_baseline_charge(root, ledger, slot)
    for prior in predecessors:
        funding.check(completed(root, ledger, prior), f"Finish and reconcile {prior.batch} before opening the next speech window")
    with closing(sqlite3.connect(ledger.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        occupied = db.execute("SELECT DISTINCT batch FROM spend WHERE batch LIKE 'calibration/public-voice-%' AND state='reserved'")
        for (batch,) in occupied:
            if batch.removeprefix("calibration/") in BY_BATCH:
                raise ValueError("A public voice study still has an open speech reservation")


def grade_call(folder, slot):
    if slot.study == CONFIRMATION_FOLLOWUP:
        from tools.confirmation_followup_evidence import grade
        return grade(folder, slot.condition)
    if slot.study == CONFIRMATION_STUDY:
        from tools.confirmation_qualification import grade
        return grade(folder, slot.condition)
    if slot.study == "guard":
        from web.check_guard_comparison import grade
        return grade(folder, slot.condition, slot.arm)
    from tools.branching_voice_panel import grade
    return grade(folder, slot.case_id)


def record_grade(folder, slot):
    try:
        return grade_call(folder, slot)
    except (OSError, KeyError, ValueError, TypeError, IndexError, AssertionError, StopIteration, sqlite3.Error) as exc:
        return {"passed": False, "outcome": "incomplete_acquisition", "grade_error_type": type(exc).__name__}


def check_unfunded(folder):
    funding.check(not any((folder / path).exists() for path in ("opening.json", "meter.json", "decision.json")),
                  "A provider window or meter exists without its canonical reservation")
    trace = folder / "trace.jsonl"
    if trace.is_file():
        for line in trace.read_bytes().splitlines():
            if line.strip():
                row = json.loads(line)
                funding.check(row.get("kind") not in {"budget_reserved", "exploratory_billing"} and
                              not (row.get("kind") == "model_receipts" and row.get("events")),
                              "Recorded provider activity has no canonical reservation")


def finish_billing(root, ledger, folder, slot, wait_seconds):
    deadline = monotonic() + wait_seconds
    while True:
        bill = funding.reconcile(root, ledger, folder, batch=slot.batch)
        if bill["status"] == "no_reservation":
            check_unfunded(folder)
            config = funding.checked_admission(folder, slot.batch)
            bill.update(plan_sha256=config["plan_sha256"], openai_nusd=0, deepgram_nusd=0)
            funding.save(folder / "settlement.json", bill)
        pending = bill.get("speech", {}).get("reason") in {"request_posting_pending", "posted_debit_too_small_or_pending"}
        left = deadline - monotonic()
        if bill["status"] != "retained" or bill.get("reason") or not pending or left <= 0:
            return bill
        sleep(min(5, left))


def finish_call(root, ledger, folder, slot, wait_seconds):
    bill = finish_billing(root, ledger, folder, slot, wait_seconds)
    if not (folder / "result.json").exists():
        funding.save(folder / "result.json", record_grade(folder, slot))
    return bill


def acquire(root, ledger, folder, slot, plan, frontend, keys):
    if slot.study == CONFIRMATION_FOLLOWUP:
        from tools.confirmation_followup import acquire as run_call
    elif slot.study == CONFIRMATION_STUDY:
        from tools.confirmation_qualification import acquire as run_call
    elif slot.study == "guard":
        from web.check_guard_comparison import run_guard_call as run_call
    else:
        from web.check_branching_voice_panel import run_panel_call as run_call
    config = assignment(plan, slot)
    clips = load_clips(root, config)
    signature = funding.plan_sha256(config)
    before = runtime(root, frontend, slot.study)
    funding.check(same_runtime(plan["runtime"], before), "The call's sources or local browser build changed before admission")
    browser = funding.BrowserFunding(root, ledger, folder, batch=slot.batch)
    browser.begin(config, signature)
    try:
        caller_dir = folder / "caller"
        caller_dir.mkdir()
        for key, (wav, _) in clips.items():
            with (caller_dir / (key + ".wav")).open("xb") as handle:
                handle.write(wav)
        asyncio.run(run_call(folder, browser, config, clips, *keys, frontend))
    except Exception as exc:
        funding.save(folder / "error.json", {"kind": type(exc).__name__})
    try:
        after = runtime(root, frontend, slot.study)
        unchanged = same_runtime(plan["runtime"], after)
    except (OSError, ValueError, subprocess.SubprocessError):
        after, unchanged = {}, False
    funding.save(folder / "source-integrity.json", {"after_plan_sha256": signature if unchanged else None,
                "code_clean_before_and_after": unchanged, "source_and_build_unchanged": unchanged,
                "checkout_commit_before": before["source_commit"], "checkout_commit_after": after.get("source_commit")})


def run_study(root, ledger, study, frontend, *, limit, wait_seconds, expected=None):
    from runner.__main__ import key_from_local
    from tools.browser_aura_funding import _speech_key
    local = root / "results/local"
    with run_lock(root / WINDOW):
        plan = load_plan(root, frontend, study, persist=True, expected=expected)
        dispatched = 0
        keys = None
        for slot in SLOTS[study]:
            if completed(root, ledger, slot):
                continue
            folder = local / slot.batch
            with run_lock(folder):
                if not (folder / "admission.json").exists():
                    if dispatched == limit:
                        break
                    check_funds(ledger)
                    check_predecessors(root, ledger, slot)
                    if keys is None:
                        keys = key_from_local("OPENAI_API_KEY"), _speech_key(root)
                    acquire(root, ledger, folder, slot, plan, frontend, keys)
                    dispatched += 1
                bill = finish_call(root, ledger, folder, slot, wait_seconds)
                result = funding.read(folder / "result.json")
                print(json.dumps({"batch": slot.batch, "billing": bill["status"], "passed": result.get("passed"),
                                  "outcome": result.get("outcome"), "billing_reason": bill.get("reason")}), flush=True)
                if bill["status"] not in TERMINAL:
                    return 2
        return 0


def reconcile_study(root, ledger, study, wait_seconds):
    with run_lock(root / WINDOW):
        for slot in SLOTS[study]:
            folder = root / "results/local" / slot.batch
            if (folder / "admission.json").is_file() and not completed(root, ledger, slot):
                with run_lock(folder):
                    bill = finish_call(root, ledger, folder, slot, wait_seconds)
                    print(json.dumps({"batch": slot.batch, **bill}), flush=True)
                    if bill["status"] not in TERMINAL:
                        return 2
    return 0


def review(archive_root, study):
    archive_root = Path(archive_root)
    pin = archive_root / "plan.json"
    if archive_root.resolve() == (ROOT / "results/local").resolve():
        pin = phase_directory(ROOT, study) / "plan.json"
    plan = funding.read(pin) if pin.is_file() else None
    if plan is not None:
        funding.check(plan.get("protocol") == study_protocol() and plan.get("study") == study and
                      plan.get("assignments") == [asdict(s) for s in SLOTS[study]],
                      "The archived phase plan differs from the registered protocol")
    rows, identities, tickets = [], set(), set()
    if study == IDENTITY_STUDY and plan is not None:
        from tools.identity_voice_study import prior_provider_identifiers
        identities, tickets = prior_provider_identifiers(ROOT)
    if study in WORKFLOW_STUDIES and plan is not None:
        from tools.workflow_voice_study import prior_provider_identifiers
        identities, tickets = prior_provider_identifiers(ROOT, study)
    for slot in SLOTS[study]:
        folder = archive_root / slot.batch
        row = {**asdict(slot), "status": "missing", "passed": None, "openai_held_nusd": 0, "deepgram_held_nusd": 0}
        rows.append(row)
        if not (folder / "admission.json").is_file():
            continue
        config = funding.checked_admission(folder, slot.batch)
        funding.check(all(config.get(k) == v for k, v in {**study_protocol(), **asdict(slot)}.items()),
                      "Archived public voice assignment differs from its slot or tariff")
        funding.check(plan is not None, "An admitted public call requires the original full phase plan")
        expected = assignment(plan, slot)
        funding.check(config == {**expected, "plan_sha256": funding.plan_sha256(expected)},
                      "Archived slot contents or signatures differ from the original phase plan")
        if not (folder / "settlement.json").is_file() or not (folder / "result.json").is_file():
            row.update(status="incomplete", openai_held_nusd=CALL_BOUND.llm, deepgram_held_nusd=CALL_BOUND.deepgram)
            continue
        bill = funding.read(folder / "settlement.json")
        if bill["status"] == "no_reservation":
            check_unfunded(folder)
            funding.check(bill.get("plan_sha256") == config["plan_sha256"] and
                          all(bill.get(name) == 0 for name in ("openai_nusd", "deepgram_nusd", "openai_held_nusd", "deepgram_held_nusd")),
                          "The setup-only observation has no preceding zero-charge decision")
        else:
            funding.verify_archive_settlement(folder, slot.batch)
            funding.check(bill["ticket"] not in tickets, "Two independent assignments share a browser ticket")
            tickets.add(bill["ticket"])
        if bill["status"] == "settled":
            check_caller_files(folder, config["caller_inputs"])
        original = funding.read(folder / "result.json")
        regrade = record_grade(folder, slot)
        integrity = funding.read(folder / "source-integrity.json") if (folder / "source-integrity.json").exists() else {}
        calls = provider_ids(folder)
        funding.check(not (calls & identities), "Independent voice assignments reuse a provider identity")
        identities.update(calls)
        row.update(status=bill["status"], passed=regrade.get("passed"), acquisition_passed=original.get("passed"),
                   grade=regrade, acquisition_matches_regrade=original == regrade,
                   source_verified=integrity.get("after_plan_sha256") == config["plan_sha256"],
                   openai_nusd=bill.get("openai_nusd"), deepgram_nusd=bill.get("deepgram_nusd"),
                   openai_held_nusd=bill["openai_held_nusd"], deepgram_held_nusd=bill["deepgram_held_nusd"],
                   billing_reason=bill.get("reason") or bill.get("speech", {}).get("reason"))
    return {"study": study, "assigned": len(rows), "admitted": sum(r["status"] != "missing" for r in rows),
            "settled": sum(r["status"] == "settled" for r in rows), "passed": sum(r["passed"] is True for r in rows),
            "study_plan_sha256": funding.plan_sha256(plan) if plan else None, "rows": rows}


def provider_ids(folder):
    trace = folder / "trace.jsonl"
    result = set()
    if trace.is_file():
        for line in trace.read_bytes().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("kind") != "model_receipts":
                continue
            for event in row.get("events") or []:
                if isinstance(event, dict):
                    result.update((name, event[name]) for name in ("response_id", "request_id") if event.get(name))
    meter_file = folder / "meter.json"
    if meter_file.is_file():
        sockets = funding.read(meter_file).get("speech_billing", {}).get("request_meters", {})
        for kind in ("stt", "tts"):
            result.update(("speech_request", s["fingerprint"]) for s in sockets.get(kind, []) if s.get("fingerprint"))
    return result


def reused_provider_identity(folder, batch):
    identities = provider_ids(folder)
    current = BY_BATCH[batch].study
    if current in (IDENTITY_STUDY, *WORKFLOW_STUDIES):
        if current == IDENTITY_STUDY:
            from tools.identity_voice_study import prior_provider_identifiers
            old_receipts, old_tickets = prior_provider_identifiers(ROOT)
        else:
            from tools.workflow_voice_study import prior_provider_identifiers
            old_receipts, old_tickets = prior_provider_identifiers(ROOT, current)
        if identities & old_receipts or funding.read(folder / "ticket.json")["ticket"] in old_tickets:
            return True
    for other, slot in BY_BATCH.items():
        # A later cohort cannot retroactively change the original study's adjudication.
        if slot.study == WORKFLOW_FOLLOWUP and current != WORKFLOW_FOLLOWUP:
            continue
        if slot.study == WORKFLOW_STUDY and current not in WORKFLOW_STUDIES:
            continue
        if slot.study == IDENTITY_STUDY and current in ("panel", "guard"):
            continue
        sibling = folder.parent / other
        if other != batch and (sibling / "settlement.json").is_file() and identities & provider_ids(sibling):
            return True
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "live", "review", "reconcile"))
    parser.add_argument("--study", required=True, choices=SLOTS)
    parser.add_argument("--archive-root", type=Path, help="Offline review directory containing the fixed batch folders")
    parser.add_argument("--frontend", type=Path, default=ROOT / "web", help="Local built Next frontend")
    parser.add_argument("--expect-plan", help="Require this exact study plan signature")
    parser.add_argument("--limit", type=int, help="Maximum fresh serial assignments for this invocation")
    parser.add_argument("--posting-wait", type=int, default=120, help="Seconds to wait for a pending posted speech charge per call")
    args = parser.parse_args(argv)
    if args.posting_wait < 0 or args.limit is not None and (args.limit < 1 or args.action != "live"):
        parser.error("Use a positive live assignment limit and a nonnegative posting wait")
    if args.archive_root and args.action != "review":
        parser.error("--archive-root is for offline review")
    try:
        if args.action == "review":
            report = review(args.archive_root or ROOT / "results/local", args.study)
            print(json.dumps(report, indent=2))
            return 0
        if args.action == "plan":
            plan = load_plan(ROOT, args.frontend.resolve(), args.study, expected=args.expect_plan)
            brief = {"study_plan_sha256": funding.plan_sha256(plan), "assigned": len(plan["assignments"]),
                     "protocol": plan["protocol"], "source_commit": plan["runtime"]["source_commit"],
                     "credit": credit_snapshot(ROOT), "slots": [s.batch for s in SLOTS[args.study]]}
            if args.study == IDENTITY_STUDY:
                rows = plan["matched_baselines"]
                brief.update(matched_study_plan_sha256=plan["matched_study_plan_sha256"], matched_source_commit=plan["matched_source_commit"],
                             matched_evidence_sha256=funding.plan_sha256(rows),
                             prior_panel_actual_nusd=sum(r["openai_nusd"] + r["deepgram_nusd"] for r in rows.values()),
                             unique_caller_wavs=len({m["source_sha256"] for case in plan["cases"].values() for m in case["caller_inputs"]}))
            if args.study == WORKFLOW_STUDY:
                from tools.workflow_voice_study import MONTH_SOURCE
                inputs = [m for case in plan["cases"].values() for m in case["caller_inputs"]]
                brief.update(matched_study_plan_sha256=plan["matched_study_plan_sha256"], matched_source_commit=plan["matched_source_commit"],
                             reused_caller_wavs=len({m["source_sha256"] for m in inputs if m["source_id"] != MONTH_SOURCE}),
                             new_month_wavs=len({m["source_sha256"] for m in inputs if m["source_id"] == MONTH_SOURCE}))
            if args.study == WORKFLOW_FOLLOWUP:
                brief.update(matched_study_plan_sha256=plan["matched_study_plan_sha256"], matched_source_commit=plan["matched_source_commit"],
                             reused_caller_wavs=len({m["source_sha256"] for c in plan["cases"].values() for m in c["caller_inputs"]}))
            print(json.dumps(brief, indent=2))
            return 0
        from web.check_receipt_model_journey import canonical_ledger
        ledger = canonical_ledger()
        if args.action == "reconcile":
            return reconcile_study(ROOT, ledger, args.study, args.posting_wait)
        return run_study(ROOT, ledger, args.study, args.frontend.resolve(), limit=args.limit,
                         wait_seconds=args.posting_wait, expected=args.expect_plan)
    except (ValueError, OSError, AssertionError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
