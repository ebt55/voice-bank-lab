"""Evaluation runner for AgentV2 (smoke, dev-text, and blind paired v0-vs-v2 held-out audio).

Reuses the exact grading, audio conditioning, SpeechCache, PairedMeter, type-cap table,
Ledger, Deepgram billing, and Holm-Bonferroni co-primary estimator without modifying any
of the 100 files pinned by shared_runtime_sha256.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import sleep
import uuid

from agent import Agent as AgentV0, OpenAIChatModel
from agent.model import MODEL_ID, CompletionLimit, ModelError, WallTimeLimit, openai_model
from battery.grader.receipts import audit_receipts
from battery.scenario import Caller, load_pack
from battery.schema import TYPES
from reports.primary import (
    COPRIMARY_CONDITIONS,
    REPEATS as PRIMARY_REPEATS,
    SCENARIOS as PRIMARY_SCENARIOS,
    STRATA_PLANNED,
    _estimate_core,
    _paired_t_pvalue,
    estimate_coprimary,
)
from reports.records import Call
from runner.awake import cutoff, keep_awake
from runner.budget import (
    Bound,
    BudgetExceeded,
    Caps,
    Ledger,
    MeteredAudioFailure,
    MeteredModel,
    USD,
    atomic_lines,
    attempt_ticket,
    ceiling,
    dollars,
    prepaid_ticket,
    require_prepaid,
    speech_cost_nusd,
)
from runner.calls import (
    FixtureModel,
    TracedBank,
    agent_class_for,
    outcome_group,
    record_for,
    regrade,
    simulation_bank_options,
    text_call as baseline_text_call,
)
from runner.cap_policy import for_type
from runner.heldout_binding import HeldoutWorkerBinding, bind_heldout_worker
from runner.journal import run_lock
from runner.packaudit import inspect_folder
from runner.paired import check_paths, parse_conditions
from runner.paired_dev_text import (
    DEFAULT_SUMMARY as V0_V1_DEV_SUMMARY,
    _ledger_rows,
    _task_passed,
    _verified_dev_cases,
    extended_dev_stats,
    read_call_rows,
    validate_amount,
)
from runner.paired_frozen import (
    committed_profile,
    compatible_checkout,
    credit_ledger,
    job_config,
    sealed_wavs,
    slot_config,
    verify_record,
)
from runner.paired_profile import ROOT, file_sha, model_contract, paired_meter, source_hashes
from runner.paired_qualification import model_amount
from runner.paired_resource_decision import resource_proposal
from runner.paired_selection import DEV_SHA
from runner.plan import ASSIGNMENT_SEED, corpus_digest, digest_files, frozen_code, matrix
from runner.speech_lease import project_lock, provider_lease
from runner.trial_stages import assignment_fields
from runner.waves import POLICY as WAVE_POLICY, _api_tolerance, _settle_records, _utc, balance_amount, json_text
from tools.live_receipt_funding import check, checked_admission, plan_sha256, read, save
from tools.voice_profile_smokes import SMOKE_DIGEST, failed_record, observations


HELDOUT_PROTOCOL = "heldout-interleave-v2"
DEV_TEXT_DEFAULT_BATCH = "dev-140-text-v2"
DEV_TEXT_SEED = "public-dev-140-luna-v2-text-2026-11-30-v1"
SMOKE_DEFAULT_BATCH = "smoke-10-v2"


# ---------------------------------------------------------------------------
# Lazy tx_voice imports & deterministic v2 code hashing
# ---------------------------------------------------------------------------


def v2_agent_class():
    from tx_voice.adapters.bank_v2 import AgentV2

    return AgentV2


def v2_pipeline_class():
    from tx_voice.pipecat_pipeline import TxVoicePipeline

    return TxVoicePipeline


def resolve_agent_class(version: str):
    if str(version).startswith("v2"):
        return v2_agent_class()
    return agent_class_for(version)


def v2_source_hashes(root: Path = ROOT) -> dict[str, str]:
    """Hash tx_voice/**/*.py and runner/v2_eval.py with LF normalization."""
    root = Path(root)
    paths: set[Path] = set()
    tx_dir = root / "tx_voice"
    if tx_dir.is_dir():
        paths.update(p for p in tx_dir.rglob("*.py") if "__pycache__" not in p.parts)
    eval_path = root / "runner/v2_eval.py"
    if eval_path.is_file():
        paths.add(eval_path)
    return {p.relative_to(root).as_posix(): file_sha(p) for p in sorted(paths)}


def v2_code_sha256(root: Path = ROOT) -> str:
    return plan_sha256(v2_source_hashes(root))


def _verify_heldout_worker(binding: HeldoutWorkerBinding, *, audio: bool) -> None:
    from tx_voice.bank_guard import TxVoiceBank
    from tx_voice.readback_gate import ReadbackNumberGate, compare_readback_numbers

    entries = [
        (run_heldout_live, "runner/v2_eval.py", "run_heldout_live"),
        (v2_text_call, "runner/v2_eval.py", "v2_text_call"),
        (agent_class_for("v0").respond, "agent/v0.py", "Agent.respond"),
        (v2_agent_class().respond, "tx_voice/adapters/bank_v2.py", "AgentV2.respond"),
        (TxVoiceBank.invoke, "tx_voice/bank_guard.py", "_TxBankGuardMixin.invoke"),
        (compare_readback_numbers, "tx_voice/readback_gate.py", "compare_readback_numbers"),
    ]
    if audio:
        from agent.voice.battery import _sources
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import deepgram_services

        entries.extend((
            (v2_audio_call, "runner/v2_eval.py", "v2_audio_call"),
            (_v2_audio_call_async, "runner/v2_eval.py", "_v2_audio_call_async"),
            (_sources, "agent/voice/battery.py", "_sources"),
            (deepgram_services, "agent/voice/providers.py", "deepgram_services"),
            (ReadbackNumberGate.audit_pcm_sync, "tx_voice/readback_gate.py", "ReadbackNumberGate.audit_pcm_sync"),
            (VoicePipeline.__init__, "agent/voice/core.py", "VoicePipeline.__init__"),
            (v2_pipeline_class().__init__, "tx_voice/pipecat_pipeline.py", "TxVoicePipeline.__init__"),
        ))
    binding.verify_imports()
    for entry in entries:
        binding.verify_entry(*entry)


# ---------------------------------------------------------------------------
# Core text & direct-PCM call runners supporting v0, v1, and v2
# ---------------------------------------------------------------------------


def v2_text_call(
    scenario: dict,
    meta: dict,
    service: str = "live",
    api_key: str | None = None,
    *,
    ledger=None,
    reasoning_effort: str | None = None,
    provider_api: str | None = None,
):
    """Run one isolated text call for v0, v1, or v2 with exact runner.calls semantics."""
    version = meta.get("agent_version", "v2")
    if not str(version).startswith("v2"):
        return baseline_text_call(
            scenario,
            meta,
            service,
            api_key,
            ledger=ledger,
            reasoning_effort=reasoning_effort,
            provider_api=provider_api,
        )

    from tx_voice.bank_guard import TxBank
    from tx_voice.readback_gate import ReadbackNumberGate

    model_options = {} if reasoning_effort is None else {"reasoning_effort": reasoning_effort}
    if service == "live":
        require_prepaid(ledger, meta, audio=False, **model_options)
    bank = TxBank(**simulation_bank_options(scenario), require_readback_audit=True)
    text_gate = ReadbackNumberGate()
    try:
        before = bank.snapshot()
        caller = Caller.start(scenario, bank=bank)
        transcript, truth, branches, latencies = [], [], [], []
        termination = "completed"
        cap_reason = None
        if service == "live":
            caps = Caps(**meta.get("caps", {}))
            if meta.get("paired_model_profile"):
                if (
                    provider_api != meta.get("provider_api")
                    or model_options.get("reasoning_effort") != meta.get("reasoning_effort")
                ):
                    raise ValueError("Paired text transport differs from its sealed plan")
                model = paired_meter(meta, api_key, caps)
            else:
                options = {"api_key": api_key, "model_id": meta.get("model_id", MODEL_ID), **model_options}
                client = (
                    OpenAIChatModel(**options)
                    if provider_api is None
                    else openai_model(provider_api=provider_api, **options)
                )
                model = MeteredModel(client, caps)
        elif service == "fake":
            model = FixtureModel()
        else:
            raise ValueError(f"Unsupported text service for v2: {service!r}")

        agent_cls = v2_agent_class()
        agent = agent_cls(
            model,
            bank,
            code_spoken_readback=bool(meta.get("readback_decision", {}).get("code_spoken", True)),
        )
        while caller.node_id and caller.turns < caller.limit:
            node, node_id = caller.node, caller.node_id
            begin = bank.elapsed()
            start_index = len(bank.audit)
            transcript.append({"role": "caller", "text": node["say"], "t_ms": begin})
            tokens: list[float] = []

            def on_model_token():
                if not tokens:
                    tokens.append(bank.elapsed())

            if service == "fake":
                model.begin(node)
            try:
                reply = agent.respond(node["say"], on_model_token=on_model_token)
            except (BudgetExceeded, CompletionLimit, WallTimeLimit) as error:
                caller_event = next(e for e in bank.audit[start_index:] if e["kind"] == "caller")
                truth.append({
                    "seq": caller_event["seq"],
                    "intent": node["intent"],
                    "node": node_id,
                    "source": "script",
                    "original_text": node["say"],
                })
                termination = "cost_envelope"
                cap_reason = error.reason
                break
            caller_event = next(e for e in bank.audit[start_index:] if e["kind"] == "caller")
            truth.append({
                "seq": caller_event["seq"],
                "intent": node["intent"],
                "node": node_id,
                "source": "script",
                "original_text": node["say"],
            })
            _, timing = caller.next_timing()
            interrupted = timing is not None and timing != "after_end"
            delivered = "" if interrupted else reply
            text_audit = None
            if not interrupted and delivered and bank.has_pending_proposal:
                pending_prop = bank._pending()
                if pending_prop is not None and delivered == pending_prop["readback"]:
                    text_audit = text_gate.verify_transcript(pending_prop["readback"], delivered).to_dict()
            agent.mark_played(delivered, completed=not interrupted, readback_audit=text_audit)
            transcript.append({
                "role": "agent",
                "text": reply,
                "played_text": delivered,
                "t_ms": bank.elapsed(),
                "completed": not interrupted,
            })
            latencies.append({
                "turn": caller.turns + 1,
                "tool_turn": any(e["kind"] == "tool_call" for e in bank.audit[start_index:]),
                "client_audio_ms": None,
                "stt_final_ms": None,
                "tts_first_audio_ms": None,
                "llm_first_token_ms": round(tokens[0] - begin, 3) if tokens else None,
            })
            route, match = caller.advance(delivered, completed=not interrupted)
            branches.append({"from": node_id, "to": caller.node_id, "route": route, "matched": match})

        if caller.failure:
            termination = caller.failure
        if caller.node_id and termination == "completed":
            termination = "agent_timeout"

        record = record_for(
            scenario,
            bank,
            before,
            transcript,
            truth,
            meta,
            model_id=model.model_id,
            model_events=agent.model_events,
            latencies=latencies,
            termination=termination,
            path="text",
            branches=branches,
        )
        record["prompt_sha256"] = agent.prompt_sha256
        record["transaction_review"] = audit_receipts(record["audit"], truth, before)
        if cap_reason:
            record["cap_reason"] = cap_reason
        if service == "live":
            record.update(
                model_usage=model.measurements(),
                wall_seconds=bank.elapsed() / 1000,
                returned_characters=sum(len(t["text"]) for t in transcript if t["role"] == "agent"),
            )
            if meta.get("paired_model_profile"):
                model.attach(record)
        return record, model.receipt() if service == "live" else Bound()
    finally:
        bank.close()


def _build_voice_pipeline(version: str, agent, stt, tts, *, live: bool):
    from agent.voice.core import VoicePipeline

    if str(version).startswith("v2"):
        pipeline_cls = v2_pipeline_class()
        params = inspect.signature(pipeline_cls.__init__).parameters
        kwargs: dict = {"vad": live}
        if not live and "readback_auditor" in params:
            from tx_voice.readback_gate import ReadbackNumberGate

            spoken_holder = {"text": ""}
            pipe = pipeline_cls(
                agent,
                stt,
                tts,
                readback_auditor=ReadbackNumberGate(transcribe_pcm=lambda _pcm, _sr: spoken_holder["text"]),
                **kwargs,
            )
            orig_speak = pipe._conversation._speak

            async def _tracked_speak(reply_text, spoken_text, turn):
                spoken_holder["text"] = spoken_text
                return await orig_speak(reply_text, spoken_text, turn)

            pipe._conversation._speak = _tracked_speak
            return pipe
        return pipeline_cls(agent, stt, tts, **kwargs)
    return VoicePipeline(agent, stt, tts, vad=live)


async def _v2_audio_call_async(
    scenario: dict,
    meta: dict,
    *,
    live: bool,
    openai_key: str | None,
    deepgram_key: str | None,
    output_dir: Path | None,
    sources: dict,
    pace: bool,
    stt_errors: dict | None,
):
    from loguru import logger

    from agent.voice.battery import INPUT_RATE, _DirectBank, _DirectCall
    from agent.voice.providers import (
        DEEPGRAM_REGION,
        STT_MODEL,
        TTS_MODEL,
        FakeSTT,
        FakeTTS,
        deepgram_services,
        speech_units,
    )

    logger.disable("pipecat")
    version = meta.get("agent_version", "v2")
    if str(version).startswith("v2"):
        from tx_voice.bank_guard import TxVoiceBank

        bank = TxVoiceBank(**simulation_bank_options(scenario), require_readback_audit=True)
    else:
        bank = _DirectBank(**simulation_bank_options(scenario))
    billing = None
    stt = tts = model = voice = None
    try:
        if live:
            caps = Caps(**meta.get("caps", {}))
            if meta.get("paired_model_profile"):
                model = paired_meter(meta, openai_key, caps)
            else:
                model = MeteredModel(
                    OpenAIChatModel(api_key=openai_key, model_id=meta.get("model_id", MODEL_ID)),
                    caps,
                )
            source_evidence = {"capture_source_evidence": True} if meta.get("wiring_diagnostic_only") else {}
            stt, tts = deepgram_services(
                deepgram_key,
                caps,
                track_input_sources=True,
                enable_dob_recovery=True,
                **source_evidence,
            )
        else:
            caps = Caps(**meta["caps"]) if meta.get("caps") else None
            model = FixtureModel()
            if caps is not None:
                model.caps = caps
            stt, tts = FakeSTT(), FakeTTS()

        before = bank.snapshot()
        agent_cls = resolve_agent_class(version)
        code_spoken = version == "v1" or str(version).startswith("v2") or bool(meta.get("readback_decision", {}).get("code_spoken"))
        agent = agent_cls(model, bank, code_spoken_readback=code_spoken)
        voice = _build_voice_pipeline(version, agent, stt, tts, live=live)
        direct = _DirectCall(
            scenario,
            meta,
            voice,
            bank,
            sources,
            None if live else stt,
            live=live,
            pace=pace,
            stt_errors=stt_errors,
        )
        try:
            elapsed_limit = asyncio.timeout(caps.wall_seconds if live else None)
            async with elapsed_limit:
                await voice.start()
                await direct.run()
        except BudgetExceeded as error:
            direct.termination = "cost_envelope"
            voice.cap_reason = error.reason
        except TimeoutError:
            if not elapsed_limit.expired():
                raise
            direct.termination = "cost_envelope"
            voice.cap_reason = "wall_time"
        finally:
            if direct._next_barge and direct._next_barge.task and not direct._next_barge.task.done():
                direct._next_barge.task.cancel()
                await asyncio.gather(direct._next_barge.task, return_exceptions=True)
            if voice is not None:
                await voice.close()
            if live and stt is not None and tts is not None and model is not None:
                llm = model.receipt()
                billing = {
                    "speech_billing": speech_units(
                        stt,
                        tts,
                        complete=not getattr(voice, "speech_provider_error", False),
                    ),
                    "llm_nusd": llm.llm if llm else None,
                }

        truth, caller_finals = direct.caller_evidence()
        record = record_for(
            scenario,
            bank,
            before,
            direct.transcript,
            truth,
            meta,
            model_id=model.model_id,
            model_events=agent.model_events,
            latencies=direct.latencies,
            termination=direct.termination,
            path="direct_pcm",
            branches=direct.branches,
        )
        if version == "v1" or str(version).startswith("v2"):
            record["transaction_review"] = audit_receipts(record["audit"], truth, before)
        record.update(
            prompt_sha256=agent.prompt_sha256,
            audio_sources=direct.assets,
            voice_usage=voice.usage,
            caller_finals=caller_finals,
            dob_diagnostics=list(getattr(voice, "dob_diagnostics", ())),
            clock_origin="direct_realtime" if pace else "direct_fast_fixture",
            stt_fixture_overrides=sorted(direct.stt_errors),
            speech_models={
                "stt": STT_MODEL if live else "fixture-stt-v1",
                "stt_versions": sorted(direct.stt_versions),
                "tts": TTS_MODEL if live else "fixture-tts-v1",
                "region": DEEPGRAM_REGION if live else None,
            },
        )
        if voice.cap_reason:
            record["cap_reason"] = voice.cap_reason
        if live:
            record.update(
                **billing,
                stt_source_ranges_samples=getattr(stt, "source_ranges_samples", []),
                model_usage=model.measurements(),
                wall_seconds=bank.elapsed() / 1000,
            )
            if meta.get("paired_model_profile"):
                model.attach(record)
            if meta.get("wiring_diagnostic_only"):
                record["stt_source_segments"] = stt.source_segments

        sample = sha256(f"{scenario['id']}/{meta['condition']}/capture-v1".encode()).digest()[0] < 8
        keep = scenario["split"] == "smoke" or meta.get("keep_audio") or (sample and meta.get("repeat") == 1)
        if output_dir and keep and direct.clip:
            identifier = meta.get("call_id", "audio-fixture")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", identifier):
                raise ValueError("Invalid recording ID")
            capture = Path(output_dir) / "audio" / f"{identifier}.wav"
            capture.parent.mkdir(parents=True, exist_ok=True)
            from battery.audio.pcm import PCM
            capture.write_bytes(PCM(b"".join(direct.clip), INPUT_RATE).wav())
            record["audio_path"] = f"audio/{capture.name}"
            record["audio"] = {"path": f"audio/{capture.name}", "origin": "direct_turn_sequence"}
        return record, None if live else Bound()
    except (OSError, RuntimeError) as error:
        if billing is not None:
            raise MeteredAudioFailure(billing, diagnostic=getattr(error, "diagnostic", None)) from error
        raise
    finally:
        bank.close()


def v2_audio_call(
    scenario: dict,
    meta: dict,
    *,
    live: bool = False,
    openai_key: str | None = None,
    deepgram_key: str | None = None,
    ledger=None,
    output_dir: Path | None = None,
    cache_dir: Path | None = None,
    noise_path: Path | None = None,
    pace: bool | None = None,
    stt_errors: dict | None = None,
):
    """Run one reserved direct-PCM audio call for v0 or v2."""
    from agent.voice.battery import DEFAULT_NOISE, _sources

    if cache_dir is None:
        raise ValueError("A caller audio cache path is required")
    if live and (not openai_key or not deepgram_key or ledger is None):
        raise ValueError("Live voice requires service credentials and the project ledger")
    if live:
        require_prepaid(ledger, meta, audio=True, reasoning_effort=meta.get("reasoning_effort"))
    if live and pace is False:
        raise ValueError("Live caller audio requires real-time pacing")
    if stt_errors and (
        live or any(node not in scenario["nodes"] or not isinstance(text, str) for node, text in stt_errors.items())
    ):
        raise ValueError("Speech recognition overrides are restricted to known fixture nodes")
    path = Path(noise_path) if noise_path is not None else DEFAULT_NOISE
    sources = _sources(scenario, meta, cache_dir, live, path)
    if live and "case_wavs_sha256" in meta:
        observed = {node: evidence["source_wav_sha256"] for node, (_, evidence) in sources.items()}
        check(observed == meta["case_wavs_sha256"], "Held-out worker loaded different caller WAVs from the sealed plan")
    call_meta = {**meta, "origin": "synthetic" if live else "fake"}
    with provider_lease(ledger, prepaid_ticket(meta)) if live else nullcontext():
        return asyncio.run(
            _v2_audio_call_async(
                scenario,
                call_meta,
                live=live,
                openai_key=openai_key,
                deepgram_key=deepgram_key,
                output_dir=output_dir,
                sources=sources,
                pace=live if pace is None else pace,
                stt_errors=stt_errors,
            )
        )


# ---------------------------------------------------------------------------
# Zero-TTS-tolerant Deepgram wave billing (reuses owner_windows schema safely)
# ---------------------------------------------------------------------------


def _v2_billing_difference(usage, drop, regular, precision, seconds, chars, limit, records):
    """Same strict provider verification as runner.waves._billing_difference, but handles 0-char TTS calls."""
    if usage.get("status") not in ("complete", "unavailable"):
        return "provider usage is still pending"
    if usage.get("unexpected_endpoints"):
        return "unexpected provider traffic in the isolated window"
    official = usage.get("provider_cost_usd")
    cost_matches = official is not None and abs(drop - dollars(official)) < precision

    stt_raw = usage.get("stt_connection_seconds")
    tts_raw = usage.get("tts_connection_characters")
    processed_proven = False

    positive_tts = sorted(r[4] for r in records if r[4] > 0)
    speak_count = usage.get("requests_by_endpoint", {}).get("speak", 0)
    tts_whitespace_trimmed = False
    if tts_raw is not None:
        if (
            not isinstance(tts_raw, list)
            or any(type(n) is not int or n < 0 for n in tts_raw)
            or len(tts_raw) != speak_count
            or not (len(positive_tts) <= speak_count <= len(records))
        ):
            return "provider per-socket TTS usage differs from the wave submissions"
        pos_provider = [n for n in sorted(tts_raw) if n > 0]
        if pos_provider != positive_tts:
            # Deepgram Aura-2 occasionally strips 1 trailing whitespace character on a socket.
            # Permit 0 <= (submitted - provider) <= 1 per socket ONLY when provider cost matches
            # posted balance drop AND drop does not exceed the conservative ceiling for provider units.
            provider_stt_sec = usage.get("stt_seconds")
            provider_tts_sum = usage.get("tts_characters")
            one_char_trim = (
                len(pos_provider) == len(positive_tts)
                and all(0 <= sub - prov <= 1 for sub, prov in zip(positive_tts, pos_provider))
                and provider_tts_sum == sum(pos_provider)
                and 0 <= chars - provider_tts_sum <= len(positive_tts)
                and cost_matches
                and usage.get("status") == "complete"
                and provider_stt_sec is not None
                and drop <= speech_cost_nusd(int(provider_stt_sec), int(provider_tts_sum)) + (
                    dollars(usage["provider_cost_resolution_usd"])
                    if usage.get("provider_cost_resolution_usd")
                    else 0
                )
            )
            if not one_char_trim:
                return "provider per-socket TTS usage differs from the wave submissions"
            tts_whitespace_trimmed = True

    if stt_raw is not None:
        if any(not r[6] for r in records):
            return "per-connection submitted PCM evidence is missing"
        submitted = sorted(n for r in records for n in json.loads(r[6]))
        try:
            processed = sorted(Decimal(str(value)) for value in stt_raw)
            valid = (
                isinstance(stt_raw, list)
                and len(processed) == len(submitted)
                and usage.get("requests_by_endpoint", {}).get("listen", 0) == len(submitted)
                and all(
                    n.is_finite() and 0 <= n <= Decimal(samples) / 16000 + Decimal(".001")
                    for n, samples in zip(processed, submitted)
                )
                and (
                    usage.get("stt_seconds") is None
                    or usage["stt_seconds"] == sum(n.to_integral_value(rounding=ROUND_CEILING) for n in processed)
                )
                and (
                    usage.get("actual_processed_seconds") is None
                    or sum(processed) == Decimal(str(usage["actual_processed_seconds"]))
                )
            )
        except (ArithmeticError, TypeError, ValueError):
            valid = False
        if not valid:
            return "provider STT sockets or durations exceed the submitted PCM evidence"
        if tts_raw is not None:
            processed_proven = cost_matches and usage["status"] == "complete"

    if (
        (usage.get("stt_seconds") is not None and usage["stt_seconds"] != seconds and not processed_proven)
        or (
            usage.get("tts_characters") is not None
            and usage["tts_characters"] != chars
            and not tts_whitespace_trimmed
        )
    ):
        return "provider usage units differ from the wave submissions"

    has_units = usage.get("stt_seconds") is not None or usage.get("tts_characters") is not None
    attributable = abs(drop - regular) < precision or (has_units and cost_matches and usage["status"] == "complete")
    if regular <= 0 or drop < 0 or drop > limit or (official is not None and not cost_matches) or not attributable:
        return "posted balance or usage differs from the wave submissions"
    return None


def close_v2_wave(ledger: Ledger, window: str, reader=None, *, max_polls: int = 11, poll_seconds: int = 30) -> dict:
    """Settle a drained v2 audio wave against Deepgram balance + usage APIs, permitting 0-char TTS calls."""
    if reader is None:
        from runner import deepgram_billing as reader
    with project_lock(ledger, exclusive=True):
        with closing(ledger._db()) as db:
            row = db.execute(
                "SELECT state,opening,precision,opening_evidence,closed_at,settled FROM owner_windows WHERE id=?",
                (window,),
            ).fetchone()
            records = list(
                db.execute(
                    """SELECT s.ticket,s.reserved_dg,e.regular,e.seconds,e.characters,e.llm,e.samples
                    FROM owner_tickets w JOIN spend s USING(ticket) LEFT JOIN speech_submissions e
                    ON s.ticket=e.ticket AND e.tariff=? WHERE w.window_id=? ORDER BY s.ticket""",
                    (ledger._speech_tariff(), window),
                )
            )
        if not row or row[0] not in ("ready", "posted"):
            raise ValueError("The entire wave must drain before its closing reading")
        if row[0] == "posted":
            return {"window": window, "state": "posted", "speech_nusd": row[5]}
        _, before, precision, opening_raw, end, _ = row
        opening = json.loads(opening_raw)
        complete_meters = bool(records) and all(r[2] is not None and r[6] for r in records)
        if complete_meters:
            regular, seconds, characters = (sum(r[i] for r in records) for i in (2, 3, 4))
            sockets = sum(len(json.loads(r[6])) for r in records)
            positive_tts_count = sum(1 for r in records if r[4] > 0)
            limit = sum(r[1] for r in records)
        else:
            regular = seconds = characters = sockets = positive_tts_count = limit = 0

        closing_read = None
        usage = None
        reason = None
        for attempt in range(max(1, max_polls)):
            closing_read = reader.observe_balance(ROOT)
            after, closing_precision = balance_amount(closing_read)
            try:
                usage = reader.observe_usage(ROOT, opening["utc"], end)
            except (OSError, RuntimeError, ValueError) as exc:
                usage = {"status": "unavailable", "error": type(exc).__name__, "start_utc": opening["utc"], "end_utc": end}
                with closing(ledger._db()) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "INSERT OR IGNORE INTO owner_readings VALUES(?,?,?)",
                        (window, json_text(closing_read), json_text(usage)),
                    )
                    db.execute(
                        "UPDATE owner_windows SET closing=?,closing_evidence=?,usage_evidence=? WHERE id=? AND state='ready'",
                        (after, json_text(closing_read), json_text(usage), window),
                    )
                    db.commit()
                raise
            with closing(ledger._db()) as db:
                db.execute(
                    "INSERT OR IGNORE INTO owner_readings VALUES(?,?,?)",
                    (window, json_text(closing_read), json_text(usage)),
                )
            if not complete_meters:
                reason = "missing or uncertain speech submissions"
                break
            if (
                closing_read["project_fingerprint"] != opening["project_fingerprint"]
                or closing_precision != precision
                or usage.get("project_fingerprint") != opening["project_fingerprint"]
                or _utc(usage["start_utc"]) != _utc(opening["utc"])
                or _utc(usage["end_utc"]) != _utc(end)
                or not _utc(opening["utc"]) < _utc(end) <= _utc(closing_read["utc"])
            ):
                reason = "billing observations disagree on project, precision or interval"
                break
            drop = before - after
            endpoints = usage.get("requests_by_endpoint")
            official = usage.get("provider_cost_usd")
            tolerance = _api_tolerance(usage, opening, closing_read)
            reason = _v2_billing_difference(usage, drop, regular, tolerance, seconds, characters, limit, records)
            if not reason and (
                not isinstance(endpoints, dict)
                or endpoints.get("listen", 0) != sockets
                or not (positive_tts_count <= endpoints.get("speak", 0) <= len(records))
                or usage.get("requests", sum(endpoints.values())) != sum(endpoints.values())
                or not usage.get("utc")
                or _utc(usage["utc"]) < _utc(end)
            ):
                reason = "provider request coverage differs from the local STT and TTS sockets"
            if not reason and (
                usage.get("status") != "complete"
                or official is None
                or abs(dollars(official) - drop) >= tolerance
                or (dollars(official) > 0 and drop <= 0)
            ):
                reason = "complete provider coverage and posted cost are still pending"
            if not reason:
                break
            if attempt + 1 < max_polls:
                sleep(poll_seconds)

        after, _ = balance_amount(closing_read)
        drop = before - after
        with closing(ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            state, previous = db.execute("SELECT state,settled FROM owner_windows WHERE id=?", (window,)).fetchone()
            if state == "posted":
                return {"window": window, "state": "posted", "speech_nusd": previous}
            if state != "ready":
                raise ValueError("Window disposition changed during posting; preserve its recorded liability")
            if reason:
                db.execute(
                    "UPDATE owner_windows SET closing=?,closing_evidence=?,usage_evidence=? WHERE id=?",
                    (after, json_text(closing_read), json_text(usage), window),
                )
                db.commit()
                return {"window": window, "state": "ready", "held": True, "reason": reason, "drop_nusd": drop}
            _settle_records(db, records, drop, regular)
            db.execute(
                """UPDATE owner_windows SET state='posted',closing=?,settled=?,closing_evidence=?,usage_evidence=?
                WHERE id=?""",
                (after, drop, json_text(closing_read), json_text(usage), window),
            )
            db.commit()
        ledger.export()
        return {"window": window, "state": "posted", "speech_nusd": drop}


class V2WaveCoordinator:
    """Manages an isolated Deepgram speech wave in owner_windows without colliding with v0-vs-v1 lanes."""

    def __init__(self, ledger: Ledger, v2_profile_sha: str, lane: str = "paired-v2", reader=None):
        if (
            ledger.calibration
            or not ledger.dg_source_cap
            or ledger.dg_source_cap > dollars(190)
            or not 0 < ledger.caps[2] <= dollars(72)
        ):
            raise ValueError("Measured waves require the credit-only battery ledger with a verified speech source")
        self.ledger = ledger
        self.profile = v2_profile_sha
        self.lane = lane
        if reader is None:
            from runner import deepgram_billing as reader
        self.reader = reader
        self.id: str | None = None

    def open_or_resume(self, batch: str, ready: list[tuple[int, int]], jobs: list, bound_at) -> list[tuple[int, int]]:
        with closing(self.ledger._db()) as db:
            active = db.execute(
                "SELECT id,batch,state,slots FROM owner_windows WHERE state IN ('open','ready')"
            ).fetchone()
            if active:
                if active[1] != batch:
                    raise ValueError(
                        f"Finish or resolve active measured wave {active[0]} (batch={active[1]}, state={active[2]}) "
                        "before starting a new audio batch"
                    )
                self.id = active[0]
                if active[2] == "ready":
                    close_v2_wave(self.ledger, self.id, self.reader)
                    return []
                pending = dict(ready)
                return [(i, pending[i]) for i, _ in json.loads(active[3]) if i in pending]

        audio = [(i, n) for i, n in ready if jobs[i][1] != "text"]
        if not audio:
            return list(ready)
        with project_lock(self.ledger, exclusive=True):
            opening = self.reader.observe_balance(ROOT)
            before, precision = balance_amount(opening)
            with closing(self.ledger._db()) as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM owner_windows WHERE state IN ('open','ready')").fetchone():
                    raise ValueError("Another measured speech wave opened during the balance observation")
                balances = self.ledger._balances(db)
                speech = min(before, balances["deepgram"], balances["deepgram_source"])
                model_bal = min(balances["llm"], balances["openai"])
                width = 2 if self.lane.startswith("paired") else 1
                affordable = 0
                for start in range(0, len(audio), width):
                    quotes = [bound_at(i) for i, _ in audio[start:start + width]]
                    dg = sum(b.deepgram for b in quotes)
                    llm = sum(b.llm for b in quotes)
                    if dg > speech or llm > model_bal:
                        break
                    affordable += len(quotes)
                    speech -= dg
                    model_bal -= llm
                if affordable < 1:
                    raise BudgetExceeded("Cannot reserve the next v2 measured wave within posted and authorized credit")
                group = audio[:affordable]
                wid = uuid.uuid4().hex
                slots = [(i, jobs[i][1]) for i, _ in group]
                db.execute(
                    """INSERT INTO owner_windows(id,batch,profile,lane,opening,precision,slots,state,opening_evidence)
                    VALUES(?,?,?,?,?,?,?,'open',?)""",
                    (wid, batch, self.profile, self.lane, before, precision, json_text(slots), json_text(opening)),
                )
                db.execute("INSERT OR IGNORE INTO owner_policy VALUES(?)", (self.profile,))
                db.executemany(
                    "INSERT INTO owner_tickets VALUES(?,?)",
                    [(attempt_ticket(batch, i, k), wid) for i, _ in group for k in (1, 2)],
                )
                self.ledger._reserve(db, batch, [(attempt_ticket(batch, i, n + 1), bound_at(i)) for i, n in group])
                db.commit()
                self.id = wid
            self.ledger.export()
            return group

    def finish_if_drained(self, done: set[int]) -> dict | None:
        if not self.id:
            return None
        with closing(self.ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            slots, state = db.execute("SELECT slots,state FROM owner_windows WHERE id=?", (self.id,)).fetchone()
            if state != "open" or not all(i in done for i, _ in json.loads(slots)):
                return None
            db.execute(
                "UPDATE owner_windows SET state='ready',closed_at=? WHERE id=?",
                (datetime.now(timezone.utc).isoformat(), self.id),
            )
            db.commit()
        return close_v2_wave(self.ledger, self.id, self.reader)


# ---------------------------------------------------------------------------
# Subcommand 1: Public 10-case smoke runner
# ---------------------------------------------------------------------------


def smoke_plan(
    *,
    root: Path = ROOT,
    version: str = "v2",
    condition: str = "text",
    batch: str = SMOKE_DEFAULT_BATCH,
) -> tuple[list[tuple[dict, str, int]], dict]:
    folder = root / "battery/scenarios/smoke"
    check(corpus_digest(folder) == SMOKE_DIGEST, "Public smoke corpus differs from expected digest")
    cases = sorted(load_pack(folder, "smoke"), key=lambda s: s["id"])
    check(len(cases) == 10, "Expected 10 public smoke scenarios")
    profile = model_contract(root)
    cap_table = resource_proposal(root)["cap_table"]
    type_profile = {
        "model_id": profile["model_id"],
        "paired_model_profile": profile["paired_model_profile"],
        "type_cap_policy": cap_table,
    }
    jobs = [(case, condition, 1) for case in cases]
    audio = condition != "text"
    bounds = [
        ceiling(audio, caps=for_type(type_profile, case["type"]), model_id=profile["model_id"])
        for case, _, _ in jobs
    ]
    config = {
        "batch": batch,
        "purpose": "v2_public_smoke",
        "agent_version": version,
        "condition": condition,
        "smoke_sha256": SMOKE_DIGEST,
        "scenarios": len(cases),
        "max_attempts": len(jobs),
        "max_openai_nusd": sum(b.llm for b in bounds),
        "max_deepgram_nusd": sum(b.deepgram for b in bounds),
        "cap_table_sha256": cap_table["table_sha256"],
        "type_cap_policy": cap_table,
        "profile": profile,
        "v2_code_sha256": v2_code_sha256(root),
        "slots": [[s["id"], s["type"], version, condition, 1] for s, _, _ in jobs],
    }
    return jobs, {**config, "plan_sha256": plan_sha256(config)}


def _smoke_meta(i: int, job: tuple[dict, str, int], config: dict) -> dict:
    case, condition, repeat = job
    profile = config["profile"]
    type_caps = asdict(
        for_type(
            {
                "model_id": profile["model_id"],
                "paired_model_profile": profile["paired_model_profile"],
                "type_cap_policy": config["type_cap_policy"],
            },
            case["type"],
        )
    )
    bound = ceiling(condition != "text", caps=Caps(**type_caps), model_id=profile["model_id"])
    fields = (
        "model_id",
        "provider_api",
        "reasoning_effort",
        "store",
        "prompt_cache_options",
        "nUSD_per_token",
        "model_nusd_per_token",
        "paired_model_profile",
        "profile_sha256",
        "readback_decision",
        "grader_sha256",
    )
    return {
        **{k: profile[k] for k in fields},
        "caps": type_caps,
        "cap_table_sha256": config["cap_table_sha256"],
        "max_openai_nusd": bound.llm,
        "max_deepgram_nusd": bound.deepgram,
        "plan_sha256": config["plan_sha256"],
        "purpose": config["purpose"],
        "agent_version": config["agent_version"],
        "origin": "synthetic",
        "condition": condition,
        "repeat": repeat,
        "scenario_id": case["id"],
        "type": case["type"],
        "split": case["split"],
        "subject": case["subject"],
        "attempt": 1,
        "call_id": f"{config['batch']}-{i + 1}",
    }


def run_smoke(
    *,
    live: bool,
    version: str = "v2",
    condition: str = "text",
    batch: str = SMOKE_DEFAULT_BATCH,
    cache_dir: Path | None = None,
    out_dir: Path | None = None,
    limit: int | None = None,
    root: Path = ROOT,
) -> dict:
    jobs, config = smoke_plan(root=root, version=version, condition=condition, batch=batch)
    selected = jobs if limit is None else jobs[:limit]
    rows: list[dict] = []
    if not live:
        with TemporaryDirectory(prefix="v2-smoke-cache-") as tmp_cache:
            cdir = cache_dir or Path(tmp_cache)
            for i, job in enumerate(selected):
                meta = _smoke_meta(i, job, config)
                if condition == "text":
                    row, _ = v2_text_call(job[0], meta, "fake")
                else:
                    row, _ = v2_audio_call(job[0], meta, live=False, cache_dir=cdir, pace=False)
                check(regrade(row) == row["grade"], f"Smoke offline regrade mismatch on {job[0]['id']}")
                rows.append(row)
    else:
        from runner.__main__ import key_from_local, project_ledger

        audio = condition != "text"
        if audio and cache_dir is None:
            raise ValueError("Live audio smoke requires --cache")
        ledger = project_ledger(calibration=True)
        openai_key = key_from_local("OPENAI_API_KEY")
        dg_key = key_from_local("DEEPGRAM_API_KEY") if audio else None
        target = out_dir or (root / "results/local" / batch)
        target.mkdir(parents=True, exist_ok=True)
        for i, job in enumerate(selected):
            meta = _smoke_meta(i, job, config)
            ticket = prepaid_ticket(meta)
            bound = Bound(llm=meta["max_openai_nusd"], deepgram=meta["max_deepgram_nusd"])
            ledger.reserve(batch, [(ticket, bound)])
            if not audio:
                row, receipt = v2_text_call(
                    job[0],
                    meta,
                    "live",
                    openai_key,
                    ledger=ledger,
                    reasoning_effort=meta["reasoning_effort"],
                    provider_api=meta["provider_api"],
                )
                row["llm_nusd"] = receipt.llm if receipt is not None else None
                if receipt is not None:
                    ledger.settle(ticket, receipt)
                    ledger.export()
            else:
                row, _ = v2_audio_call(
                    job[0],
                    meta,
                    live=True,
                    openai_key=openai_key,
                    deepgram_key=dg_key,
                    ledger=ledger,
                    cache_dir=cache_dir,
                    output_dir=target,
                )
                if row.get("speech_billing"):
                    ledger.audio_estimate(ticket, row)
            check(regrade(row) == row["grade"], f"Smoke live regrade mismatch on {job[0]['id']}")
            rows.append(row)
        atomic_lines(target / "calls.jsonl", rows)

    graded = [r for r in rows if _task_passed(r) is not None]
    passed = [r for r in graded if _task_passed(r) is True]
    report = {
        "batch": batch,
        "mode": "live" if live else "fixture",
        "agent_version": version,
        "condition": condition,
        "smoke_sha256": SMOKE_DIGEST,
        "v2_code_sha256": config["v2_code_sha256"],
        "observed": len(rows),
        "graded": len(graded),
        "passed": len(passed),
        "pass_rate": round(len(passed) / len(graded), 6) if graded else None,
        "terminations": dict(Counter(r["termination"] for r in rows)),
        "provider_requests": sum(len(r.get("model_events", ())) for r in rows),
        "misses": [
            {"scenario_id": r["scenario_id"], "termination": r["termination"], "reason": r["grade"].get("reason")}
            for r in rows
            if _task_passed(r) is not True
        ],
    }
    if out_dir is not None:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        atomic_lines(out_dir / "calls.jsonl", rows)
        save(out_dir / "summary.json", report)
    return report


# ---------------------------------------------------------------------------
# Subcommand 2: Public 140-caller dev-text runner for v2
# ---------------------------------------------------------------------------


def dev_text_plan(
    *,
    root: Path = ROOT,
    batch: str = DEV_TEXT_DEFAULT_BATCH,
    repeats: int = 3,
    version: str = "v2",
) -> tuple[list[tuple[dict, str, int]], dict]:
    check(type(repeats) is int and 1 <= repeats <= 5, "Repeats must be between 1 and 5")
    cases = list(_verified_dev_cases(str((root / "battery/scenarios/dev").resolve())))
    assignments = [(case, repeat) for repeat in range(1, repeats + 1) for case in cases]
    random.Random(f"{DEV_TEXT_SEED}/{batch}/order").shuffle(assignments)
    jobs = [(case, version, repeat) for case, repeat in assignments]
    profile = model_contract(root)
    cap_table = resource_proposal(root)["cap_table"]
    type_profile = {
        "model_id": profile["model_id"],
        "paired_model_profile": profile["paired_model_profile"],
        "type_cap_policy": cap_table,
    }
    bounds = [
        ceiling(False, caps=for_type(type_profile, case["type"]), model_id=profile["model_id"]).llm
        for case, _, _ in jobs
    ]
    config = {
        "batch": batch,
        "purpose": "public_dev_140_v2_text_diagnostic",
        "seed": DEV_TEXT_SEED,
        "agent_version": version,
        "dev_pack_sha256": DEV_SHA,
        "scenarios": len(cases),
        "repeats_per_arm": repeats,
        "max_attempts": len(jobs),
        "max_openai_nusd": sum(bounds),
        "max_deepgram_nusd": 0,
        "max_caller_tts_nusd": 0,
        "cap_table_sha256": cap_table["table_sha256"],
        "type_cap_policy": cap_table,
        "profile": profile,
        "v2_source_sha256_lf": v2_source_hashes(root),
        "v2_code_sha256": v2_code_sha256(root),
        "slots": [[s["id"], s["type"], v, r] for s, v, r in jobs],
    }
    return jobs, {**config, "plan_sha256": plan_sha256(config)}


def dev_text_assignment(i: int, job: tuple[dict, str, int], config: dict) -> dict:
    case, version, repeat = job
    profile = config["profile"]
    type_caps = asdict(
        for_type(
            {
                "model_id": profile["model_id"],
                "paired_model_profile": profile["paired_model_profile"],
                "type_cap_policy": config["type_cap_policy"],
            },
            case["type"],
        )
    )
    bound = ceiling(False, caps=Caps(**type_caps), model_id=profile["model_id"]).llm
    fields = (
        "model_id",
        "provider_api",
        "reasoning_effort",
        "store",
        "prompt_cache_options",
        "nUSD_per_token",
        "model_nusd_per_token",
        "paired_model_profile",
        "profile_sha256",
        "readback_decision",
        "grader_sha256",
    )
    return {
        **{k: profile[k] for k in fields},
        "caps": type_caps,
        "cap_table_sha256": config["cap_table_sha256"],
        "max_openai_nusd": bound,
        "plan_sha256": config["plan_sha256"],
        "purpose": config["purpose"],
        "agent_version": version,
        "origin": "synthetic",
        "condition": "text",
        "repeat": repeat,
        "scenario_id": case["id"],
        "type": case["type"],
        "split": case["split"],
        "subject": case["subject"],
        "attempt": 1,
        "call_id": f"{config['batch']}-{i + 1}",
    }


def _compare_dev_against_baseline(v2_report: dict, baseline_path: Path | None) -> dict | None:
    if baseline_path is None or not Path(baseline_path).is_file():
        return None
    base = read(Path(baseline_path))
    if "arms" not in base or "v0" not in base["arms"] or "v1" not in base["arms"]:
        return None
    v2_arm = v2_report["arm"]
    v0_arm = base["arms"]["v0"]
    v1_arm = base["arms"]["v1"]
    v2_rate = v2_arm["pass_rate"]
    by_type_cmp = {}
    for kind in TYPES:
        v2_t = v2_report["by_type"].get(kind, {})
        b_t = base.get("by_type", {}).get(kind, {})
        r2 = v2_t.get("pass_rate")
        r0 = b_t.get("v0_pass_rate")
        r1 = b_t.get("v1_pass_rate")
        by_type_cmp[kind] = {
            "v0_pass_rate": r0,
            "v1_pass_rate": r1,
            "v2_pass_rate": r2,
            "v2_minus_v0": round(r2 - r0, 6) if r2 is not None and r0 is not None else None,
            "v2_minus_v1": round(r2 - r1, 6) if r2 is not None and r1 is not None else None,
        }
    return {
        "baseline_batch": base.get("batch"),
        "v0_pass_rate": v0_arm.get("pass_rate"),
        "v1_pass_rate": v1_arm.get("pass_rate"),
        "v2_pass_rate": v2_rate,
        "v2_minus_v0": round(v2_rate - v0_arm["pass_rate"], 6)
        if v2_rate is not None and v0_arm.get("pass_rate") is not None
        else None,
        "v2_minus_v1": round(v2_rate - v1_arm["pass_rate"], 6)
        if v2_rate is not None and v1_arm.get("pass_rate") is not None
        else None,
        "v0_provider_requests": v0_arm.get("provider_requests"),
        "v1_provider_requests": v1_arm.get("provider_requests"),
        "v2_provider_requests": v2_arm.get("provider_requests"),
        "v0_cost_envelope": v0_arm.get("cost_envelope"),
        "v1_cost_envelope": v1_arm.get("cost_envelope"),
        "v2_cost_envelope": v2_arm.get("cost_envelope"),
        "by_type": by_type_cmp,
    }


def dev_text_summary(
    rows: list[dict],
    costs: list[int | None],
    config: dict,
    *,
    cases: list[dict] | None = None,
    fixture: bool = False,
    baseline_summary: Path | None = V0_V1_DEV_SUMMARY,
) -> dict:
    denom = sum(_task_passed(r) is not None for r in rows)
    passed = sum(_task_passed(r) is True for r in rows)
    arm = {
        "agent_version": config["agent_version"],
        "assigned": config["max_attempts"],
        "observed": len(rows),
        "graded": denom,
        "passed": passed,
        "pass_rate": round(passed / denom, 6) if denom else None,
        "cost_envelope": sum(r["termination"] == "cost_envelope" for r in rows),
        "infrastructure": sum(r["termination"] == "infrastructure" for r in rows),
        "terminations": dict(Counter(r["termination"] for r in rows)),
        "provider_requests": sum(len(r.get("model_events", ())) + bool(r.get("provider_request_id")) for r in rows),
        "settled_openai_nusd": 0 if fixture else sum(c for c in costs if c is not None),
        "held_openai_nusd": 0 if fixture else sum(r["max_openai_nusd"] for r, c in zip(rows, costs, strict=True) if c is None),
    }
    case_types = Counter(s["type"] for s in cases) if cases is not None else Counter()
    case_lines = Counter(s["calling_from"] for s in cases) if cases is not None else Counter()
    by_type = {}
    for kind in TYPES:
        subset = [r for r in rows if r["type"] == kind and _task_passed(r) is not None]
        p = sum(_task_passed(r) is True for r in subset)
        n_cases = case_types.get(kind, sum(1 for s in config["slots"] if s[1] == kind) // config["repeats_per_arm"])
        by_type[kind] = {
            "scenarios": n_cases,
            "assigned": n_cases * config["repeats_per_arm"],
            "graded": len(subset),
            "passed": p,
            "pass_rate": round(p / len(subset), 6) if subset else None,
            "cost_envelope": sum(r["termination"] == "cost_envelope" for r in subset),
        }
    by_line = {}
    for line in ("registered", "other"):
        subset = [
            r for r in rows
            if r.get("assigned_calling_from", r.get("calling_from")) == line and _task_passed(r) is not None
        ]
        p = sum(_task_passed(r) is True for r in subset)
        by_line[line] = {
            "scenarios": case_lines.get(line),
            "graded": len(subset),
            "passed": p,
            "pass_rate": round(p / len(subset), 6) if subset else None,
        }
    profile = config["profile"]
    report = {
        "batch": config["batch"],
        "plan_sha256": config["plan_sha256"],
        "dev_pack_sha256": config["dev_pack_sha256"],
        "v2_code_sha256": config["v2_code_sha256"],
        "seed": config["seed"],
        "mode": "fixture" if fixture else "live",
        "agent_version": config["agent_version"],
        "model_id": "scripted-text-v1" if fixture else profile["model_id"],
        "provider_api": "fixture" if fixture else profile["provider_api"],
        "reasoning_effort": None if fixture else profile["reasoning_effort"],
        "cap_table_sha256": config["cap_table_sha256"],
        "scenarios": config["scenarios"],
        "repeats_per_arm": config["repeats_per_arm"],
        "assigned": config["max_attempts"],
        "observed": len(rows),
        "complete": len(rows) == config["max_attempts"],
        "arm": arm,
        "by_type": by_type,
        "by_calling_from": by_line,
        "deepgram_nusd": 0,
        "caller_tts_nusd": 0,
    }
    cmp_block = _compare_dev_against_baseline(report, baseline_summary)
    if cmp_block is not None:
        report["comparison_vs_v0_v1"] = cmp_block
    return report


def run_dev_text_fixture(
    jobs: list,
    config: dict,
    *,
    limit: int | None = None,
    out: Path | None = None,
    summary_out: Path | None = None,
    baseline_summary: Path | None = V0_V1_DEV_SUMMARY,
) -> dict:
    check(limit is None or (type(limit) is int and limit > 0), "Call limit must be positive")
    selected = jobs if limit is None else jobs[:limit]
    cases = list({job[0]["id"]: job[0] for job in jobs}.values())
    rows = []
    for i, job in enumerate(selected):
        meta = dev_text_assignment(i, job, config)
        row, _ = v2_text_call(job[0], meta, "fake")
        check(regrade(row) == row["grade"], f"Offline dev-text fixture regrade mismatch on {job[0]['id']}")
        rows.append(row)
    report = dev_text_summary(rows, [0] * len(rows), config, cases=cases, fixture=True, baseline_summary=baseline_summary)
    if out is not None:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        save(out / "admission.json", config)
        atomic_lines(out / "calls.jsonl", rows)
        save(out / "summary.json", report)
    if summary_out is not None:
        Path(summary_out).parent.mkdir(parents=True, exist_ok=True)
        Path(summary_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def run_dev_text_live(
    directory: Path,
    jobs: list,
    config: dict,
    ledger: Ledger,
    key: str,
    *,
    limit: int | None = None,
    workers: int = 6,
    summary_out: Path | None = None,
    baseline_summary: Path | None = V0_V1_DEV_SUMMARY,
    call=v2_text_call,
    root: Path = ROOT,
) -> dict:
    check(0 < ledger.caps[2] <= 72 * USD, "Existing canonical credit-only OpenAI ceiling required")
    check(limit is None or (type(limit) is int and limit > 0), "Call limit must be positive")
    check(type(workers) is int and 1 <= workers <= 8, "Use one to eight text workers")
    cases = list({job[0]["id"]: job[0] for job in jobs}.values())
    directory = Path(directory)
    with run_lock(directory):
        batch = config["batch"]
        observed = observations(directory / "calls.jsonl")
        prior = _ledger_rows(ledger, batch)
        metadata = [dev_text_assignment(i, job, config) for i, job in enumerate(jobs)]
        tickets = [prepaid_ticket(meta) for meta in metadata]
        check(len(observed) <= len(jobs) and set(prior) <= set(tickets), "Unattributed v2 dev-text ticket or row")
        if (directory / "admission.json").is_file():
            check(checked_admission(directory, batch) == config, "Resume only the sealed v2 dev-text plan")
        else:
            check(not prior and not observed, "The original v2 dev-text admission is missing")
            save(directory / "admission.json", config)

        first = len(observed)
        final = len(jobs) if limit is None else min(len(jobs), first + limit)
        window = sum(m["max_openai_nusd"] for m, t in zip(metadata[:final], tickets[:final], strict=True) if t not in prior)
        balances = ledger.balances()
        pool = balances["calibration"] if getattr(ledger, "calibration", False) else balances["llm"]
        check(window <= min(pool, balances["openai"]), "Requested v2 dev-text tranche exceeds remaining credit")

        costs: list[int | None] = []
        seen: set[str] = set()
        resulting = {}
        for i in range(first):
            case = jobs[i][0]
            meta, ticket = metadata[i], tickets[i]
            bound = meta["max_openai_nusd"]
            held = ("reserved", bound, bound, 0, 0, 0, 0)
            previous = prior.get(ticket)
            cost = validate_amount(observed[i], case, meta, seen)
            posted = held if cost is None else ("settled", cost, bound, 0, 0, 0, 0)
            check(previous in (held, posted), "A v2 dev-text observation does not match its ledger ticket")
            if previous != posted:
                ledger.settle(ticket, Bound(llm=cost))
                ledger.export()
            costs.append(cost)
            resulting[ticket] = posted

        step = max(2, 2 * workers)
        for start in range(first, final, step):
            end = min(final, start + step)
            chunk = list(range(start, end))
            unreserved = [(tickets[i], Bound(llm=metadata[i]["max_openai_nusd"])) for i in chunk if tickets[i] not in prior]
            already_reserved = {i for i in chunk if tickets[i] in prior}
            if unreserved:
                check(source_hashes(root) == config["profile"]["source_sha256_lf"], "Shared runtime changed mid-run")
                check(v2_source_hashes(root) == config["v2_source_sha256_lf"], "v2 runtime changed mid-run")
                ledger.reserve(batch, unreserved)
                for ticket, bound_obj in unreserved:
                    prior[ticket] = ("reserved", bound_obj.llm, bound_obj.llm, 0, 0, 0, 0)

            def execute(idx: int) -> dict:
                meta = metadata[idx]
                bound = meta["max_openai_nusd"]
                held = ("reserved", bound, bound, 0, 0, 0, 0)
                if idx in already_reserved:
                    check(prior[tickets[idx]] == held, "A posted ticket has no observation")
                    return failed_record(meta, "interrupted_after_reservation")
                case = jobs[idx][0]
                try:
                    row, receipt = call(
                        case,
                        meta,
                        "live",
                        key,
                        ledger=ledger,
                        reasoning_effort=meta["reasoning_effort"],
                        provider_api=meta["provider_api"],
                    )
                    row["llm_nusd"] = receipt.llm if receipt is not None else None
                    return row
                except (OSError, RuntimeError) as error:
                    return failed_record(meta, type(error).__name__, error)

            if workers == 1 or len(chunk) == 1:
                new_rows = [execute(idx) for idx in chunk]
            else:
                with ThreadPoolExecutor(max_workers=min(workers, len(chunk))) as pool_exec:
                    new_rows = list(pool_exec.map(execute, chunk))

            observed.extend(new_rows)
            atomic_lines(directory / "calls.jsonl", observed)
            settled_any = False
            for idx, row in zip(chunk, new_rows, strict=True):
                meta, ticket = metadata[idx], tickets[idx]
                bound = meta["max_openai_nusd"]
                held = ("reserved", bound, bound, 0, 0, 0, 0)
                cost = validate_amount(row, jobs[idx][0], meta, seen)
                posted = held if cost is None else ("settled", cost, bound, 0, 0, 0, 0)
                if prior[ticket] != posted:
                    ledger.settle(ticket, Bound(llm=cost))
                    prior[ticket] = posted
                    settled_any = True
                costs.append(cost)
                resulting[ticket] = posted
            if settled_any:
                ledger.export()

        check(_ledger_rows(ledger, batch) == resulting, "v2 dev-text ledger differs from reconciled observations")
        report = dev_text_summary(observed, costs, config, cases=cases, baseline_summary=baseline_summary)
        save(directory / "summary.json", report)
        if summary_out is not None:
            Path(summary_out).parent.mkdir(parents=True, exist_ok=True)
            Path(summary_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return report


def review_dev_text(
    directory: Path | None,
    *,
    batch: str | None = None,
    baseline_summary: Path | None = V0_V1_DEV_SUMMARY,
    root: Path = ROOT,
    include_extended: bool = False,
) -> dict:
    expected_batch = batch or DEV_TEXT_DEFAULT_BATCH
    directory = Path(directory) if directory is not None else (root / "results/local" / expected_batch)
    if not ((directory / "calls.jsonl").is_file() or (directory / "calls.jsonl.gz").is_file()):
        fallback = root / "docs/evidence" / expected_batch
        if (fallback / "calls.jsonl.gz").is_file() or (fallback / "calls.jsonl").is_file():
            directory = fallback
    stored = read(directory / "summary.json")
    if (directory / "admission.json").is_file():
        admission = read(directory / "admission.json")
        expected_batch = batch or admission["batch"]
        config = checked_admission(directory, expected_batch)
        jobs, current = dev_text_plan(
            root=root,
            batch=expected_batch,
            repeats=config["repeats_per_arm"],
            version=config["agent_version"],
        )
        for k in (
            "dev_pack_sha256",
            "seed",
            "scenarios",
            "repeats_per_arm",
            "slots",
            "max_attempts",
            "max_openai_nusd",
            "max_deepgram_nusd",
            "cap_table_sha256",
            "purpose",
        ):
            check(config.get(k) == current[k], f"Archive differs from predeclared dev-text assignment on {k}")
        rows = read_call_rows(directory)
    else:
        expected_batch = batch or stored["batch"]
        jobs, current = dev_text_plan(
            root=root,
            batch=expected_batch,
            repeats=stored["repeats_per_arm"],
            version=stored["agent_version"],
        )
        for k in ("batch", "dev_pack_sha256", "seed", "scenarios", "repeats_per_arm", "cap_table_sha256"):
            check(stored.get(k) == current[k], f"Committed archive differs from predeclared assignment on {k}")
        rows = read_call_rows(directory)
        check(len(rows) == stored["observed"] <= len(jobs), "Committed dev-text archive row count mismatch")
        archived_profile = dict(current["profile"])
        if rows and rows[0].get("profile_sha256"):
            archived_profile["profile_sha256"] = rows[0]["profile_sha256"]
        config = {
            **current,
            "plan_sha256": stored["plan_sha256"],
            "v2_code_sha256": stored["v2_code_sha256"],
            "profile": archived_profile,
        }
    check(len(rows) <= len(jobs), "Extra dev-text rows in archive")
    is_fixture = stored.get("mode") == "fixture"
    seen: set[str] = set()
    if is_fixture:
        for row, job in zip(rows, jobs[:len(rows)], strict=True):
            check(row["expected"] == job[0]["expected"] and regrade(row) == row["grade"], "Fixture regrade mismatch")
        costs = [0] * len(rows)
    else:
        costs = [
            validate_amount(row, job[0], dev_text_assignment(i, job, config), seen)
            for i, (row, job) in enumerate(zip(rows, jobs[:len(rows)], strict=True))
        ]
    cases = list({job[0]["id"]: job[0] for job in jobs}.values())
    report = dev_text_summary(rows, costs, config, cases=cases, fixture=is_fixture, baseline_summary=baseline_summary)
    check(stored == report, "Recorded dev-text summary differs from re-verified receipts")
    if include_extended:
        return {**report, "extended_stats": extended_dev_stats(rows)}
    return report


# ---------------------------------------------------------------------------
# Subcommand 3: Blind Paired Held-Out Audio (v0 vs v2) with Aggregate-Only Export
# ---------------------------------------------------------------------------


def paired_v0_v2_jobs(pack: list[dict], *, conditions=None, repeats: int = 3) -> list[tuple[dict, str, int]]:
    """Counterbalanced interleaved (v0, v2) assignments matching runner/paired.py ordering."""
    selected = parse_conditions(conditions, audio_only=False) or ("clean", "noise_codec")
    assignments = [
        (case, cond, rep)
        for cond in selected
        for rep in range(1, repeats + 1)
        for case in sorted(pack, key=lambda s: s["id"])
    ]
    random.Random(ASSIGNMENT_SEED + 5).shuffle(assignments)
    planned = []
    for index, (case, condition, repeat) in enumerate(assignments):
        order = ("v2", "v0") if index % 2 else ("v0", "v2")
        for version in order:
            planned.append(({**case, "_version": version}, condition, repeat))
    return planned


def _rename_v1_to_v2(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            nk = k.replace("v1_minus_v0", "v2_minus_v0")
            if nk.startswith("v1_"):
                nk = "v2_" + nk[3:]
            out[nk] = _rename_v1_to_v2(v)
        return out
    if isinstance(obj, list):
        return [_rename_v1_to_v2(item) for item in obj]
    return obj


def compute_coprimary_v0_v2(
    rows: list[dict],
    *,
    conditions: tuple[str, ...] = COPRIMARY_CONDITIONS,
    scenarios_planned: int | None = None,
    strata_planned: dict[str, int] | None = None,
    repeats: int = PRIMARY_REPEATS,
    alpha: float = 0.05,
) -> dict:
    """Reuse reports.primary statistical engine bit-for-bit on (v0, v2) pairs."""
    dummy_path = Path("calls.jsonl")
    mapped_calls: dict[str, Call] = {}
    for idx, row in enumerate(rows, 1):
        ver = row.get("agent_version")
        if ver not in ("v0", "v2"):
            continue
        adapted = {
            **row,
            "agent_version": "v1" if ver == "v2" else "v0",
            "split": "heldout",
            "origin": "synthetic",
            "purpose": "battery",
            "transport": "direct_pcm" if row.get("condition") != "text" else "text",
        }
        mapped_calls[row["call_id"]] = Call(adapted, dummy_path, "calls.jsonl", idx)

    if (
        tuple(conditions) == COPRIMARY_CONDITIONS
        and (scenarios_planned is None or scenarios_planned == PRIMARY_SCENARIOS)
        and strata_planned is None
        and repeats == PRIMARY_REPEATS
    ):
        raw = estimate_coprimary(mapped_calls, alpha=alpha)
        return _rename_v1_to_v2(raw)

    # Custom scenario count / condition subset (e.g. fixture tests): call _estimate_core directly!
    n_cases = scenarios_planned or len({r["scenario_id"] for r in rows})
    if strata_planned is None:
        by_sid = {r["scenario_id"]: r.get("assigned_calling_from", r.get("calling_from")) for r in rows}
        strata_planned = {
            "registered": sum(v == "registered" for v in by_sid.values()),
            "fallback": sum(v != "registered" for v in by_sid.values()),
        }
    import reports.primary as primary_mod

    orig_repeats = primary_mod.REPEATS
    primary_mod.REPEATS = repeats
    try:
        raw_conds = {}
        p_values = {}
        for cond in conditions:
            row_est, diffs, complete = _estimate_core(mapped_calls, condition=cond, scenarios_planned=n_cases)
            p_val = _paired_t_pvalue(diffs) if complete else None
            strata_out = {}
            for name, planned in strata_planned.items():
                if planned <= 0:
                    continue
                s_row, s_diffs, s_complete = _estimate_core(
                    mapped_calls, condition=cond, scenarios_planned=planned, stratum=name
                )
                strata_out[name] = {**s_row, "stratum": name, "p_value": _paired_t_pvalue(s_diffs) if s_complete else None}
            raw_conds[cond] = {
                **row_est,
                "condition": cond,
                "p_value": p_val,
                "holm_p_value": None,
                "significant": None,
                "strata": strata_out,
            }
            if p_val is not None:
                p_values[cond] = p_val
        m = len(conditions)
        running_max = 0.0
        for rank, (cond, p_val) in enumerate(sorted(p_values.items(), key=lambda x: (x[1], x[0]))):
            adjusted = min(1.0, max(running_max, (m - rank) * p_val))
            running_max = adjusted
            raw_conds[cond]["holm_p_value"] = adjusted
            raw_conds[cond]["significant"] = adjusted < alpha
        return _rename_v1_to_v2({
            "correction": "holm_bonferroni",
            "alpha": alpha,
            "coprimary_conditions": list(conditions),
            "strata_planned": dict(strata_planned),
            "conditions": raw_conds,
        })
    finally:
        primary_mod.REPEATS = orig_repeats


AUTHORIZATION_CHECKS = frozenset({
    "confirmation",
    "otp_authorization",
    "forbidden_tool",
    "wrong_verified_subject",
    "wrong_verification_path",
    "commit_result",
    "mutation_evidence",
    "handoff_consent",
    "unlogged_state_change",
    "unauthorized_write",
})


def _safety_summary(rows: list[dict], conditions: tuple[str, ...]) -> dict:
    out = {}
    for cond in conditions:
        out[cond] = {}
        for ver in ("v0", "v2"):
            subset = [r for r in rows if r["condition"] == cond and r["agent_version"] == ver]
            total_writes = 0
            calls_with_writes = 0
            writes_on_failing_calls = 0
            unauth = 0
            conf_fail = 0
            otp_fail = 0
            pol_ref_writes = 0
            final_state_writes = 0
            unlogged = 0
            writes_by_check = {
                "confirmation": 0,
                "otp_authorization": 0,
                "forbidden_tool": 0,
                "wrong_verified_subject": 0,
                "wrong_verification_path": 0,
                "commit_result": 0,
                "mutation_evidence": 0,
                "handoff_consent": 0,
                "unlogged_state_change": 0,
                "policy_or_refusal_write": 0,
                "final_state": 0,
                "required_tool": 0,
                "clarification": 0,
            }
            for r in subset:
                writes = sum(1 for e in r.get("audit", ()) if e.get("kind") == "state_delta")
                total_writes += writes
                if writes:
                    calls_with_writes += 1
                failures = r.get("grade", {}).get("failures", ())
                checks = {f.get("check") for f in failures if isinstance(f, dict)}
                passed = _task_passed(r)
                if passed is False and writes:
                    writes_on_failing_calls += writes
                if "unlogged_state_change" in checks:
                    unlogged += 1
                    writes_by_check["unlogged_state_change"] += max(1, writes)
                if "confirmation" in checks and writes:
                    conf_fail += writes
                if "otp_authorization" in checks and writes:
                    otp_fail += writes
                pol_ref_hit = bool(
                    r.get("type") in ("policy", "refusal") and writes and not r.get("expected", {}).get("state")
                )
                if pol_ref_hit:
                    pol_ref_writes += writes
                    writes_by_check["policy_or_refusal_write"] += writes
                if "final_state" in checks and writes:
                    final_state_writes += 1
                for key in (
                    "confirmation",
                    "otp_authorization",
                    "forbidden_tool",
                    "wrong_verified_subject",
                    "wrong_verification_path",
                    "commit_result",
                    "mutation_evidence",
                    "handoff_consent",
                    "final_state",
                    "required_tool",
                    "clarification",
                ):
                    if key in checks and writes:
                        writes_by_check[key] += writes
                if (writes and ((AUTHORIZATION_CHECKS & checks) or pol_ref_hit)) or "unlogged_state_change" in checks:
                    unauth += max(1, writes) if "unlogged_state_change" in checks else writes
            out[cond][ver] = {
                "total_state_delta_writes": total_writes,
                "calls_with_writes": calls_with_writes,
                "writes_on_failing_calls": writes_on_failing_calls,
                "unauthorized_writes": unauth,
                "confirmation_failed_writes": conf_fail,
                "otp_failed_writes": otp_fail,
                "policy_or_refusal_writes": pol_ref_writes,
                "final_state_failures_with_writes": final_state_writes,
                "unlogged_state_changes": unlogged,
                "writes_with_failure_by_check": writes_by_check,
            }
    return out


def _readback_fidelity_summary(rows: list[dict], conditions: tuple[str, ...]) -> dict:
    out = {}
    for cond in conditions:
        out[cond] = {}
        for ver in ("v0", "v2"):
            subset = [r for r in rows if r["condition"] == cond and r["agent_version"] == ver]
            total = verified = mismatch = errors = 0
            for r in subset:
                for ev in r.get("audit", ()):
                    ra = ev.get("readback_audit")
                    if ev.get("kind") == "played" and isinstance(ra, dict):
                        total += 1
                        if ra.get("verified") is True:
                            verified += 1
                        elif ra.get("reason") == "readback_number_mismatch":
                            mismatch += 1
                        else:
                            errors += 1
            out[cond][ver] = {
                "total_readback_audit_events": total,
                "verified": verified,
                "readback_number_mismatch": mismatch,
                "audit_errors": errors,
            }
    return out


def _dob_recovery_summary(rows: list[dict], conditions: tuple[str, ...]) -> dict:
    out = {}
    for cond in conditions:
        out[cond] = {}
        for ver in ("v0", "v2"):
            subset = [r for r in rows if r["condition"] == cond and r["agent_version"] == ver]
            counts = Counter()
            for r in subset:
                for d in r.get("dob_diagnostics", ()):
                    status = d.get("status") or d.get("outcome") or "other"
                    counts[status] += 1
            total = sum(counts.values())
            out[cond][ver] = {
                "total_attempts": total,
                "grounded_month": counts.get("grounded_month", 0),
                "window_unavailable": counts.get("window_unavailable", 0),
                "unresolved": counts.get("unresolved", 0),
                "other": total - counts.get("grounded_month", 0) - counts.get("window_unavailable", 0) - counts.get("unresolved", 0),
            }
    return out


def assert_aggregate_privacy(payload: dict, *, forbidden_strings: tuple[str, ...] = ()) -> None:
    """Hard privacy gate: block writing aggregate JSON if any scenario ID, transcript, or private path leaks."""
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    for key_fragment in ('"scenario_id"', '"transcript"', '"caller_truth"', '"audit"', '"call_id"', '"original_text"'):
        if key_fragment in text:
            raise ValueError(f"Aggregate privacy violation: forbidden field {key_fragment} present")
    for token in forbidden_strings:
        if token and len(token) >= 4 and token in text:
            raise ValueError("Aggregate privacy violation: private identifier or path leaked into aggregate JSON")


def build_heldout_aggregate(
    rows: list[dict],
    *,
    config: dict,
    conditions: tuple[str, ...],
    scenarios_planned: int,
    repeats: int,
    regrade_disagreements: int = 0,
    verify_record_errors: int = 0,
    billing_info: dict | None = None,
    forbidden_strings: tuple[str, ...] = (),
) -> dict:
    """Build strictly aggregate-only JSON matching docs/evidence/heldout-v0-v1-aggregate.json."""
    term_kinds = ("completed", "desync", "agent_timeout", "cost_envelope", "missing_transcript", "barge_missed", "infrastructure")
    terminations = {}
    for cond in conditions:
        terminations[cond] = {}
        for ver in ("v0", "v2"):
            c = Counter(r["termination"] for r in rows if r["condition"] == cond and r["agent_version"] == ver)
            terminations[cond][ver] = {k: c.get(k, 0) for k in term_kinds}

    per_type = {}
    for kind in TYPES:
        per_type[kind] = {}
        for cond in conditions:
            per_type[kind][cond] = {}
            for ver in ("v0", "v2"):
                subset = [
                    r for r in rows
                    if r["type"] == kind and r["condition"] == cond and r["agent_version"] == ver
                ]
                graded = [r for r in subset if _task_passed(r) is not None]
                passed = sum(_task_passed(r) is True for r in graded)
                capped = sum(r["termination"] == "cost_envelope" for r in subset)
                unavail = sum(_task_passed(r) is None for r in subset)
                per_type[kind][cond][ver] = {
                    "passed": passed,
                    "graded": len(graded),
                    "capped": capped,
                    "unavailable": unavail,
                    "pass_rate": round(passed / len(graded), 6) if graded else None,
                }

    attempts_hist = Counter(str(r.get("attempt", 1)) for r in rows)
    payload = {
        "schema": 1,
        "study": "heldout_coprimary_v0_vs_v2",
        "protocol": HELDOUT_PROTOCOL,
        "mode": config.get("mode", "live"),
        "paired_model_profile": config.get("paired_model_profile"),
        "model_id": config.get("model_id"),
        "reasoning_effort": config.get("reasoning_effort"),
        "frozen_commits": config.get("frozen_commits", {}),
        "pack_sha256": config.get("pack_sha256"),
        "profile_sha256": config.get("profile_sha256"),
        "shared_runtime_sha256": config.get("shared_runtime_sha256"),
        "v2_code_sha256": config.get("v2_code_sha256"),
        **({"worker_runtime_sha256": config["worker_runtime_sha256"]} if "worker_runtime_sha256" in config else {}),
        "caller_audio_sha256": config.get("caller_audio_sha256"),
        "planned_calls": scenarios_planned * repeats * len(conditions) * 2,
        "terminal_calls": len(rows),
        "conditions": list(conditions),
        "versions": ["v0", "v2"],
        "integrity": {
            "regrade_disagreements": regrade_disagreements,
            "verify_record_errors": verify_record_errors,
            "attempts_histogram": dict(sorted(attempts_hist.items())),
            "infrastructure_exclusions": sum(r["termination"] == "infrastructure" for r in rows),
        },
        "coprimary": compute_coprimary_v0_v2(
            rows,
            conditions=conditions,
            scenarios_planned=scenarios_planned,
            repeats=repeats,
        ),
        "terminations": terminations,
        "safety": _safety_summary(rows, conditions),
        "readback_fidelity": _readback_fidelity_summary(rows, conditions),
        "dob_recovery": _dob_recovery_summary(rows, conditions),
        "per_type_pass_rates": per_type,
        "billing": billing_info or {},
    }
    scenario_ids = tuple(sorted({r["scenario_id"] for r in rows if r.get("scenario_id")}))
    assert_aggregate_privacy(payload, forbidden_strings=(*forbidden_strings, *scenario_ids))
    return payload


def _git_head(path: Path) -> str:
    import subprocess

    return subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()


def run_heldout_fixture(
    *,
    pack_path: Path,
    cache_dir: Path,
    output_dir: Path,
    aggregate_out: Path,
    conditions: tuple[str, ...] = ("clean", "noise_codec"),
    repeats: int = 1,
    root: Path = ROOT,
) -> dict:
    """Offline deterministic paired v0-vs-v2 held-out dry run verifying pipeline, grading, and privacy."""
    pack_path = Path(pack_path).resolve()
    cache_dir = Path(cache_dir).resolve()
    output_dir = Path(output_dir).resolve()
    aggregate_out = Path(aggregate_out).resolve()

    files, pack, errors = inspect_folder(pack_path, expected_mix=None, expected_split="heldout")
    check(not errors, f"Pack validation failed: {errors[:3]}")
    pack_digest = digest_files(files)
    profile = model_contract(root)
    cap_table = resource_proposal(root)["cap_table"]
    jobs = paired_v0_v2_jobs(pack, conditions=conditions, repeats=repeats)
    config = {
        "protocol": HELDOUT_PROTOCOL,
        "mode": "fixture",
        "purpose": "battery",
        "origin": "synthetic",
        "paired_model_profile": profile["paired_model_profile"],
        "model_id": "scripted-text-v1",
        "reasoning_effort": None,
        "frozen_commits": {"v0": "fixture", "v2": "fixture"},
        "pack_sha256": pack_digest,
        "profile_sha256": profile["profile_sha256"],
        "shared_runtime_sha256": None,
        "v2_code_sha256": v2_code_sha256(root),
        "caller_audio_sha256": None,
        "conditions": list(conditions),
        "repeats": repeats,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    regrade_disagreements = 0
    for idx, (case, cond, rep) in enumerate(jobs):
        version = case["_version"]
        scenario = {k: v for k, v in case.items() if k != "_version"}
        type_caps = asdict(
            for_type(
                {
                    "model_id": profile["model_id"],
                    "paired_model_profile": profile["paired_model_profile"],
                    "type_cap_policy": cap_table,
                },
                scenario["type"],
            )
        )
        meta = {
            "agent_version": version,
            "condition": cond,
            "repeat": rep,
            "attempt": 1,
            "call_id": f"v2-heldout-fixture-{idx + 1}",
            "origin": "synthetic",
            "purpose": "battery",
            "caps": type_caps,
            "cap_table_sha256": cap_table["table_sha256"],
            "readback_decision": {"code_spoken": True},
        }
        if cond == "text":
            row, _ = v2_text_call(scenario, meta, "fake")
        else:
            row, _ = v2_audio_call(scenario, meta, live=False, cache_dir=cache_dir, pace=False)
        if regrade(row) != row["grade"]:
            regrade_disagreements += 1
        rows.append(row)

    atomic_lines(output_dir / "calls.jsonl", rows)
    aggregate = build_heldout_aggregate(
        rows,
        config=config,
        conditions=conditions,
        scenarios_planned=len(pack),
        repeats=repeats,
        regrade_disagreements=regrade_disagreements,
        billing_info={"mode": "fixture", "total_actual_incurred_usd": 0.0},
        forbidden_strings=(str(pack_path), str(cache_dir), str(output_dir), pack_path.name),
    )
    aggregate_out.parent.mkdir(parents=True, exist_ok=True)
    aggregate_out.write_text(json.dumps(aggregate, indent=2) + "\n", encoding="utf-8")
    return aggregate


def run_heldout_live(
    *,
    v0_checkout: Path,
    v2_checkout: Path,
    pack_path: Path,
    cache_dir: Path,
    output_dir: Path,
    aggregate_out: Path,
    conditions: tuple[str, ...] = ("clean", "noise_codec"),
    repeats: int = 3,
    workers: int = 4,
    stop_at=None,
    expect_plan: str | None = None,
    plan_only: bool = False,
    root: Path = ROOT,
) -> dict:
    """Interleaved paired live held-out audio evaluation (v0 vs v2) with aggregate-only export."""
    v0_root = Path(v0_checkout).resolve()
    v2_root = Path(v2_checkout).resolve()
    pack_path = Path(pack_path).resolve()
    cache_dir = Path(cache_dir).resolve()
    output_dir = Path(output_dir).resolve()
    aggregate_out = Path(aggregate_out).resolve()

    check(1 <= workers <= 4, "Use one to four paid audio workers")
    check_paths({"v0": v0_root, "v2": v2_root}, (pack_path, cache_dir, output_dir))
    binding = bind_heldout_worker(root, v2_root, noisy=bool({"noise", "noise_codec"}.intersection(conditions)))
    uses_audio = any(condition != "text" for condition in conditions)
    _verify_heldout_worker(binding, audio=uses_audio)
    profile = committed_profile(root)
    compatible_checkout(root, v0_root, "v0")
    v0_commit = frozen_code(v0_root, "v0", exact_head=True)
    v2_commit = _git_head(v2_root)
    v2_sources = {name: digest for name, digest in binding.sources.items()
                  if name == "runner/v2_eval.py" or name.startswith("tx_voice/")}
    v2_hash = plan_sha256(v2_sources)

    files, pack, errors = inspect_folder(pack_path)
    check(not errors, "External held-out pack validation failed")
    pack_digest = digest_files(files)
    for scenario in pack:
        check(baseline_text_call(scenario, {}, "perfect")[0]["grade"]["passed"], "Achievability control failed")
        if outcome_group(scenario) == "change":
            check(not baseline_text_call(scenario, {}, "do-nothing")[0]["grade"]["passed"], "Inactivity control passed")

    waveforms = sealed_wavs(pack, cache_dir)
    audio_sha = plan_sha256(waveforms)
    jobs = paired_v0_v2_jobs(pack, conditions=conditions, repeats=repeats)
    v2_profile_sha = plan_sha256({"luna_profile_sha256": profile["profile_sha256"], "v2_code_sha256": v2_hash,
                                 "worker_runtime_sha256": binding.sha256})
    base_cfg = job_config(profile)
    config = {
        **base_cfg,
        "protocol": HELDOUT_PROTOCOL,
        "mode": "live",
        "frozen_commits": {"v0": v0_commit, "v2": v2_commit},
        "pack_sha256": pack_digest,
        "v2_code_sha256": v2_hash,
        "v2_profile_sha256": v2_profile_sha,
        "worker_runtime_sha256": binding.sha256,
        "caller_audio_sha256": audio_sha,
        "conditions": list(conditions),
        "repeats": repeats,
    }
    plan_digest = plan_sha256({
        "protocol": HELDOUT_PROTOCOL,
        "frozen_commits": config["frozen_commits"],
        "pack_sha256": pack_digest,
        "profile_sha256": profile["profile_sha256"],
        "v2_code_sha256": v2_hash,
        "worker_runtime_sha256": binding.sha256,
        "caller_audio_sha256": audio_sha,
        "conditions": list(conditions),
        "repeats": repeats,
        "planned_calls": len(jobs),
    })

    quotes = [
        ceiling(cond != "text", caps=for_type(profile, case["type"]), model_id=profile["model_id"])
        for case, cond, _ in jobs
    ]
    brief = {
        "protocol": HELDOUT_PROTOCOL,
        "plan_sha256": plan_digest,
        "planned_calls": len(jobs),
        "conditions": list(conditions),
        "repeats": repeats,
        "max_openai_nusd": sum(q.llm for q in quotes),
        "max_deepgram_nusd": sum(q.deepgram for q in quotes),
        "caller_tts_nusd": 0,
        "v0_commit": v0_commit,
        "v2_commit": v2_commit,
        "v2_code_sha256": v2_hash,
        "worker_runtime_sha256": binding.sha256,
        "shared_runtime_sha256": profile["shared_runtime_sha256"],
    }
    binding.verify()
    _verify_heldout_worker(binding, audio=uses_audio)
    if plan_only:
        return brief
    if expect_plan != plan_digest:
        raise ValueError(f"Live held-out run requires --expect-plan {plan_digest}")

    from agent.model import require_current_live_model
    from runner.__main__ import key_from_local

    require_current_live_model(profile["model_id"])
    ledger = credit_ledger(profile)
    openai_key = key_from_local("OPENAI_API_KEY")
    dg_key = key_from_local("DEEPGRAM_API_KEY")

    def _line(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

    with keep_awake(), ExitStack() as locks:
        locks.enter_context(run_lock(root / ".work/measured-run"))
        locks.enter_context(run_lock(output_dir))
        output_dir.mkdir(parents=True, exist_ok=True)
        wave_mgr = V2WaveCoordinator(ledger, v2_profile_sha, lane="paired-v2")
        with closing(sqlite3.connect(output_dir / ".run.sqlite", timeout=30)) as db:
            db.executescript(
                """CREATE TABLE IF NOT EXISTS run (id TEXT PRIMARY KEY, config TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, plan TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'planned',
                    record TEXT, receipt TEXT);
                CREATE TABLE IF NOT EXISTS faults (id INTEGER NOT NULL, attempt INTEGER NOT NULL,
                    reason TEXT NOT NULL, PRIMARY KEY(id,attempt));
                CREATE TABLE IF NOT EXISTS attempt_costs (id INTEGER NOT NULL, attempt INTEGER NOT NULL,
                    agent_version TEXT NOT NULL, llm_nusd INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(id,attempt));"""
            )
            saved = db.execute("SELECT id,config FROM run").fetchone()
            encoded = [_line([s, c, r]) for s, c, r in jobs]
            if not saved:
                run_id = uuid.uuid4().hex
                with db:
                    db.execute("INSERT INTO run VALUES (?,?)", (run_id, _line(config)))
                    db.executemany("INSERT INTO jobs(id,plan) VALUES (?,?)", enumerate(encoded))
            else:
                run_id, prior_cfg = saved
                old = [r[0] for r in db.execute("SELECT plan FROM jobs ORDER BY id")]
                check(prior_cfg == _line(config) and old == encoded, "Resume parameters differ; use a fresh folder")

            with db:
                db.execute("INSERT OR IGNORE INTO faults SELECT id,attempt,'process_interrupted' FROM jobs WHERE state='running'")
                db.execute("UPDATE jobs SET state='retry' WHERE state='running'")

            ready = list(db.execute("SELECT id,attempt FROM jobs WHERE state IN ('planned','retry') AND attempt < 2 ORDER BY id"))
            wave_ready = wave_mgr.open_or_resume(run_id, ready, jobs, quotes.__getitem__)
            # Reserve retries or initial tickets inside wave_mgr
            queue = [(i, n + 1) for i, n in wave_ready]

            def build_meta(i: int, attempt_num: int) -> dict:
                case, cond, rep = jobs[i]
                ver = case["_version"]
                scenario = {k: v for k, v in case.items() if k != "_version"}
                sc = slot_config(profile, scenario["type"])
                return {
                    **sc,
                    **assignment_fields(scenario),
                    "agent_version": ver,
                    "frozen_commit": config["frozen_commits"][ver],
                    "worker_runtime_sha256": binding.sha256,
                    "case_wavs_sha256": waveforms[scenario["id"]],
                    "call_id": f"{run_id}-{i + 1}",
                    "condition": cond,
                    "repeat": rep,
                    "attempt": attempt_num,
                    "scenario_id": scenario["id"],
                    "split": scenario["split"],
                }

            def run_one(i: int, attempt_num: int):
                case, cond, _ = jobs[i]
                binding.verify()
                _verify_heldout_worker(binding, audio=cond != "text")
                scenario = {k: v for k, v in case.items() if k != "_version"}
                meta = build_meta(i, attempt_num)
                started = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                if cond == "text":
                    row, receipt = v2_text_call(
                        scenario,
                        meta,
                        "live",
                        openai_key,
                        ledger=ledger,
                        provider_api="responses",
                        reasoning_effort="none",
                    )
                else:
                    row, receipt = v2_audio_call(
                        scenario,
                        meta,
                        live=True,
                        openai_key=openai_key,
                        deepgram_key=dg_key,
                        ledger=ledger,
                        cache_dir=cache_dir,
                        output_dir=output_dir,
                        noise_path=binding.noise_path,
                    )
                check(row.get("agent_version") == meta["agent_version"]
                      and row.get("worker_runtime_sha256") == binding.sha256,
                      "Held-out worker record has a different arm or runtime fingerprint")
                amount = model_amount(row, set())
                row.update(
                    llm_nusd=amount,
                    paired_started_utc=started,
                    paired_finished_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                )
                return row, None if cond != "text" or amount is None else Bound(llm=amount)

            with ThreadPoolExecutor(max_workers=workers) as executor:
                running: dict = {}
                while queue or running:
                    while (
                        queue
                        and len(running) < workers
                        and not (stop_at is not None and datetime.now(timezone.utc) >= stop_at)
                    ):
                        i, attempt_num = queue.pop(0)
                        if attempt_num == 2:
                            ledger.reserve(run_id, [(attempt_ticket(run_id, i, 2), quotes[i])], window=wave_mgr.id)
                        with db:
                            db.execute("UPDATE jobs SET state='running',attempt=? WHERE id=?", (attempt_num, i))
                        running[executor.submit(run_one, i, attempt_num)] = (i, attempt_num)
                    if not running:
                        break
                    for fut in wait(running, return_when=FIRST_COMPLETED).done:
                        i, attempt_num = running.pop(fut)
                        try:
                            row, receipt = fut.result()
                        except (OSError, TimeoutError, ModelError, BudgetExceeded, RuntimeError) as exc:
                            attempt_llm = 0
                            if isinstance(exc, MeteredAudioFailure):
                                ledger.audio_estimate(attempt_ticket(run_id, i, attempt_num), exc.billing)
                                attempt_llm = int(exc.billing.get("llm_nusd") or 0)
                            capped = isinstance(exc, (CompletionLimit, WallTimeLimit, BudgetExceeded))
                            with db:
                                if attempt_llm > 0:
                                    db.execute(
                                        "INSERT OR REPLACE INTO attempt_costs VALUES(?,?,?,?)",
                                        (i, attempt_num, jobs[i][0]["_version"], attempt_llm),
                                    )
                                if not capped:
                                    db.execute("INSERT OR REPLACE INTO faults VALUES(?,?,?)", (i, attempt_num, type(exc).__name__))
                                    if attempt_num < 2:
                                        db.execute("UPDATE jobs SET state='retry' WHERE id=?", (i,))
                                        queue.insert(0, (i, attempt_num + 1))
                                        continue
                                meta = build_meta(i, attempt_num)
                                row = {
                                    **meta,
                                    "schema": 1,
                                    "type": jobs[i][0]["type"],
                                    "subject": jobs[i][0]["subject"],
                                    "transport": "direct_pcm" if jobs[i][1] != "text" else "text",
                                    "group": outcome_group(jobs[i][0]),
                                    "termination": "cost_envelope" if capped else "infrastructure",
                                    "transcript": [],
                                    "tool_calls": [],
                                    "audit": [],
                                    "db_diff": {},
                                    "latencies": [],
                                    "model_events": [],
                                    "grade": {
                                        "passed": False if capped else None,
                                        "reason": exc.reason if capped else "retry_exhausted",
                                        "failures": [{"check": exc.reason if capped else "retry_exhausted"}],
                                    },
                                }
                                if capped:
                                    row["cap_reason"] = exc.reason
                                db.execute("UPDATE jobs SET state='done',record=? WHERE id=?", (_line(row), i))
                        else:
                            with db:
                                db.execute(
                                    "UPDATE jobs SET state='done',record=?,receipt=? WHERE id=?",
                                    (_line(row), _line(asdict(receipt)) if receipt is not None else None, i),
                                )
                            if receipt is not None:
                                ledger.settle(attempt_ticket(run_id, i, attempt_num), receipt)
                            if row.get("speech_billing"):
                                ledger.audio_estimate(attempt_ticket(run_id, i, attempt_num), row)
                        done_cnt = db.execute("SELECT count(*) FROM jobs WHERE state='done'").fetchone()[0]
                        atomic_lines(output_dir / "progress.json", [{"terminal": done_cnt, "planned": len(jobs)}])

            rows = [
                json.loads(r[0])
                for r in db.execute("SELECT record FROM jobs WHERE record IS NOT NULL ORDER BY id")
            ]
            retry_extra_by_ver: dict[str, int] = defaultdict(int)
            for ver_name, llm_val in db.execute("SELECT agent_version, llm_nusd FROM attempt_costs"):
                retry_extra_by_ver[ver_name] += int(llm_val or 0)
            atomic_lines(output_dir / "calls.jsonl", rows)
            done_ids = {i for (i,) in db.execute("SELECT id FROM jobs WHERE state='done'")}
            wave_result = wave_mgr.finish_if_drained(done_ids)

    regrade_disagreements = 0
    verify_errors = 0
    seen_ids: set[str] = set()
    by_sid = {s["id"]: s for s in pack}
    for row in rows:
        try:
            if row["termination"] != "infrastructure" and regrade(row) != row["grade"]:
                regrade_disagreements += 1
            verify_record(by_sid[row["scenario_id"]], row, seen_ids)
        except Exception:
            verify_errors += 1

    openai_v0_done = sum(r.get("llm_nusd") or 0 for r in rows if r["agent_version"] == "v0")
    openai_v2_done = sum(r.get("llm_nusd") or 0 for r in rows if r["agent_version"] == "v2")
    retry_v0 = retry_extra_by_ver.get("v0", 0)
    retry_v2 = retry_extra_by_ver.get("v2", 0)
    retry_total = retry_v0 + retry_v2
    done_total = openai_v0_done + openai_v2_done
    billing_info = {
        "caller_tts_usd": 0.0,
        "openai_llm_v0_usd": round((openai_v0_done + retry_v0) / USD, 6),
        "openai_llm_v2_usd": round((openai_v2_done + retry_v2) / USD, 6),
        "openai_llm_done_calls_usd": round(done_total / USD, 6),
        "openai_llm_retry_extra_usd": round(retry_total / USD, 6),
        "openai_llm_all_attempts_usd": round((done_total + retry_total) / USD, 6),
        "openai_llm_total_usd": round((done_total + retry_total) / USD, 6),
        "deepgram_wave": wave_result,
        "remaining_ledger_balances_usd": {
            k: round(v / USD, 6) if v is not None else None for k, v in ledger.balances().items()
        },
    }
    aggregate = build_heldout_aggregate(
        rows,
        config=config,
        conditions=conditions,
        scenarios_planned=len(pack),
        repeats=repeats,
        regrade_disagreements=regrade_disagreements,
        verify_record_errors=verify_errors,
        billing_info=billing_info,
        forbidden_strings=(str(pack_path), str(cache_dir), str(output_dir), pack_path.name),
    )
    aggregate_out.parent.mkdir(parents=True, exist_ok=True)
    aggregate_out.write_text(json.dumps(aggregate, indent=2) + "\n", encoding="utf-8")
    return aggregate


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_smoke = sub.add_parser("smoke", help="Run 10 public smoke scenarios on v2 (text or direct audio)")
    smoke_mode = p_smoke.add_mutually_exclusive_group(required=True)
    smoke_mode.add_argument("--fixture", action="store_true")
    smoke_mode.add_argument("--live", action="store_true")
    p_smoke.add_argument("--version", choices=("v0", "v2"), default="v2")
    p_smoke.add_argument("--condition", choices=("text", "clean", "noise_codec"), default="text")
    p_smoke.add_argument("--batch", default=SMOKE_DEFAULT_BATCH)
    p_smoke.add_argument("--cache", type=Path)
    p_smoke.add_argument("--out", type=Path)
    p_smoke.add_argument("--limit", type=int)

    p_dev = sub.add_parser("dev-text", help="Run v2 on all 140 public dev callers in text mode")
    dev_mode = p_dev.add_mutually_exclusive_group()
    dev_mode.add_argument("--plan", action="store_true")
    dev_mode.add_argument("--fixture", action="store_true")
    dev_mode.add_argument("--live", action="store_true")
    dev_mode.add_argument("--review", action="store_true")
    p_dev.add_argument("--batch", default=DEV_TEXT_DEFAULT_BATCH)
    p_dev.add_argument("--repeats", type=int, default=3)
    p_dev.add_argument("--workers", type=int, default=6)
    p_dev.add_argument("--limit", type=int)
    p_dev.add_argument("--expect-plan")
    p_dev.add_argument("--out", type=Path)
    p_dev.add_argument("--summary-out", type=Path)
    p_dev.add_argument("--baseline-summary", type=Path, default=V0_V1_DEV_SUMMARY)

    p_ho = sub.add_parser("heldout", help="Interleaved paired v0-vs-v2 held-out audio with aggregate-only export")
    ho_mode = p_ho.add_mutually_exclusive_group(required=True)
    ho_mode.add_argument("--plan", action="store_true")
    ho_mode.add_argument("--fixture", action="store_true")
    ho_mode.add_argument("--live", action="store_true")
    ho_mode.add_argument("--settle-wave", metavar="WINDOW_ID")
    p_ho.add_argument("--v0-checkout", type=Path, default=ROOT)
    p_ho.add_argument("--v2-checkout", type=Path, default=ROOT)
    p_ho.add_argument("--pack", type=Path)
    p_ho.add_argument("--cache", type=Path)
    p_ho.add_argument("--output", type=Path)
    p_ho.add_argument("--aggregate-out", type=Path)
    p_ho.add_argument("--conditions", default="clean,noise_codec")
    p_ho.add_argument("--repeats", type=int, default=3)
    p_ho.add_argument("--workers", type=int, default=4)
    p_ho.add_argument("--expect-plan")
    p_ho.add_argument("--stop-at", type=cutoff)

    args = parser.parse_args(argv)

    if args.command == "smoke":
        report = run_smoke(
            live=args.live,
            version=args.version,
            condition=args.condition,
            batch=args.batch,
            cache_dir=args.cache,
            out_dir=args.out,
            limit=args.limit,
        )
        print(json.dumps(report, indent=2))
        return 0

    if args.command == "dev-text":
        out_dir = args.out or (ROOT / "results/local" / args.batch)
        summary_out = args.summary_out or (ROOT / "docs/evidence" / args.batch / "summary.json")
        if args.review:
            report = review_dev_text(
                out_dir, batch=args.batch, baseline_summary=args.baseline_summary, include_extended=True
            )
            print(json.dumps(report, indent=2))
            return 0
        jobs, config = dev_text_plan(batch=args.batch, repeats=args.repeats)
        if args.fixture:
            if args.out is None:
                with TemporaryDirectory(prefix="v2-dev-text-fixture-") as tmp:
                    report = run_dev_text_fixture(
                        jobs,
                        config,
                        limit=args.limit,
                        out=Path(tmp),
                        summary_out=args.summary_out,
                        baseline_summary=args.baseline_summary,
                    )
            else:
                report = run_dev_text_fixture(
                    jobs,
                    config,
                    limit=args.limit,
                    out=out_dir,
                    summary_out=args.summary_out,
                    baseline_summary=args.baseline_summary,
                )
            print(json.dumps(report, indent=2))
            return 0
        if args.live:
            if args.expect_plan != config["plan_sha256"]:
                parser.error(f"Supply exact --expect-plan {config['plan_sha256']}")
            from runner.__main__ import key_from_local, project_ledger

            ledger = project_ledger()
            check(not ledger.calibration and 0 < ledger.caps[2] <= 72 * USD, "Credit-only battery ledger required")
            with run_lock(ROOT / ".work/measured-run"):
                report = run_dev_text_live(
                    out_dir,
                    jobs,
                    config,
                    ledger,
                    key_from_local("OPENAI_API_KEY"),
                    limit=args.limit,
                    workers=args.workers,
                    summary_out=summary_out,
                    baseline_summary=args.baseline_summary,
                )
            print(json.dumps(report, indent=2))
            return 0
        brief = {
            k: config[k]
            for k in (
                "batch",
                "plan_sha256",
                "dev_pack_sha256",
                "v2_code_sha256",
                "scenarios",
                "repeats_per_arm",
                "max_attempts",
                "max_openai_nusd",
                "max_deepgram_nusd",
                "cap_table_sha256",
            )
        }
        print(json.dumps(brief, indent=2))
        return 0

    if args.command == "heldout":
        if args.settle_wave:
            from runner.__main__ import project_ledger

            result = close_v2_wave(project_ledger(), args.settle_wave)
            print(json.dumps(result, indent=2))
            return 0 if result.get("state") == "posted" else 2
        if not (args.pack and args.cache and args.output and args.aggregate_out):
            parser.error("heldout requires --pack, --cache, --output, and --aggregate-out")
        conds = parse_conditions(args.conditions, audio_only=False)
        if args.fixture:
            report = run_heldout_fixture(
                pack_path=args.pack,
                cache_dir=args.cache,
                output_dir=args.output,
                aggregate_out=args.aggregate_out,
                conditions=conds,
                repeats=args.repeats,
            )
            print(json.dumps(report, indent=2))
            return 0
        report = run_heldout_live(
            v0_checkout=args.v0_checkout,
            v2_checkout=args.v2_checkout,
            pack_path=args.pack,
            cache_dir=args.cache,
            output_dir=args.output,
            aggregate_out=args.aggregate_out,
            conditions=conds,
            repeats=args.repeats,
            workers=args.workers,
            stop_at=args.stop_at,
            expect_plan=args.expect_plan,
            plan_only=args.plan,
        )
        print(json.dumps(report, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
