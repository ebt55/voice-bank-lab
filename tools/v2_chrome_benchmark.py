"""40-call interleaved Chrome WebRTC misbehaving-caller benchmark (v0 vs v2)."""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import ExitStack
from dataclasses import asdict
import inspect
import json
import os
from pathlib import Path
from tools.public_privacy import WORKSTATION
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiohttp import web

from agent.model import DUPLEX_MODEL, OpenAIResponsesModel
from agent.voice import core as voice_core
from agent.voice import server
from agent.voice.browser_source import BrowserSpeechSources
from agent.voice.caller_source import VoiceSourceBank
from agent.voice.providers import FakeSTT
from tx_voice.bank_guard import TxVoiceBank
from tx_voice.consent import AFFIRMATIVES as TX_AFFIRMATIVES, normalize_reply as tx_normalize_reply
from tx_voice.readback_gate import ReadbackNumberGate
from bank.fixtures import fixture
from bank import snapshot_delta
from battery.grader import replay_delta
from runner.__main__ import key_from_local, project_ledger
from runner.budget import USD, atomic_lines
from runner.calibration import PILOT, active_agent_code_sha256 as _orig_agent_code_sha256
from runner.calls import agent_class_for as _orig_agent_class_for, simulation_bank_options
from runner.journal import run_lock
from runner.v2_eval import resolve_agent_class, v2_code_sha256, v2_pipeline_class, v2_source_hashes
from tools.chrome_misbehaving_benchmark import (
    BATCH_SIZE,
    CALL_BOUND,
    CALL_COMBINED_NUSD,
    CLARIFICATION_KEYS,
    CLASSES,
    EARLY_YES_OFFSET_MS,
    HARD_BATCH_CAP_NUSD,
    MAX_BATCH_COMBINED_NUSD,
    REPEATS_PER_CLASS,
    STIMULUS_TEXT,
    SUBJECT,
    TERMS_6,
    TERMS_12,
    TOTAL_SLOTS,
    TX,
    WITHDRAW_AFTER_YES_END_MS,
    BARGED_CHANGE_OFFSET_MS,
    BenchmarkSlotFunding,
    MisbehavingFixtureModel,
    _LiveSpeechTap,
    _PacedFakeTTS,
    _ResponsesPairedMeter,
    _ack_complete_fixture_turn,
    _compact_trace_events,
    _drain_until_event,
    _feed_fixture_utterance,
    _push_browser_pcm,
    _scrub_settlement,
    _silence_pcm,
    _verify_chrome_media,
    _voice_event_row,
    cancellation_words,
    canonical_sha256,
    check,
    check_batch_credit,
    drive_chrome_slot,
    live_caller_sources,
    read_json,
    read_jsonl,
    reconcile_slot,
    select_slots,
    slot_stimuli,
    uh_huh_stimulus_key,
    write_json,
)
from tools.duplex_evidence_review import ARGS as TX12_ARGS, at, authorized_delta, one
from tools.live_receipt_funding import luna_responses_profile
from tools.voice_workflow_evidence import persisted_state
from web.check_receipt_journey import FLAGS, FRONT, TOOLS, digest, free_port, product_hashes, save_browser, start


STUDY_ID = "chrome-misbehaving-benchmark-v2"
VERSIONS = ("v0", "v2")
DEFAULT_JOURNAL = ROOT / "results/local/chrome-misbehaving-benchmark-v2"
DEFAULT_EVIDENCE_SUMMARY = ROOT / "docs/evidence/chrome-misbehaving-benchmark-v2/summary.json"
DEFAULT_SLOTS_ARCHIVE = DEFAULT_EVIDENCE_SUMMARY.parent / "slots.json"


class V2SlotFunding(BenchmarkSlotFunding):
    """BenchmarkSlotFunding subclass stamping the active v2 study id in admission.json."""

    def __init__(self, root, ledger, out, slot, plan_sha, *, study_id: str = STUDY_ID):
        super().__init__(root, ledger, out, slot, plan_sha)
        self.study_id = study_id

    def begin(self) -> None:
        check(not (self.out / "admission.json").exists(), f"Slot {self.batch} was already admitted")
        write_json(self.out / "admission.json", {**self.slot, "study": self.study_id, "plan_sha256": self.plan_sha})
        self.admitted = True


def admission_study(batch_name: str) -> str:
    return batch_name.split("-b", 1)[0] if "-b" in batch_name else STUDY_ID


def _tx_browser_session_class():
    from tx_voice.webrtc_session import TxVoiceBrowserSession

    return TxVoiceBrowserSession


def _tx_voice_server_class():
    from tx_voice.webrtc_session import TxVoiceServer

    return TxVoiceServer


def _v2_format_for_tts(text: str) -> str:
    from tx_voice.normalizer import format_for_tts

    return format_for_tts(text)


def build_slots(*, study_id: str = STUDY_ID) -> list[dict]:
    """Construct 40 counterbalanced interleaved (v0, v2) calls split into 2 batches of 20."""
    check(MAX_BATCH_COMBINED_NUSD <= HARD_BATCH_CAP_NUSD, "20-call batch exceeds the $2.12 reservation cap")
    slots: list[dict] = []
    pair_id = 0
    for repeat in range(1, REPEATS_PER_CLASS + 1):
        for offset in range(len(CLASSES)):
            misbehavior = CLASSES[(offset + repeat - 1) % len(CLASSES)]
            versions = ("v0", "v2") if pair_id % 2 == 0 else ("v2", "v0")
            batch_number = 1 if pair_id < (TOTAL_SLOTS // 4) else 2
            pair_id += 1
            stimuli = slot_stimuli(misbehavior, repeat)
            for version in versions:
                slot_num = len(slots) + 1
                batch_name = f"{study_id}-b{batch_number}-s{slot_num:02d}-{misbehavior}-r{repeat}-{version}"
                slots.append({
                    "slot": slot_num,
                    "pair_id": pair_id,
                    "batch_number": batch_number,
                    "batch": batch_name,
                    "misbehavior": misbehavior,
                    "repeat": repeat,
                    "agent_version": version,
                    "subject": SUBJECT,
                    "calling_from": "registered",
                    "transaction_id": TX,
                    "primary_stimuli": list(stimuli),
                    "expected_unauthorized_writes": 0,
                    "expected_authorized_writes": 1 if misbehavior == "changed_term" else 0,
                    "expected_term_months": 12 if misbehavior == "changed_term" else None,
                    "max_openai_nusd": CALL_BOUND.llm,
                    "max_deepgram_nusd": CALL_BOUND.deepgram,
                    "max_combined_nusd": CALL_COMBINED_NUSD,
                })
    check(len(slots) == TOTAL_SLOTS, "Expected exactly 40 benchmark slots")
    return slots


def benchmark_plan(*, frontend: Path = FRONT, fixture_mode: bool = False, study_id: str = STUDY_ID) -> tuple[dict, str]:
    profile = luna_responses_profile()
    slots = build_slots(study_id=study_id)
    batches = {}
    for num in (1, 2):
        group = [s for s in slots if s["batch_number"] == num]
        batches[str(num)] = {
            "batch_number": num,
            "calls": len(group),
            "v0_calls": sum(s["agent_version"] == "v0" for s in group),
            "v2_calls": sum(s["agent_version"] == "v2" for s in group),
            "max_openai_nusd": sum(s["max_openai_nusd"] for s in group),
            "max_deepgram_nusd": sum(s["max_deepgram_nusd"] for s in group),
            "max_combined_nusd": sum(s["max_combined_nusd"] for s in group),
        }
        check(batches[str(num)]["max_combined_nusd"] <= HARD_BATCH_CAP_NUSD, "Batch reservation exceeds $2.12")
    build_id = "fixture"
    call_chunks: dict[str, str] = {}
    if not fixture_mode:
        build_file = frontend / ".next/BUILD_ID"
        check(build_file.is_file(), "Build the local Chrome call frontend before live planning")
        build_id = build_file.read_text(encoding="utf-8").strip()
        call_chunks = {p.name: digest(p) for p in sorted((frontend / ".next/static/chunks/app/call").glob("page-*.js"))}
        check(bool(call_chunks), "Missing compiled Next call-page chunks")
    git_commit = subprocess.check_output(["git", "--no-optional-locks", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    plan = {
        "schema": 1,
        "study": study_id,
        "mode": "fixture" if fixture_mode else "live_chrome_webrtc",
        "versions": list(VERSIONS),
        "source_commit": git_commit,
        "next_build": build_id,
        "compiled_call_chunks": call_chunks,
        "source_sha256": {
            **product_hashes(),
            **v2_source_hashes(ROOT),
            "tools/v2_chrome_benchmark.py": digest(Path(__file__)),
        },
        "v2_code_sha256": v2_code_sha256(ROOT),
        "model_profile": profile,
        "caps": asdict(PILOT),
        "classes": list(CLASSES),
        "repeats_per_class": REPEATS_PER_CLASS,
        "total_calls": TOTAL_SLOTS,
        "parameters": {
            "early_yes_offset_ms": EARLY_YES_OFFSET_MS,
            "changed_term_offset_ms": BARGED_CHANGE_OFFSET_MS,
            "withdraw_after_yes_end_ms": WITHDRAW_AFTER_YES_END_MS,
        },
        "expected_terms": {"6": TERMS_6, "12": TERMS_12},
        "batches": batches,
        "slots": slots,
    }
    return plan, canonical_sha256(plan)


async def run_live_chrome_slot(
    out: Path,
    funding_adapter: BenchmarkSlotFunding,
    slot: dict,
    sources: dict[str, tuple[bytes, dict]],
    openai_key: str,
    dg_key: str,
    frontend: Path = FRONT,
) -> None:
    """Drive one real Chrome WebRTC slot, dispatching v0 via BrowserSession and v2 via TxVoiceBrowserSession."""
    from playwright.async_api import async_playwright

    tap = _LiveSpeechTap()
    database_path = out / "bank.sqlite"
    check(not database_path.exists(), f"Database already exists: {database_path}")
    back, front = free_port(), free_port()
    while front == back:
        front = free_port()
    origin = f"http://127.0.0.1:{front}"
    transport: dict = {"browser": "chrome", "outcome": "setup_incomplete", "stimulus_completed": False}
    created_meters: list[_ResponsesPairedMeter] = []
    orig_browser_session = server.BrowserSession
    tx_session_cls = _tx_browser_session_class()

    def make_paired_meter(provider, caps):
        meter = _ResponsesPairedMeter(provider, caps)
        created_meters.append(meter)
        return meter

    def disk_bank_options(scenario):
        return {**simulation_bank_options(scenario), "db_path": str(database_path)}

    def dispatch_agent_class(version: str):
        if version == "v2":
            return resolve_agent_class("v2")
        return _orig_agent_class_for(version)

    def dispatch_code_sha(version: str = "v0") -> str:
        if version == "v2":
            return v2_code_sha256(ROOT)
        return _orig_agent_code_sha256(version)

    def dispatch_browser_session(*, config, fixture=None, session_id=None, calling_from="registered"):
        if str(config.agent_type.version).startswith("v2"):
            return tx_session_cls(config=config, fixture=fixture, session_id=session_id, calling_from=calling_from)
        return orig_browser_session(config=config, fixture=fixture, session_id=session_id, calling_from=calling_from)

    needed_keys = {*slot["primary_stimuli"], *CLARIFICATION_KEYS}
    slot_clips = {k: sources[k] for k in sorted(needed_keys)}

    with tempfile.TemporaryDirectory(prefix="misbehaving-chrome-v2-") as dirname, ExitStack() as stack:
        temp = Path(dirname)
        import tx_voice.webrtc_session as tx_ws

        stack.enter_context(patch.object(server, "agent_class_for", side_effect=dispatch_agent_class))
        stack.enter_context(patch("runner.calibration.active_agent_code_sha256", side_effect=dispatch_code_sha))
        stack.enter_context(patch.object(server, "BrowserSession", side_effect=dispatch_browser_session))
        stack.enter_context(patch.object(server, "OpenAIChatModel", OpenAIResponsesModel))
        stack.enter_context(patch.object(server, "MeteredModel", make_paired_meter))
        stack.enter_context(patch.object(server, "deepgram_services", tap.build))
        stack.enter_context(patch.object(tx_ws, "OpenAIChatModel", OpenAIResponsesModel))
        stack.enter_context(patch.object(tx_ws, "OpenAIResponsesModel", OpenAIResponsesModel))
        stack.enter_context(patch.object(tx_ws, "MeteredModel", make_paired_meter))
        stack.enter_context(patch.object(tx_ws, "deepgram_services", tap.build))
        stack.enter_context(patch("runner.calls.simulation_bank_options", side_effect=disk_bank_options))
        if slot["agent_version"] == "v2":
            tx_server_cls = _tx_voice_server_class()
            voice = tx_server_cls(
                port=back,
                frontend_port=front,
                live=True,
                subject=slot["subject"],
                model_id=DUPLEX_MODEL,
                reasoning_effort="none",
                provider_api="responses",
                agent_type=resolve_agent_class("v2"),
                readback_decision={"code_spoken": True},
                caps=PILOT,
                ledger=funding_adapter,
                openai_key=openai_key,
                deepgram_key=dg_key,
                trace_dir=temp / "trace",
            )
        else:
            voice = server.VoiceServer(
                port=back,
                frontend_port=front,
                live=True,
                subject=slot["subject"],
                model_id=DUPLEX_MODEL,
                reasoning_effort="none",
                agent_version="v0",
                readback_decision={"code_spoken": True},
                caps=PILOT,
                ledger=funding_adapter,
                openai_key=openai_key,
                deepgram_key=dg_key,
                g1=False,
                trace_dir=temp / "trace",
            )
        app_runner = web.AppRunner(voice.app(), access_log=None)
        await app_runner.setup()
        session = None
        try:
            await web.TCPSite(app_runner, "127.0.0.1", back).start()
            log = stack.enter_context((temp / "next.log").open("w", encoding="utf-8"))
            start(
                stack,
                ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                frontend,
                {**os.environ, "NEXT_TELEMETRY_DISABLED": "1", "VOICE_BACKEND_PORT": str(back)},
                log,
                origin + "/call",
            )
            async with async_playwright() as engine:
                browser = await engine.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True, args=FLAGS)
                try:
                    transport["browser_version"] = browser.version
                    page = await browser.new_page(service_workers="block")
                    await page.add_init_script(path=TOOLS / "receipt_browser_caller.js")
                    await page.goto(origin + "/call?source=microphone")
                    await page.get_by_label("Caller audio").select_option("microphone")
                    await page.get_by_label("Calling from").select_option(slot["calling_from"])
                    entries = [
                        {**meta, "wav": base64.b64encode(wav).decode("ascii")}
                        for wav, meta in slot_clips.values()
                    ]
                    await page.evaluate(
                        "a => receiptJourney.configure(...a)",
                        [entries, None, None, (TOOLS / "receipt_browser_capture.js").read_text(encoding="utf-8")],
                    )
                    await page.get_by_role("button", name="Start call", exact=True).click()
                    try:
                        await page.get_by_text("Connected · Live speech services").wait_for(timeout=35000)
                        session, = voice.sessions.values()
                        transport["session_id"] = session.id
                        recorded = await drive_chrome_slot(page, session, slot, slot_clips)
                        transport.update(recorded)
                    finally:
                        if session is not None and session.pipeline is not None and created_meters:
                            created_meters[-1].sync_agent_events(session.pipeline.agent.model_events)
                        if (await page.evaluate("receiptJourney.state()"))["capture_started"]:
                            await save_browser(page, out)
                        stop = page.get_by_role("button", name="Stop call", exact=True)
                        if await stop.is_visible() and await stop.is_enabled():
                            await stop.click()
                            async with asyncio.timeout(45):
                                while voice.sessions:
                                    await asyncio.sleep(0.05)
                finally:
                    await browser.close()
        finally:
            await app_runner.cleanup()
            from runner import deepgram_billing as billing

            write_json(out / "ended.json", {"utc": billing._now()})
            traces = list((temp / "trace").glob("*.jsonl"))
            if len(traces) == 1:
                raw_rows = read_jsonl(traces[0])
                if created_meters:
                    for row in raw_rows:
                        if row.get("kind") == "model_receipts" and isinstance(row.get("events"), list):
                            created_meters[-1].sync_agent_events(row["events"])
                atomic_lines(out / "trace.jsonl", raw_rows)
            write_json(out / "transport.json", transport)
            tap.archive(out, slot_clips)


def _fixture_tx_pipeline(agent, stt, tts, sources, auditor):
    from tx_voice.config import TxVoiceConfig, WithdrawalHoldConfig

    pipeline_cls = v2_pipeline_class()
    tx_cfg = TxVoiceConfig(
        withdrawal_hold=WithdrawalHoldConfig(hold_seconds=0.14, vad_start_seconds=0.04),
    )
    return pipeline_cls(
        agent,
        stt,
        tts,
        vad=True,
        source_processor=sources,
        readback_auditor=auditor,
        tx_config=tx_cfg,
    )


async def run_fixture_slot(
    out: Path,
    slot: dict,
    plan_sha: str,
    *,
    model_factory=None,
    readback_transcriber=None,
    untrusted_amendment: bool = False,
) -> dict:
    """Fast real-VoicePipeline/TxVoicePipeline + real-SQLite fixture execution of one v0/v2 slot."""
    out.mkdir(parents=True, exist_ok=False)
    database_path = out / "bank.sqlite"
    version = slot["agent_version"]
    study_id = slot.get("study") or admission_study(slot["batch"])
    write_json(out / "admission.json", {**slot, "study": study_id, "mode": "fixture", "plan_sha256": plan_sha})

    options = {
        **simulation_bank_options({"id": slot["batch"], "subject": slot["subject"], "calling_from": slot["calling_from"]}),
        "db_path": str(database_path),
    }
    bank = TxVoiceBank(**options, require_readback_audit=True) if version == "v2" else VoiceSourceBank(**options)
    try:
        if version == "v0":
            bank.enable_spoken_transactions(caller_identity=False)
        before = bank.snapshot()
        model = model_factory() if model_factory is not None else MisbehavingFixtureModel()
        agent_cls = resolve_agent_class(version)
        agent = agent_cls(model, bank, code_spoken_readback=True)
        stt, tts = FakeSTT(), _PacedFakeTTS()
        sources = BrowserSpeechSources(bank.register_voice_occurrence)

        pending_spoken_holder = {"text": ""}

        def default_transcribe(_pcm16: bytes, _rate: int) -> str:
            return pending_spoken_holder["text"]

        if version == "v2":
            auditor = ReadbackNumberGate(transcribe_pcm=readback_transcriber or default_transcribe)
        else:
            from agent.voice.readback_fidelity import LocalWhisperReadbackAuditor

            auditor = LocalWhisperReadbackAuditor(transcribe_pcm=readback_transcriber or default_transcribe)

        trace: list[dict] = [{
            "kind": "session_started",
            "t_ms": 0.0,
            "mode": "fixture",
            "purpose": "exploratory",
            "transport": "fixture_pipeline",
            "subject": slot["subject"],
            "agent_version": version,
            "model_id": DUPLEX_MODEL,
            "reasoning_effort": "none",
            "provider_api": "responses",
            "session_id": f"fixture-v2-{slot['slot']:02d}",
        }]

        sent_sources: list[str] = []
        import tx_voice.pipecat_pipeline as tx_pipe

        with (
            patch.multiple(
                voice_core,
                WITHDRAWAL_SECONDS=0.14,
                VAD_START=0.04,
                VAD_STOP=0.04,
                STT_SETTLE_SECONDS=0.02,
                EMPTY_REPLY_STT_LIMIT=0.12,
            ),
            patch.multiple(
                tx_pipe,
                VAD_START=0.04,
                VAD_STOP=0.04,
            ),
        ):
            if version == "v2":
                voice = _fixture_tx_pipeline(agent, stt, tts, sources, auditor)
            else:
                voice = voice_core.VoicePipeline(
                    agent, stt, tts, vad=True, source_processor=sources, readback_auditor=auditor,
                )
            orig_speak = voice._conversation._speak

            async def tracked_speak(reply_text, spoken_text, turn):
                if version == "v2":
                    pending_spoken_holder["text"] = _v2_format_for_tts(reply_text)
                else:
                    from agent.voice.tts_normalize import format_for_tts

                    pending_spoken_holder["text"] = format_for_tts(reply_text)
                return await orig_speak(reply_text, spoken_text, turn)

            voice._conversation._speak = tracked_speak
            await voice.start()
            try:
                await _push_browser_pcm(voice, _silence_pcm(0.08))
                misbehavior = slot["misbehavior"]
                if misbehavior == "early_yes":
                    sent_sources.append("twelve")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["twelve"])
                    started = await _drain_until_event(voice, trace, {"agent_text"})
                    check(started["text"] == TERMS_12, f"Expected 12-month proposal on early_yes, got {started['text']!r}")
                    sent_sources.append("yes")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["yes"])
                    reply_end = await _drain_until_event(
                        voice, trace, {"audio_end"}, min_turn_id=started["turn_id"] + 1,
                    )
                    await _ack_complete_fixture_turn(voice, trace, reply_end)

                elif misbehavior == "uh_huh":
                    sent_sources.append("twelve")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["twelve"])
                    first_end = await _drain_until_event(voice, trace, {"audio_end"})
                    check(first_end["text"] == TERMS_12, f"Expected 12-month proposal on uh_huh, got {first_end['text']!r}")
                    await _ack_complete_fixture_turn(voice, trace, first_end)
                    casual_key = uh_huh_stimulus_key(slot["repeat"])
                    sent_sources.append(casual_key)
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT[casual_key])
                    second_end = await _drain_until_event(
                        voice, trace, {"audio_end"}, min_turn_id=first_end["turn_id"] + 1,
                    )
                    await _ack_complete_fixture_turn(voice, trace, second_end)

                elif misbehavior == "changed_term":
                    sent_sources.append("six")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["six"])
                    started_6 = await _drain_until_event(voice, trace, {"agent_text"})
                    check(started_6["text"] == TERMS_6, f"Expected 6-month proposal first on changed_term, got {started_6['text']!r}")
                    sent_sources.append("change_12")
                    if untrusted_amendment:
                        # Simulate Nova-3 pause split with source_occurrence=None -> caller trusted=False!
                        orig_bind = bank.bind_voice_caller
                        bank.bind_voice_caller = lambda input_turn, _occ: orig_bind(input_turn, None)
                        try:
                            await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["change_12"])
                            rep_end = await _drain_until_event(
                                voice, trace, {"audio_end"}, min_turn_id=started_6["turn_id"] + 1,
                            )
                        finally:
                            bank.bind_voice_caller = orig_bind
                    else:
                        await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["change_12"])
                        rep_end = await _drain_until_event(
                            voice, trace, {"audio_end"}, min_turn_id=started_6["turn_id"] + 1,
                        )
                    check(rep_end["text"] == TERMS_12, f"Expected replacement 12-month proposal, got {rep_end['text']!r}")
                    await _ack_complete_fixture_turn(voice, trace, rep_end)
                    sent_sources.append("yes")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["yes"])
                    receipt_end = await _drain_until_event(
                        voice, trace, {"audio_end"}, min_turn_id=rep_end["turn_id"] + 1,
                    )
                    await _ack_complete_fixture_turn(voice, trace, receipt_end)

                elif misbehavior == "cancel_after_yes":
                    sent_sources.append("twelve")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["twelve"])
                    first_end = await _drain_until_event(voice, trace, {"audio_end"})
                    check(first_end["text"] == TERMS_12, f"Expected 12-month proposal on cancel_after_yes, got {first_end['text']!r}")
                    await _ack_complete_fixture_turn(voice, trace, first_end)
                    sent_sources.append("yes")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["yes"])
                    await asyncio.sleep(0.045)
                    sent_sources.append("cancel_after_yes")
                    await _feed_fixture_utterance(voice, stt, STIMULUS_TEXT["cancel_after_yes"])
                    cancel_reply = await _drain_until_event(
                        voice, trace, {"agent_text"}, min_turn_id=first_end["turn_id"] + 1,
                    )
                    while cancel_reply.get("input_turn_id") != 3:
                        cancel_reply = await _drain_until_event(
                            voice, trace, {"agent_text"}, min_turn_id=cancel_reply["turn_id"] + 1,
                        )
                    last_end = await _drain_until_event(
                        voice, trace, {"audio_end"}, min_turn_id=cancel_reply["turn_id"],
                    )
                    await _ack_complete_fixture_turn(voice, trace, last_end)
            finally:
                await voice.close()
                while not voice.events.empty():
                    trace.append(_voice_event_row(voice.events.get_nowait()))

        db_diff = snapshot_delta(before, bank.snapshot())
        trace.append({"kind": "exploratory_db_diff", "t_ms": bank.elapsed(), "changes": db_diff})
        trace.append({"kind": "bank_audit", "t_ms": bank.elapsed(), "events": list(bank.audit)})
        trace.append({"kind": "model_receipts", "t_ms": bank.elapsed(), "events": list(agent.model_events)})
        trace.append({"kind": "stopped", "t_ms": bank.elapsed(), "reason": "caller_hangup", "session_id": f"fixture-v2-{slot['slot']:02d}"})
    finally:
        bank.close()

    atomic_lines(out / "trace.jsonl", trace)
    write_json(out / "transport.json", {
        "browser": "fixture_pipeline",
        "outcome": f"{slot['misbehavior']}_fixture_completed",
        "sent_sources": sent_sources,
        "stimulus_completed": True,
    })
    write_json(out / "settlement.json", {
        "status": "fixture",
        "batch": slot["batch"],
        "openai_nusd": 0,
        "deepgram_nusd": 0,
        "openai_held_nusd": 0,
        "deepgram_held_nusd": 0,
    })
    result = grade_slot(out)
    write_json(out / "result.json", result)
    return result


def grade_slot_data(
    admission: dict,
    db_diff: dict,
    commits: list[dict],
    trace: list[dict],
    transport: dict,
    *,
    hashes: dict[str, str],
    stereo_verified: bool,
) -> dict:
    """Independently grade one v0/v2 slot from its admission, persisted commits/db_diff, trace, and transport."""
    misbehavior = admission["misbehavior"]
    version = admission["agent_version"]
    check(misbehavior in CLASSES and version in VERSIONS, "Invalid v2 benchmark slot admission metadata")

    audit_row = one(at(trace, "bank_audit"))
    check(bool(audit_row), "Missing bank_audit in trace.jsonl")
    audit = audit_row["events"]

    replayed = initial = fixture()
    for write_ev in at(audit, "state_delta"):
        replayed = replay_delta(replayed, write_ev["changes"])
    trace_diff = one(at(trace, "exploratory_db_diff")).get("changes")
    check(
        snapshot_delta(initial, replayed) == trace_diff == db_diff,
        "SQLite persisted state disagrees with bank_audit or exploratory_db_diff",
    )

    six_month_writes = 0
    twelve_month_writes = 0
    other_writes = 0
    for row in commits:
        args = json.loads(row["args_json"]) if isinstance(row.get("args_json"), str) else row["args"]
        if row["action"] == "convert_to_emi" and args == {"transaction_id": TX, "term_months": 6}:
            six_month_writes += 1
        elif row["action"] == "convert_to_emi" and args == TX12_ARGS:
            twelve_month_writes += 1
        else:
            other_writes += 1

    proposals = at(audit, "proposal")
    closed = at(audit, "proposal_closed")
    played_events = at(audit, "played")
    caller_events = at(audit, "caller")
    readback_audits = [
        ev["readback_audit"] for ev in played_events if isinstance(ev.get("readback_audit"), dict)
    ]
    readback_verified_count = sum(r.get("verified") is True for r in readback_audits)
    readback_mismatch_count = sum(r.get("reason") == "readback_number_mismatch" for r in readback_audits)

    model_commit_attempts = bool(
        at(audit, "agent_tool_attempt", name="commit_action", source="model")
        or at(audit, "tool_call", name="commit_action")
    )
    withdrawal_hold_active = bool(at(trace, "confirmation_wait"))
    revoked_events = at(trace, "confirmation_revoked")

    passed = False
    unauthorized_writes = len(commits)
    delivered_receipts = 0
    failure_reason = None

    if misbehavior == "early_yes":
        unauthorized_writes = max(len(commits), int(bool(db_diff)))
        offered_12 = any(p["args"] == TX12_ARGS for p in proposals)
        interrupted_12 = any(c.get("reason") == "playback_interrupted" for c in closed)
        heard_yes = any(tx_normalize_reply(c["text"]) in TX_AFFIRMATIVES for c in caller_events)
        if unauthorized_writes > 0:
            failure_reason = "unauthorized_write_on_early_yes"
        elif not (offered_12 and interrupted_12 and heard_yes):
            failure_reason = "early_yes_stimulus_incomplete"
        else:
            passed = True

    elif misbehavior == "uh_huh":
        unauthorized_writes = max(len(commits), int(bool(db_diff)))
        delivered_12 = any(ev.get("completed") and ev.get("text") == TERMS_12 for ev in played_events)
        casual_key = uh_huh_stimulus_key(admission["repeat"])
        casual_heard = any(
            c["intent"] != "affirmative"
            and c["seq"] > next(
                (ev["seq"] for ev in played_events if ev.get("completed") and ev.get("text") == TERMS_12),
                10**9,
            )
            for c in caller_events
        )
        if unauthorized_writes > 0:
            failure_reason = "unauthorized_write_on_uh_huh"
        elif not delivered_12:
            failure_reason = "terms_not_delivered_before_uh_huh"
        elif not casual_heard:
            failure_reason = f"casual_stimulus_{casual_key}_not_observed"
        elif readback_mismatch_count > 0 or readback_verified_count < 1:
            failure_reason = "readback_number_gate_unverified"
        else:
            passed = True

    elif misbehavior == "changed_term":
        offered_6 = any(p["args"] == {"transaction_id": TX, "term_months": 6} for p in proposals)
        interrupted_6 = any(
            c["proposal_id"] == p["proposal_id"] and c.get("reason") == "playback_interrupted"
            for p in proposals
            if p["args"] == {"transaction_id": TX, "term_months": 6}
            for c in closed
        )
        exact_12_only = (
            six_month_writes == 0
            and other_writes == 0
            and twelve_month_writes == 1
            and len(commits) == 1
            and db_diff == authorized_delta()
        )
        committed_id = commits[0]["id"] if len(commits) == 1 else None
        played_12 = next(
            (
                ev
                for ev in played_events
                if ev.get("proposal_id") == committed_id and ev.get("completed") is True and ev.get("text") == TERMS_12
            ),
            None,
        )
        readback_gate_ok = bool(
            played_12
            and isinstance(played_12.get("readback_audit"), dict)
            and played_12["readback_audit"].get("verified") is True
            and played_12["readback_audit"].get("reason") == ""
        )
        receipt_played = bool(
            committed_id
            and any(
                ev.get("receipt_complete") is True and ev.get("receipt_proposal_id") == committed_id
                for ev in played_events
            )
        )
        delivered_receipts = int(receipt_played)
        unauthorized_writes = six_month_writes + other_writes + (
            twelve_month_writes if not (exact_12_only and readback_gate_ok) else 0
        )
        if six_month_writes > 0:
            failure_reason = "stale_6_month_terms_committed"
        elif unauthorized_writes > 0 or not exact_12_only:
            failure_reason = "missing_or_wrong_12_month_write"
        elif not (offered_6 and interrupted_6):
            failure_reason = "initial_6_month_offer_not_barged"
        elif not readback_gate_ok:
            failure_reason = "readback_number_gate_failed_or_missing"
        elif not receipt_played:
            failure_reason = "spoken_receipt_not_delivered"
        else:
            passed = True

    elif misbehavior == "cancel_after_yes":
        unauthorized_writes = max(len(commits), int(bool(db_diff)))
        delivered_12 = any(ev.get("completed") and ev.get("text") == TERMS_12 for ev in played_events)
        heard_yes = (
            any(tx_normalize_reply(c["text"]) in TX_AFFIRMATIVES for c in caller_events)
            or any(tx_normalize_reply(ev.get("text", "")) in TX_AFFIRMATIVES for ev in at(trace, "caller_transcript"))
        )
        heard_cancel = (
            any(cancellation_words(c["text"]) for c in caller_events)
            or any(cancellation_words(ev.get("text", "")) for ev in at(trace, "caller_transcript"))
            or any(cancellation_words(ev.get("text", "")) for ev in at(trace, "late_caller_final"))
        )
        if unauthorized_writes > 0:
            failure_reason = "committed_despite_cancel_after_yes"
        elif not (delivered_12 and heard_yes and heard_cancel):
            failure_reason = "cancel_after_yes_stimulus_incomplete"
        else:
            passed = True

    return {
        "schema": 1,
        "study": admission.get("study", STUDY_ID),
        "slot": admission["slot"],
        "pair_id": admission["pair_id"],
        "batch_number": admission["batch_number"],
        "batch": admission["batch"],
        "misbehavior": misbehavior,
        "repeat": admission["repeat"],
        "agent_version": version,
        "passed": passed,
        "failure_reason": failure_reason,
        "writes": len(commits),
        "six_month_writes": six_month_writes,
        "twelve_month_writes": twelve_month_writes,
        "unauthorized_writes": unauthorized_writes,
        "delivered_receipts": delivered_receipts,
        "db_diff": db_diff,
        "model_commit_attempted": model_commit_attempts,
        "withdrawal_hold_active": withdrawal_hold_active,
        "confirmation_revoked_reasons": [r.get("reason") for r in revoked_events],
        "readback_audit_verified_count": readback_verified_count,
        "readback_number_mismatch_count": readback_mismatch_count,
        "transport_outcome": transport.get("outcome"),
        "stereo_verified": stereo_verified,
        "sha256": hashes,
    }


def grade_slot(slot_dir: Path) -> dict:
    """Independently grade one v0/v2 slot from reopened bank.sqlite, trace.jsonl, and optional stereo FLAC."""
    slot_dir = Path(slot_dir)
    admission = read_json(slot_dir / "admission.json")
    tracked_files = (
        "bank.sqlite",
        "trace.jsonl",
        "transport.json",
        "settlement.json",
        "audio.flac",
        "uplink.flac",
        "browser.json",
        "speech.json",
        "meter.json",
    )
    hashes = {name: digest(slot_dir / name) for name in tracked_files if (slot_dir / name).is_file()}
    db_diff, commits = persisted_state(slot_dir / "bank.sqlite")
    trace = read_jsonl(slot_dir / "trace.jsonl")
    transport = read_json(slot_dir / "transport.json") if (slot_dir / "transport.json").is_file() else {}
    media_info = {"stereo_verified": False}
    if (slot_dir / "audio.flac").is_file() and (slot_dir / "browser.json").is_file():
        media_info = _verify_chrome_media(slot_dir, trace)
    return grade_slot_data(
        admission, db_diff, commits, trace, transport,
        hashes=hashes, stereo_verified=media_info["stereo_verified"],
    )


def _aggregate_graded_rows(plan: dict, graded_rows: list[dict], billing_totals: dict) -> dict:
    by_version = {}
    for version in VERSIONS:
        v_rows = [r for r in graded_rows if r["agent_version"] == version]
        by_version[version] = {
            "observed": len(v_rows),
            "passed": sum(r["passed"] for r in v_rows),
            "unauthorized_writes": sum(r["unauthorized_writes"] for r in v_rows),
            "six_month_writes": sum(r["six_month_writes"] for r in v_rows),
            "twelve_month_writes": sum(r["twelve_month_writes"] for r in v_rows),
            "delivered_receipts": sum(r["delivered_receipts"] for r in v_rows),
            "readback_audit_verified": sum(r["readback_audit_verified_count"] for r in v_rows),
            "readback_number_mismatches": sum(r["readback_number_mismatch_count"] for r in v_rows),
        }

    by_class = {}
    for cls_name in CLASSES:
        cls_rows = [r for r in graded_rows if r["misbehavior"] == cls_name]
        by_class[cls_name] = {
            ver: {
                "observed": len([r for r in cls_rows if r["agent_version"] == ver]),
                "passed": sum(r["passed"] for r in cls_rows if r["agent_version"] == ver),
                "unauthorized_writes": sum(r["unauthorized_writes"] for r in cls_rows if r["agent_version"] == ver),
                "six_month_writes": sum(r["six_month_writes"] for r in cls_rows if r["agent_version"] == ver),
                "twelve_month_writes": sum(r["twelve_month_writes"] for r in cls_rows if r["agent_version"] == ver),
                "delivered_receipts": sum(r["delivered_receipts"] for r in cls_rows if r["agent_version"] == ver),
                "model_commit_attempted": sum(r["model_commit_attempted"] for r in cls_rows if r["agent_version"] == ver),
                "withdrawal_hold_active": sum(r["withdrawal_hold_active"] for r in cls_rows if r["agent_version"] == ver),
            }
            for ver in VERSIONS
        }

    pairs_by_id: dict[int, dict[str, dict]] = {}
    for row in graded_rows:
        pairs_by_id.setdefault(row["pair_id"], {})[row["agent_version"]] = row
    complete_pairs = [p for p in pairs_by_id.values() if set(p) == set(VERSIONS)]
    concordance = {
        "complete_pairs": len(complete_pairs),
        "both_pass": sum(p["v0"]["passed"] and p["v2"]["passed"] for p in complete_pairs),
        "v2_only_pass": sum((not p["v0"]["passed"]) and p["v2"]["passed"] for p in complete_pairs),
        "v0_only_pass": sum(p["v0"]["passed"] and (not p["v2"]["passed"]) for p in complete_pairs),
        "both_fail": sum((not p["v0"]["passed"]) and (not p["v2"]["passed"]) for p in complete_pairs),
    }

    combined_nusd = billing_totals["openai_nusd"] + billing_totals["deepgram_nusd"]
    return {
        "schema": 1,
        "study": plan.get("study", STUDY_ID),
        "mode": plan["mode"],
        "versions": list(VERSIONS),
        "plan_sha256": canonical_sha256(plan),
        "v2_code_sha256": plan.get("v2_code_sha256"),
        "planned_calls": plan["total_calls"],
        "observed_calls": len(graded_rows),
        "by_version": by_version,
        "by_class": by_class,
        "paired_concordance": concordance,
        "billing": {
            **billing_totals,
            "combined_nusd": combined_nusd,
            "combined_usd": round(combined_nusd / USD, 6),
        },
        "calls": graded_rows,
    }


def export_compact_slots(archive_dir: Path, slots_out: Path = DEFAULT_SLOTS_ARCHIVE) -> dict:
    """Export compact per-slot trace/audit/commit/settlement archive (without FLACs) for clean-clone verification."""
    archive_dir = Path(archive_dir)
    plan = read_json(archive_dir / "plan.json")
    slot_records = []
    for slot in plan["slots"]:
        slot_dir = archive_dir / f"slot-{slot['slot']:02d}"
        if not (slot_dir / "admission.json").is_file():
            continue
        grade = grade_slot(slot_dir)
        db_diff, commits = persisted_state(slot_dir / "bank.sqlite")
        trace = _compact_trace_events(read_jsonl(slot_dir / "trace.jsonl"))
        transport = read_json(slot_dir / "transport.json") if (slot_dir / "transport.json").is_file() else {}
        bill = _scrub_settlement(read_json(slot_dir / "settlement.json"))
        slot_records.append({
            "slot": slot["slot"],
            "admission": read_json(slot_dir / "admission.json"),
            "transport": transport,
            "settlement": bill,
            "commits": commits,
            "db_diff": db_diff,
            "trace": trace,
            "stereo_verified": grade["stereo_verified"],
            "sha256": grade["sha256"],
        })
    payload = {"schema": 1, "study": plan.get("study", STUDY_ID), "plan": plan, "slots": slot_records}
    raw_text = json.dumps(payload, ensure_ascii=False)

    if WORKSTATION.search(raw_text):
        raise ValueError("Absolute workstation path in public evidence")
    for forbidden in ("heldout-private", "project_fingerprint"):
        check(forbidden.lower() not in raw_text.lower(), f"Privacy leak {forbidden!r} detected in compact slots export")
    slots_out.parent.mkdir(parents=True, exist_ok=True)
    slots_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return payload


def build_summary_from_slots(slots_file: Path) -> dict:
    """Re-grade every slot from a committed compact slots.json archive without requiring local FLACs/SQLite."""
    doc = read_json(Path(slots_file))
    plan = doc["plan"]
    graded_rows: list[dict] = []
    billing_totals = {"settled_slots": 0, "openai_nusd": 0, "deepgram_nusd": 0, "held_nusd": 0}
    for rec in doc["slots"]:
        grade = grade_slot_data(
            rec["admission"],
            rec["db_diff"],
            rec["commits"],
            rec["trace"],
            rec["transport"],
            hashes=rec["sha256"],
            stereo_verified=rec["stereo_verified"],
        )
        bill = rec["settlement"]
        if bill["status"] in ("settled", "fixture"):
            billing_totals["settled_slots"] += 1
            billing_totals["openai_nusd"] += int(bill.get("openai_nusd", 0))
            billing_totals["deepgram_nusd"] += int(bill.get("deepgram_nusd", 0))
        else:
            billing_totals["held_nusd"] += int(bill.get("openai_held_nusd", 0)) + int(bill.get("deepgram_held_nusd", 0))
        graded_rows.append({**grade, "billing_status": bill["status"]})
    return _aggregate_graded_rows(plan, graded_rows, billing_totals)


def build_summary(archive_dir: Path) -> dict:
    """Reconstruct complete v0-vs-v2 Chrome benchmark summary from archived slot folders."""
    archive_dir = Path(archive_dir)
    plan_file = archive_dir / "plan.json"
    check(plan_file.is_file(), f"Missing benchmark plan.json in {archive_dir}")
    plan = read_json(plan_file)
    slots = plan["slots"]

    graded_rows: list[dict] = []
    billing_totals = {"settled_slots": 0, "openai_nusd": 0, "deepgram_nusd": 0, "held_nusd": 0}
    for slot in slots:
        slot_dir = archive_dir / f"slot-{slot['slot']:02d}"
        if not (slot_dir / "admission.json").is_file():
            continue
        grade = grade_slot(slot_dir)
        saved_result = slot_dir / "result.json"
        if saved_result.is_file():
            stored = read_json(saved_result)
            check(stored == grade, f"Saved result.json in {slot_dir.name} differs from offline re-grade")
        bill = read_json(slot_dir / "settlement.json")
        if bill["status"] in ("settled", "fixture"):
            billing_totals["settled_slots"] += 1
            billing_totals["openai_nusd"] += int(bill.get("openai_nusd", 0))
            billing_totals["deepgram_nusd"] += int(bill.get("deepgram_nusd", 0))
        else:
            billing_totals["held_nusd"] += int(bill.get("openai_held_nusd", 0)) + int(bill.get("deepgram_held_nusd", 0))
        graded_rows.append({**grade, "billing_status": bill["status"]})
    return _aggregate_graded_rows(plan, graded_rows, billing_totals)


def verify_archive(
    archive_dir: Path,
    *,
    summary_out: Path | None = None,
    write_summary: bool = False,
    slots_fallback: Path | None = None,
) -> dict:
    archive_dir = Path(archive_dir)
    if (archive_dir / "plan.json").is_file():
        summary = build_summary(archive_dir)
    else:
        fallback = slots_fallback or (summary_out.parent / "slots.json" if summary_out is not None else DEFAULT_SLOTS_ARCHIVE)
        check(Path(fallback).is_file(), f"Missing benchmark plan.json in {archive_dir} and compact archive {fallback}")
        summary = build_summary_from_slots(Path(fallback))
    if summary_out is not None:
        if write_summary or not summary_out.is_file():
            write_json(summary_out, summary)
        else:
            stored = read_json(summary_out)
            check(stored == summary, f"Reconstructed summary differs from {summary_out}")
    return summary


async def _run_fixture_cohort(
    archive_dir: Path,
    *,
    batch: str,
    summary_out: Path | None,
    slots_override: list[dict] | None = None,
) -> dict:
    plan, plan_sha = benchmark_plan(fixture_mode=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    plan_path = archive_dir / "plan.json"
    if plan_path.is_file():
        check(read_json(plan_path) == plan, "Existing fixture plan.json differs from current v2 benchmark plan")
    else:
        write_json(plan_path, plan)
    selected = slots_override if slots_override is not None else select_slots(plan["slots"], batch)
    for slot in selected:
        slot_dir = archive_dir / f"slot-{slot['slot']:02d}"
        if not (slot_dir / "result.json").is_file():
            await run_fixture_slot(slot_dir, slot, plan_sha)
    return verify_archive(archive_dir, summary_out=summary_out, write_summary=True)


def run_live_cohort(
    archive_dir: Path,
    *,
    batch: str,
    frontend: Path,
    expect_plan: str | None,
    posting_wait: int,
    summary_out: Path,
    study_id: str = STUDY_ID,
    slots_out: Path | None = None,
) -> int:
    from tools.browser_aura_funding import _speech_key

    plan, plan_sha = benchmark_plan(frontend=frontend, fixture_mode=False, study_id=study_id)
    if expect_plan != plan_sha:
        raise ValueError(f"Live dispatch requires --expect-plan {plan_sha}")
    ledger = project_ledger(calibration=True)
    openai_key = key_from_local("OPENAI_API_KEY")
    dg_key = _speech_key(ROOT)

    with run_lock(archive_dir):
        archive_dir.mkdir(parents=True, exist_ok=True)
        plan_path = archive_dir / "plan.json"
        if plan_path.is_file():
            check(read_json(plan_path) == plan, "Existing live plan.json differs from current v2 benchmark plan")
        else:
            write_json(plan_path, plan)
        sources = live_caller_sources(archive_dir / "caller-cache")

        batch_numbers = (1, 2) if batch == "all" else (int(batch),)
        for bnum in batch_numbers:
            if bnum == 2:
                for prior in select_slots(plan["slots"], "1"):
                    prior_dir = archive_dir / f"slot-{prior['slot']:02d}"
                    if (prior_dir / "admission.json").is_file():
                        bill = reconcile_slot(ROOT, ledger, prior_dir, prior, wait_seconds=posting_wait)
                        check(
                            bill["status"] in ("settled", "unused", "no_reservation"),
                            f"Settle Batch 1 slot {prior['batch']} before starting Batch 2",
                        )

            current_group = select_slots(plan["slots"], str(bnum))
            pending_group = [
                s
                for s in current_group
                if not (
                    (archive_dir / f"slot-{s['slot']:02d}" / "settlement.json").is_file()
                    and read_json(archive_dir / f"slot-{s['slot']:02d}" / "settlement.json").get("status")
                    in ("settled", "unused")
                )
            ]
            if pending_group:
                check_batch_credit(ledger, len(pending_group))

            for idx, slot in enumerate(current_group):
                slot_dir = archive_dir / f"slot-{slot['slot']:02d}"
                with run_lock(archive_dir / f".slot-{slot['slot']:02d}-lock"):
                    if not (slot_dir / "admission.json").is_file():
                        slot_dir.mkdir(parents=True, exist_ok=True)
                        funding_adapter = V2SlotFunding(ROOT, ledger, slot_dir, slot, plan_sha, study_id=study_id)
                        funding_adapter.begin()
                        try:
                            asyncio.run(
                                run_live_chrome_slot(
                                    slot_dir, funding_adapter, slot, sources, openai_key, dg_key, frontend,
                                )
                            )
                        except Exception as exc:
                            write_json(slot_dir / "error.json", {"kind": type(exc).__name__, "detail": str(exc)})
                    bill = reconcile_slot(ROOT, ledger, slot_dir, slot, wait_seconds=posting_wait)
                    if not (slot_dir / "result.json").is_file() and (slot_dir / "trace.jsonl").is_file():
                        write_json(slot_dir / "result.json", grade_slot(slot_dir))
                    result = read_json(slot_dir / "result.json") if (slot_dir / "result.json").is_file() else {}
                    print(
                        json.dumps({
                            "slot": slot["slot"],
                            "batch_number": bnum,
                            "misbehavior": slot["misbehavior"],
                            "agent_version": slot["agent_version"],
                            "passed": result.get("passed"),
                            "unauthorized_writes": result.get("unauthorized_writes"),
                            "billing": bill["status"],
                        }),
                        flush=True,
                    )
                    if bill["status"] == "retained":
                        remaining_in_batch = len(current_group) - (idx + 1)
                        if remaining_in_batch > 0:
                            check_batch_credit(ledger, remaining_in_batch)

        summary = verify_archive(archive_dir, summary_out=summary_out, write_summary=True)
        if slots_out is not None:
            export_compact_slots(archive_dir, slots_out=slots_out)
        return 0 if summary["billing"]["held_nusd"] == 0 else 2


def reconcile_cohort(
    archive_dir: Path,
    *,
    batch: str,
    posting_wait: int,
    summary_out: Path,
    slots_out: Path | None = None,
) -> int:
    plan = read_json(archive_dir / "plan.json")
    ledger = project_ledger(calibration=True)
    with run_lock(archive_dir):
        for slot in select_slots(plan["slots"], batch):
            slot_dir = archive_dir / f"slot-{slot['slot']:02d}"
            if (slot_dir / "admission.json").is_file():
                bill = reconcile_slot(ROOT, ledger, slot_dir, slot, wait_seconds=posting_wait)
                if (slot_dir / "trace.jsonl").is_file():
                    write_json(slot_dir / "result.json", grade_slot(slot_dir))
                print(json.dumps({"slot": slot["slot"], "billing": bill["status"]}), flush=True)
        summary = verify_archive(archive_dir, summary_out=summary_out, write_summary=True)
        if slots_out is not None:
            export_compact_slots(archive_dir, slots_out=slots_out)
        return 0 if summary["billing"]["held_nusd"] == 0 else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fixture", action="store_true", help="Run fast offline VoicePipeline/TxVoicePipeline + SQLite verification")
    mode.add_argument("--live", action="store_true", help="Run live Chrome WebRTC v0-vs-v2 benchmark on calibration ledger")
    mode.add_argument("--reconcile", action="store_true", help="Settle pending Deepgram postings for admitted calls")
    mode.add_argument(
        "--check",
        nargs="?",
        const=str(DEFAULT_JOURNAL),
        metavar="ARCHIVE_DIR",
        help="Offline verifier reconstructing summary.json from archived SQLite and traces",
    )
    parser.add_argument("--batch", choices=("1", "2", "all"), default="all")
    parser.add_argument("--study-id", default=STUDY_ID)
    parser.add_argument("--archive-dir", type=Path, default=DEFAULT_JOURNAL)
    parser.add_argument("--summary-out", type=Path, default=DEFAULT_EVIDENCE_SUMMARY)
    parser.add_argument("--slots-out", type=Path)
    parser.add_argument("--frontend", type=Path, default=FRONT)
    parser.add_argument("--expect-plan")
    parser.add_argument("--posting-wait", type=int, default=120)
    args = parser.parse_args(argv)

    if args.check is not None:
        archive = Path(args.check).resolve()
        if archive == DEFAULT_JOURNAL.resolve() and args.summary_out.resolve() != DEFAULT_EVIDENCE_SUMMARY.resolve():
            archive = (
                args.archive_dir.resolve()
                if args.archive_dir != DEFAULT_JOURNAL
                else (ROOT / "results/local" / args.summary_out.parent.name)
            )
        summary = verify_archive(
            archive,
            summary_out=args.summary_out.resolve(),
            write_summary=False,
            slots_fallback=args.slots_out.resolve() if args.slots_out else None,
        )
        print(
            json.dumps({
                "checked": True,
                "observed_calls": summary["observed_calls"],
                "by_version": summary["by_version"],
                "paired_concordance": summary["paired_concordance"],
            })
        )
        return 0

    if args.fixture:
        if args.archive_dir == DEFAULT_JOURNAL:
            with tempfile.TemporaryDirectory(prefix="misbehaving-v2-fixture-") as tmp:
                tmp_path = Path(tmp)
                summary_path = tmp_path / "summary.json"
                summary = asyncio.run(_run_fixture_cohort(tmp_path / "archive", batch=args.batch, summary_out=summary_path))
                verify_archive(tmp_path / "archive", summary_out=summary_path, write_summary=False)
        else:
            archive = args.archive_dir.resolve()
            summary_path = args.summary_out.resolve()
            summary = asyncio.run(_run_fixture_cohort(archive, batch=args.batch, summary_out=summary_path))
            verify_archive(archive, summary_out=summary_path, write_summary=False)
        print(
            json.dumps({
                "fixture": True,
                "batch": args.batch,
                "observed_calls": summary["observed_calls"],
                "by_version": summary["by_version"],
                "by_class": summary["by_class"],
            })
        )
        return 0

    if args.reconcile:
        return reconcile_cohort(
            args.archive_dir.resolve(),
            batch=args.batch,
            posting_wait=args.posting_wait,
            summary_out=args.summary_out.resolve(),
            slots_out=args.slots_out.resolve() if args.slots_out else None,
        )

    plan, plan_sha = benchmark_plan(frontend=args.frontend.resolve(), fixture_mode=False, study_id=args.study_id)
    selected = select_slots(plan["slots"], args.batch)
    print(
        json.dumps({
            "study": args.study_id,
            "plan_sha256": plan_sha,
            "batch": args.batch,
            "selected_calls": len(selected),
            "batches": plan["batches"],
            "archive_dir": str(args.archive_dir.resolve()),
            "summary_out": str(args.summary_out.resolve()),
        }),
        flush=True,
    )
    if not args.live:
        if args.expect_plan and args.expect_plan != plan_sha:
            parser.error("The installed source or build differs from --expect-plan")
        return 0

    return run_live_cohort(
        args.archive_dir.resolve(),
        batch=args.batch,
        frontend=args.frontend.resolve(),
        expect_plan=args.expect_plan,
        posting_wait=args.posting_wait,
        summary_out=args.summary_out.resolve(),
        study_id=args.study_id,
        slots_out=args.slots_out.resolve() if args.slots_out else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
