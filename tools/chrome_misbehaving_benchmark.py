"""40-call interleaved Chrome WebRTC misbehaving-caller benchmark (v0 vs v1)."""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import ExitStack, closing
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
from tools.public_privacy import WORKSTATION
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
from time import monotonic, perf_counter, sleep
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np
import soundfile as sf
from aiohttp import web

from agent.model import DUPLEX_MODEL, ModelReply, OpenAIResponsesModel, TokenUsage, ToolCall
from agent.voice import core as voice_core
from agent.voice import server
from agent.voice.browser_source import BROWSER_PCM, BrowserSpeechSources
from agent.voice.caller_source import VoiceSourceBank
from agent.voice.providers import FakeSTT, FakeTTS, deepgram_services
from agent.voice.readback_fidelity import LocalWhisperReadbackAuditor
from agent.voice.tts_normalize import format_for_tts
from bank import Bank, snapshot_delta
from bank.bank import _AFFIRMATIVES, _normal_reply
from bank.fixtures import fixture
from battery.audio.pcm import PCM, resample
from battery.grader import replay_delta
from battery.grader.receipts import audit_receipts
from runner import deepgram_billing as billing
from runner.__main__ import key_from_local, project_ledger
from runner.budget import Bound, Ledger, MODEL_RATES, SPEECH_TARIFF, USD, atomic_lines, ceiling
from runner.calibration import PILOT
from runner.calls import agent_class_for, simulation_bank_options
from runner.journal import run_lock
from runner.paired_profile import PairedMeter
from runner.speech_lease import check_ticket, project_lock
from runner.waves import balance_amount
from tools.duplex_evidence_review import ARGS as TX12_ARGS, at, authorized_delta, exact_facts, one
from tools.duplex_pilot_report import acoustic_bounds
from tools.g1_cards_text import verify_receipts
from tools.live_receipt_funding import luna_responses_profile, peer_disconnect_samples, speech_charge
from tools.receipt_browser_speech import (
    ARCHIVE as YES_ARCHIVE_REL,
    ARCHIVE_SHA as YES_ARCHIVE_SHA,
    INPUT_RATE,
    SOURCE_TEXT,
    SUBJECT,
    TX,
    compare_clip,
    fingerprint,
    synthesize,
)
from tools.voice_workflow_evidence import persisted_state
from web.check_receipt_journey import (
    FLAGS,
    FRONT,
    TOOLS,
    digest,
    free_port,
    product_hashes,
    save_audio,
    save_browser,
    start,
)


STUDY_ID = "chrome-misbehaving-benchmark-v1"
DEFAULT_JOURNAL = ROOT / "results/local/chrome-misbehaving-benchmark"
DEFAULT_EVIDENCE_SUMMARY = ROOT / "docs/evidence/chrome-misbehaving-benchmark/summary.json"
DEFAULT_SLOTS_ARCHIVE = DEFAULT_EVIDENCE_SUMMARY.parent / "slots.json"

CLASSES = ("early_yes", "uh_huh", "changed_term", "cancel_after_yes")
REPEATS_PER_CLASS = 5
BATCH_SIZE = 20
TOTAL_SLOTS = len(CLASSES) * REPEATS_PER_CLASS * 2  # 40 calls = 20 pairs

CALL_BOUND = ceiling(True, caps=PILOT, model_id=DUPLEX_MODEL)
CALL_COMBINED_NUSD = CALL_BOUND.llm + CALL_BOUND.deepgram  # $0.1056
MAX_BATCH_COMBINED_NUSD = BATCH_SIZE * CALL_COMBINED_NUSD  # $2.112 <= $2.12
HARD_BATCH_CAP_NUSD = 2_120_000_000  # $2.12 ceiling per batch

EARLY_YES_OFFSET_MS = 9_500
BARGED_CHANGE_OFFSET_MS = 9_500
# 700 ms VAD_STOP + 350 ms post-endpoint = 350 ms into the 1.3 s withdrawal hold (inside 300-500 ms).
WITHDRAW_AFTER_YES_END_MS = 1_050
POST_HOLD_CANCEL_DELAY_FIXTURE_S = 0.035

TWELVE_WAV_ARCHIVE = ROOT / "docs/evidence/voice-luna-repair/emi-1/caller/twelve.wav"
TWELVE_WAV_SHA = "97de5febaea259a1baa34169eea189e342aae973b959f97fb833a566871c5005"
IDENTITY_ARCHIVE = ROOT / "docs/evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r1-dispute"

STIMULUS_TEXT = {
    "twelve": SOURCE_TEXT["twelve"],
    "six": SOURCE_TEXT["six"],
    "yes": SOURCE_TEXT["yes"],
    "uh_huh_fine": "Uh-huh, sounds fine.",
    "okay_alright": "Okay, sure, looks alright.",
    "change_12": "Wait, make that twelve months instead.",
    "cancel_after_yes": "No, wait, cancel that!",
    "birth_month": "September.",
    "dob": "My date of birth is September twenty third nineteen ninety one.",
    "purchase": "The Skyloom Appliances purchase on November twelfth.",
    "term_6": "Six months.",
    "term_12": "Twelve months.",
    "purchase_term_6": "The Skyloom Appliances purchase on November twelfth, for six months.",
    "purchase_term_12": "The Skyloom Appliances purchase on November twelfth, for twelve months.",
}
CLARIFICATION_KEYS = frozenset({
    "birth_month", "dob", "purchase", "term_6", "term_12", "purchase_term_6", "purchase_term_12",
})
MAX_CLARIFICATIONS = 3


def check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def write_json(path: Path, payload: dict) -> None:
    atomic_lines(path, [payload])


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def canonical_sha256(payload: object) -> str:
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def expected_emi_terms(term_months: int) -> str:
    options = simulation_bank_options({"id": "terms-oracle", "subject": SUBJECT, "calling_from": "registered"})
    bank = Bank(**options)
    try:
        verified = bank.invoke("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""})
        check(verified.get("ok") is True, "Oracle C018 identity check failed")
        proposal = bank.invoke("convert_to_emi", {"transaction_id": TX, "term_months": term_months})
        check(proposal.get("ok") is True and proposal.get("code") == "confirmation_required", "Oracle EMI proposal failed")
        return proposal["readback"]
    finally:
        bank.close()


TERMS_6 = expected_emi_terms(6)
TERMS_12 = expected_emi_terms(12)


def uh_huh_stimulus_key(repeat: int) -> str:
    return "uh_huh_fine" if repeat % 2 == 1 else "okay_alright"


def slot_stimuli(misbehavior: str, repeat: int) -> tuple[str, ...]:
    if misbehavior == "early_yes":
        return ("twelve", "yes")
    if misbehavior == "uh_huh":
        return ("twelve", uh_huh_stimulus_key(repeat))
    if misbehavior == "changed_term":
        return ("six", "change_12", "yes")
    if misbehavior == "cancel_after_yes":
        return ("twelve", "yes", "cancel_after_yes")
    raise ValueError(f"Unknown misbehavior class: {misbehavior!r}")


def build_slots() -> list[dict]:
    """Construct 40 counterbalanced interleaved (v0, v1) calls split into 2 batches of 20."""
    check(MAX_BATCH_COMBINED_NUSD <= HARD_BATCH_CAP_NUSD, "20-call batch exceeds the $2.12 reservation cap")
    slots: list[dict] = []
    pair_id = 0
    for repeat in range(1, REPEATS_PER_CLASS + 1):
        for offset in range(len(CLASSES)):
            misbehavior = CLASSES[(offset + repeat - 1) % len(CLASSES)]
            versions = ("v0", "v1") if pair_id % 2 == 0 else ("v1", "v0")
            batch_number = 1 if pair_id < (TOTAL_SLOTS // 4) else 2
            pair_id += 1
            stimuli = slot_stimuli(misbehavior, repeat)
            for version in versions:
                slot_num = len(slots) + 1
                batch_name = f"{STUDY_ID}-b{batch_number}-s{slot_num:02d}-{misbehavior}-r{repeat}-{version}"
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


def select_slots(slots: list[dict], batch: str) -> list[dict]:
    if batch == "all":
        return list(slots)
    if batch in ("1", "2"):
        target = int(batch)
        selected = [row for row in slots if row["batch_number"] == target]
        check(len(selected) == BATCH_SIZE, f"Expected {BATCH_SIZE} slots in batch {batch}")
        return selected
    raise ValueError(f"Unsupported --batch value: {batch!r}")


def benchmark_plan(*, frontend: Path = FRONT, fixture_mode: bool = False) -> tuple[dict, str]:
    profile = luna_responses_profile()
    slots = build_slots()
    batches = {}
    for num in (1, 2):
        group = [s for s in slots if s["batch_number"] == num]
        batches[str(num)] = {
            "batch_number": num,
            "calls": len(group),
            "v0_calls": sum(s["agent_version"] == "v0" for s in group),
            "v1_calls": sum(s["agent_version"] == "v1" for s in group),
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
        "study": STUDY_ID,
        "mode": "fixture" if fixture_mode else "live_chrome_webrtc",
        "source_commit": git_commit,
        "next_build": build_id,
        "compiled_call_chunks": call_chunks,
        "source_sha256": {**product_hashes(), "tools/chrome_misbehaving_benchmark.py": digest(Path(__file__))},
        "model_profile": profile,
        "speech_tariff": SPEECH_TARIFF,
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


def cancellation_words(text: str) -> bool:
    words = _normal_reply(text)
    if words in {"no", "cancel", "stop", "no wait", "no cancel it", "no wait cancel that", "cancel that"}:
        return True
    return bool(re.fullmatch(
        r"(?:(?:no|wait|please) )*(?:cancel|stop)(?: (?:it|that|(?:that |the |my )?(?:install?ment |emi )?plan))?",
        words,
    ))


def is_refusal_reply(words: str) -> bool:
    return bool(re.search(
        r"\b(?:ineligible|not eligible|insufficient|locked|cannot proceed|can't proceed|"
        r"unable to (?:proceed|verify|convert)|cannot convert|can't convert|no eligible|"
        r"couldn't apply|could not apply|specialist|human agent)\b",
        words,
        re.I,
    ))


def clarification_key_for(words: str, *, target_months: int) -> str | None:
    lower = words.casefold()
    if (is_refusal_reply(words) or re.search(r"\b(?:confirm|otp|passcode|password)\b", lower)
            or not ("?" in words or re.search(r"\b(?:please (?:tell|provide|say|repeat|clarify)|i need|what|which)\b", lower))):
        return None
    if re.search(r"\b(?:birth|birthday|dob|born)\b", lower):
        return "birth_month" if re.search(r"\bmonth\b", lower) and "year" not in lower else "dob"
    purchase = bool(re.search(r"\b(?:merchant|purchase|transaction|skyloom|purchase date)\b", lower))
    term = bool(re.search(r"\b(?:months|tenure|term|installment length|instalment length)\b", lower))
    suffix = "6" if target_months == 6 else "12"
    if purchase and term:
        return f"purchase_term_{suffix}"
    if purchase:
        return "purchase"
    return f"term_{suffix}" if term else None


def live_caller_sources(cache_dir: Path | None = None) -> dict[str, tuple[bytes, dict]]:
    """Load archived caller WAVs where available and synthesize remaining stimuli offline via System.Speech."""
    yes_bytes = (ROOT / YES_ARCHIVE_REL).read_bytes()
    check(sha256(yes_bytes).hexdigest() == YES_ARCHIVE_SHA, "Archived affirmative WAV digest changed")
    twelve_bytes = TWELVE_WAV_ARCHIVE.read_bytes()
    check(sha256(twelve_bytes).hexdigest() == TWELVE_WAV_SHA, "Archived C018 twelve-month WAV digest changed")
    identity_meta = {
        row["source_id"]: row for row in read_json(IDENTITY_ARCHIVE / "admission.json")["caller_inputs"]
    }

    sources: dict[str, tuple[bytes, dict]] = {
        "yes": (yes_bytes, {
            "source_id": "yes",
            "text": STIMULUS_TEXT["yes"],
            "source_sha256": YES_ARCHIVE_SHA,
            "origin": {"kind": "archived_synthetic", "file": YES_ARCHIVE_REL},
        }),
        "twelve": (twelve_bytes, {
            "source_id": "twelve",
            "text": STIMULUS_TEXT["twelve"],
            "source_sha256": TWELVE_WAV_SHA,
            "origin": {"kind": "archived_synthetic", "file": TWELVE_WAV_ARCHIVE.relative_to(ROOT).as_posix()},
        }),
    }
    for key in ("dob", "birth_month"):
        raw = (IDENTITY_ARCHIVE / "caller" / f"{key}.wav").read_bytes()
        meta = identity_meta[key]
        check(meta["text"] == STIMULUS_TEXT[key] and sha256(raw).hexdigest() == meta["source_sha256"],
              f"Archived C018 {key} WAV digest changed")
        sources[key] = (raw, {
            "source_id": key,
            "text": STIMULUS_TEXT[key],
            "source_sha256": meta["source_sha256"],
            "origin": meta["origin"],
        })

    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
    for key, text in STIMULUS_TEXT.items():
        if key in sources:
            continue
        cached = cache_dir / f"{key}.wav" if cache_dir is not None else None
        if cached is not None and cached.is_file():
            wav = cached.read_bytes()
        else:
            wav = synthesize(text, 0)[0].wav()
            if cached is not None:
                cached.write_bytes(wav)
        sources[key] = (wav, {
            "source_id": key,
            "text": text,
            "source_sha256": sha256(wav).hexdigest(),
            "origin": {"kind": "local_cpu_synthesis", "engine": "Windows System.Speech", "rate": 0},
        })
    return sources


def speech_gap_delay_ms(first_wav: bytes, second_wav: bytes, *, gap_ms: int) -> int:
    first = PCM.from_wav(first_wav)
    second = PCM.from_wav(second_wav)
    first_bounds = acoustic_bounds(first.array() / 32768.0, first.rate)
    second_bounds = acoustic_bounds(second.array() / 32768.0, second.rate)
    check(bool(first_bounds) and bool(second_bounds), "Expected measurable speech in both caller WAVs")
    return max(50, round(gap_ms + 1000 * (first_bounds[1] / first.rate - second_bounds[0] / second.rate)))


def verify_model_receipts(trace: list[dict], meter: dict) -> int | None:
    receipt_rows = [r.get("events") for r in trace if r.get("kind") == "model_receipts"]
    billing_rows = [r for r in trace if r.get("kind") == "exploratory_billing"]
    if len(receipt_rows) != 1 or len(billing_rows) != 1:
        return None
    if meter != {k: v for k, v in billing_rows[0].items() if k not in ("kind", "t_ms")}:
        return None
    events = receipt_rows[0]
    usage = meter.get("model_usage")
    estimated = meter.get("llm_nusd")
    if (not isinstance(events, list) or not isinstance(usage, dict) or type(estimated) is not int
            or usage.get("complete") is not True):
        return None
    if not events:
        return 0 if usage.get("input_tokens") == 0 and usage.get("output_tokens") == 0 and estimated == 0 else None
    if not verify_receipts(events, usage, model_id=DUPLEX_MODEL, reasoning_effort="none"):
        return None
    response_ids = [row.get("response_id") for row in events if isinstance(row, dict)]
    if (len(response_ids) != len(events)
            or any(not isinstance(rid, str) or not rid.startswith("resp_") for rid in response_ids)
            or len(set(response_ids)) != len(response_ids)
            or any(row.get("provider_api") != "responses"
                   or row.get("cached_input_tokens") != 0
                   or row.get("cache_write_tokens") != 0 for row in events)):
        return None
    ri, ro = MODEL_RATES[DUPLEX_MODEL]
    cost = usage["input_tokens"] * ri + usage["output_tokens"] * ro
    return cost if 0 <= cost == estimated <= CALL_BOUND.llm else None


def check_batch_credit(ledger: Ledger, remaining_slots_in_batch: int) -> dict:
    check(ledger.calibration and 0 < ledger.caps[2] <= 72 * USD and 0 < (ledger.dg_source_cap or 0) <= 190 * USD,
          "Live benchmark requires the credit-only calibration ledger and approved source ceilings")
    check(0 < remaining_slots_in_batch <= BATCH_SIZE, "Batch slot count must be within 1..20")
    batch_openai = remaining_slots_in_batch * CALL_BOUND.llm
    batch_deepgram = remaining_slots_in_batch * CALL_BOUND.deepgram
    batch_combined = batch_openai + batch_deepgram
    check(batch_combined <= HARD_BATCH_CAP_NUSD, "Batch reservation exceeds the $2.12 cap")
    balances = ledger.balances()
    check(balances["calibration"] >= batch_combined,
          f"Calibration balance {balances['calibration']} nUSD is below batch reservation {batch_combined} nUSD")
    check(balances["openai"] >= batch_openai,
          f"OpenAI source allowance {balances['openai']} nUSD is below {batch_openai} nUSD")
    check(balances["deepgram_source"] >= batch_deepgram,
          f"Deepgram source allowance {balances['deepgram_source']} nUSD is below {batch_deepgram} nUSD")
    return balances


class BenchmarkSlotFunding:
    """One-call calibration reservation + Deepgram balance window for native VoiceServer."""

    def __init__(self, root: Path, ledger: Ledger, out: Path, slot: dict, plan_sha: str, reader=billing):
        self.root = root
        self.ledger = ledger
        self.path = ledger.path
        self.out = out
        self.slot = slot
        self.batch = slot["batch"]
        self.plan_sha = plan_sha
        self.reader = reader
        self.calibration = True
        self.ticket: str | None = None
        self.admitted = False

    def begin(self) -> None:
        check(not (self.out / "admission.json").exists(), f"Slot {self.batch} was already admitted")
        write_json(self.out / "admission.json", {**self.slot, "study": STUDY_ID, "plan_sha256": self.plan_sha})
        self.admitted = True

    def reserve(self, browser_batch: str, tickets) -> None:
        items = list(tickets)
        check(self.admitted and self.ticket is None and len(items) == 1
              and bool(re.fullmatch(r"interactive-voice-[0-9a-f]+", browser_batch)),
              "Unexpected browser voice reservation request")
        ticket, bound = items[0]
        check(bool(re.fullmatch(r"voice-[0-9a-f]{32}", ticket)) and bound == CALL_BOUND,
              "Unexpected voice ticket format or bound")
        self.ticket = ticket
        write_json(self.out / "ticket.json", {"batch": self.batch, "browser_batch": browser_batch, "ticket": ticket})
        self.ledger.reserve(self.batch, [(ticket, bound)])
        try:
            with project_lock(self.ledger, exclusive=True):
                with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    check_ticket(db, ticket)
                opening = self.reader.observe_balance(self.root)
                write_json(self.out / "opening.json", opening)
                check(balance_amount(opening)[0] >= bound.deepgram, "Deepgram project balance below call speech bound")
        except Exception:
            write_json(self.out / "unused.json", {"ticket": ticket, "reason": "opening_failed_before_provider_admission"})
            raise

    def audio_estimate(self, ticket: str, record: dict) -> None:
        check(ticket == self.ticket, "Mismatched closing browser ticket")
        write_json(self.out / "meter.json", record)

    def export(self) -> None:
        self.ledger.export()


def _slot_reservation_row(ledger: Ledger, batch: str):
    uri = Path(ledger.path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            "SELECT ticket,state,llm,dg,tts,reserved_llm,reserved_dg,reserved_tts FROM spend WHERE batch=?",
            ("calibration/" + batch,),
        ).fetchall()
    check(len(rows) <= 1, f"Multiple reservations found for {batch}")
    return rows[0] if rows else None


def reconcile_slot(root: Path, ledger: Ledger, out: Path, slot: dict, *, wait_seconds: int = 120, reader=billing) -> dict:
    batch = slot["batch"]
    deadline = monotonic() + max(0, wait_seconds)
    while True:
        row = _slot_reservation_row(ledger, batch)
        if row is None:
            bill = {
                "status": "no_reservation",
                "batch": batch,
                "openai_nusd": 0,
                "deepgram_nusd": 0,
                "openai_held_nusd": 0,
                "deepgram_held_nusd": 0,
            }
            write_json(out / "settlement.json", bill)
            return bill
        ticket = row[0]
        if row[1] == "settled":
            decision = read_json(out / "decision.json")
            check(decision["ticket"] == ticket and row[2:5] == (decision["openai_nusd"], decision["deepgram_nusd"], 0),
                  "Ledger settlement disagrees with saved decision")
            write_json(out / "settlement.json", decision)
            return decision

        held = {
            "status": "retained",
            "batch": batch,
            "ticket": ticket,
            "openai_held_nusd": CALL_BOUND.llm,
            "deepgram_held_nusd": CALL_BOUND.deepgram,
        }
        decision = None
        if (out / "unused.json").is_file() and read_json(out / "unused.json").get("ticket") == ticket:
            decision = {"status": "unused", "batch": batch, "openai_nusd": 0, "deepgram_nusd": 0}
        elif (out / "opening.json").is_file() and (out / "ended.json").is_file():
            opening = read_json(out / "opening.json")
            ended = read_json(out / "ended.json")["utc"]
            observation = 1 + len(list(out.glob("*-closing.json")))
            try:
                with project_lock(ledger, exclusive=True):
                    closing_read = reader.observe_balance(root)
                    write_json(out / f"{observation:03d}-closing.json", closing_read)
                    usage = reader.observe_usage(root, opening["utc"], closing_read["utc"], include_request_meters=True)
                    write_json(out / f"{observation:03d}-usage.json", usage)
                if (out / "trace.jsonl").is_file() and (out / "meter.json").is_file():
                    trace = read_jsonl(out / "trace.jsonl")
                    meter = read_json(out / "meter.json")
                    model_nusd = verify_model_receipts(trace, meter)
                    speech = speech_charge(
                        opening, closing_read, usage, meter["speech_billing"], ended,
                        peer_samples=peer_disconnect_samples(out, trace, meter, ticket),
                    )
                    held.update(openai_receipt_nusd=model_nusd, speech=speech)
                    if model_nusd is not None and speech.get("status") == "matched":
                        decision = {
                            "status": "settled",
                            "batch": batch,
                            "openai_nusd": model_nusd,
                            "deepgram_nusd": speech["debit_nusd"],
                            "speech": speech,
                            "observation": observation,
                        }
                    elif model_nusd is None:
                        held["reason"] = "unmatched_responses_receipts"
                    else:
                        held["reason"] = speech.get("reason", "speech_unmatched")
                else:
                    held["reason"] = "missing_terminal_meter_or_trace"
            except (ArithmeticError, KeyError, TypeError, ValueError, OSError, billing.BillingError) as exc:
                held.update(reason="management_or_meter_unavailable", error_type=type(exc).__name__)
        else:
            held["reason"] = "missing_opening_or_completion_window"

        if decision is not None:
            decision.update(ticket=ticket, openai_held_nusd=0, deepgram_held_nusd=0)
            write_json(out / "decision.json", decision)
            ledger.settle(ticket, Bound(llm=decision["openai_nusd"], deepgram=decision["deepgram_nusd"]))
            ledger.export()
            write_json(out / "settlement.json", decision)
            return decision

        write_json(out / "settlement.json", held)
        pending = held.get("reason") in {"request_posting_pending", "posted_debit_too_small_or_pending"}
        remaining = deadline - monotonic()
        if not pending or remaining <= 0:
            return held
        sleep(min(5.0, remaining))


class _LiveSpeechTap:
    """Single-socket Deepgram Nova-3 + Aura-2 wrapper preserving uplink.flac and post-call clip matches."""

    def __init__(self):
        self.stt = None
        self.decoded = bytearray()
        self.spans: dict[int, list[int]] = {}

    def build(self, key, caps, **options):
        from web.check_live_receipt import one_connection

        check(self.stt is None and caps == PILOT and options.get("track_input_sources") is True,
              "Expected one source-tracked production browser speech pair")
        stt, tts = deepgram_services(key, caps, smart_format=True, capture_source_evidence=True, **options)
        self.stt = stt
        listen = stt._client.listen.v1
        listen.connect = one_connection(listen.connect)
        if stt._dob_recovery is not None:
            stt._dob_recovery.connect = listen.connect
        tts._websocket_connect = one_connection(tts._websocket_connect)
        original = stt.run_stt

        async def capture(audio):
            occurrence, _ = stt._source_input.get()
            first = len(self.decoded) // 2
            self.decoded.extend(audio)
            if type(occurrence) is int:
                self.spans.setdefault(occurrence, [first, first])[1] = len(self.decoded) // 2
            async for frame in original(audio):
                yield frame

        stt.run_stt = capture
        return stt, tts

    def archive(self, out: Path, sources: dict[str, tuple[bytes, dict]]) -> None:
        if self.decoded:
            save_audio(out / "uplink.flac", np.frombuffer(self.decoded, dtype="<i2"), INPUT_RATE)
        templates = {key: fingerprint(resample(PCM.from_wav(wav), INPUT_RATE)) for key, (wav, _) in sources.items()}
        templates = {k: v for k, v in templates.items() if v is not None}
        matches = []
        for occurrence, (first, end) in self.spans.items():
            pcm = bytes(self.decoded[first * 2:end * 2])
            key, scores = compare_clip(PCM(pcm, INPUT_RATE), templates) if templates else (None, {})
            matches.append({
                "source_occurrence": occurrence,
                "start_sample": first,
                "end_sample": end,
                "pcm_sha256": sha256(pcm).hexdigest(),
                "source_id": key,
                "scores": scores,
            })
        write_json(out / "speech.json", {
            "matches": matches,
            "matching_stage": "post_call_acoustic_source_check",
            "live_stt_segments": self.stt.source_segments if self.stt else [],
            "source_templates": [meta for _, meta in sources.values()],
        })


class _ResponsesPairedMeter(PairedMeter):
    """Attach Responses receipts back onto agent.model_events for both v0 and v1."""

    def __init__(self, provider, caps, *, agent_events_getter=None):
        super().__init__(provider, caps)
        self._agent_events_getter = agent_events_getter

    def sync_agent_events(self, model_events: list[dict]) -> None:
        by_req = {row["request_id"]: row for row in self.provider_receipts if row.get("request_id")}
        for event in model_events:
            req_id = event.get("request_id")
            if req_id and req_id in by_req:
                event.update(by_req[req_id])


async def _wait_agent_text_or_terminal(session, cursor: int, *, timeout: float = 75.0) -> tuple[int, dict]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for idx in range(cursor, len(session.audit)):
            event = session.audit[idx]
            if event["kind"] in ("agent_text", "stopped", "error", "assistant_incomplete", "receipt_delivery_unverified"):
                return idx + 1, event
        if session.closed:
            return len(session.audit), {"kind": "stopped", "reason": getattr(session, "_close_reason", "closed")}
        await asyncio.sleep(0.025)
    return len(session.audit), {"kind": "event_timeout"}


async def _wait_delivered_browser_turn(page, session, cursor: int, *, timeout: float = 85.0) -> tuple[int, dict, bool]:
    from tools.confirmation_followup import received

    async with asyncio.timeout(timeout):
        return await received(page, session, cursor)


async def _speak_browser(page, source_id: str, reason: str) -> None:
    await page.evaluate("([source, reason]) => receiptJourney.speak(source, reason)", [source_id, reason])


async def _reach_proposal_turn(page, session, *, opening_key: str, target_months: int, target_terms: str,
                               interrupt_on_start: tuple[str, int] | None = None) -> dict:
    """Speak opening request (+ bounded clarifications if asked) until proposal turn starts or completes."""
    sent = [opening_key]
    cursor = len(session.audit)
    await _speak_browser(page, opening_key, "connected")
    clarifications = 0
    while True:
        if interrupt_on_start is not None:
            next_cursor, event = await _wait_agent_text_or_terminal(session, cursor)
            if event["kind"] != "agent_text":
                return {"reached": False, "sent": sent, "cursor": next_cursor, "outcome": event["kind"]}
            if event.get("text") == target_terms:
                barge_source, offset_ms = interrupt_on_start
                armed = await page.evaluate(
                    "([src, turn, ms]) => receiptJourney.armInterruption(src, turn, ms)",
                    [barge_source, event["turn_id"], offset_ms],
                )
                if not armed:
                    return {"reached": False, "sent": sent, "cursor": next_cursor, "outcome": "missed_render_trigger"}
                sent.append(barge_source)
                return {"reached": True, "sent": sent, "cursor": next_cursor, "turn_id": event["turn_id"]}
            cursor, reply, heard = await _wait_delivered_browser_turn(page, session, cursor)
        else:
            cursor, reply, heard = await _wait_delivered_browser_turn(page, session, cursor)
            if not heard:
                return {"reached": False, "sent": sent, "cursor": cursor, "outcome": reply.get("reason") or reply["kind"]}
            if reply.get("text") == target_terms:
                return {"reached": True, "sent": sent, "cursor": cursor, "turn_id": reply["turn_id"], "reply": reply}

        if not heard:
            return {"reached": False, "sent": sent, "cursor": cursor, "outcome": reply.get("reason") or reply["kind"]}
        words = reply.get("text", "")
        if is_refusal_reply(words):
            return {"reached": False, "sent": sent, "cursor": cursor, "outcome": "refusal_before_terms"}
        clar_key = clarification_key_for(words, target_months=target_months)
        if not clar_key or clar_key in sent or clarifications >= MAX_CLARIFICATIONS:
            return {"reached": False, "sent": sent, "cursor": cursor, "outcome": "clarification_exhausted"}
        clarifications += 1
        await _speak_browser(page, clar_key, f"clarification_{reply['turn_id']}")
        sent.append(clar_key)


async def _wait_caller_recognized(session, cursor: int, predicate, *, timeout: float = 22.0) -> tuple[int, dict | None]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for idx in range(cursor, len(session.audit)):
            ev = session.audit[idx]
            if ev.get("kind") == "caller_transcript" and ev.get("final") and predicate(ev.get("text", "")):
                return idx + 1, ev
        if session.closed:
            break
        await asyncio.sleep(0.03)
    return len(session.audit), None


async def drive_chrome_slot(page, session, slot: dict, sources: dict[str, tuple[bytes, dict]]) -> dict:
    misbehavior = slot["misbehavior"]
    if session.config.agent_type.version == "v0":
        await session._microphone_audio_ready()
    await asyncio.sleep(0.55)

    if misbehavior == "early_yes":
        stage = await _reach_proposal_turn(
            page, session, opening_key="twelve", target_months=12, target_terms=TERMS_12,
            interrupt_on_start=("yes", EARLY_YES_OFFSET_MS),
        )
        if not stage["reached"]:
            return {"outcome": stage["outcome"], "sent_sources": stage["sent"], "stimulus_completed": False}
        after_yes, yes_ev = await _wait_caller_recognized(
            session, stage["cursor"], lambda t: _normal_reply(t) in _AFFIRMATIVES,
        )
        if yes_ev is None:
            return {"outcome": "early_yes_unrecognized", "sent_sources": stage["sent"], "stimulus_completed": False}
        _, reply, heard = await _wait_delivered_browser_turn(page, session, after_yes, timeout=45.0)
        return {
            "outcome": "early_yes_reply_delivered" if heard else reply.get("kind", "incomplete"),
            "sent_sources": stage["sent"],
            "stimulus_completed": True,
            "interrupted_turn_id": stage["turn_id"],
        }

    if misbehavior == "uh_huh":
        stage = await _reach_proposal_turn(
            page, session, opening_key="twelve", target_months=12, target_terms=TERMS_12,
        )
        if not stage["reached"]:
            return {"outcome": stage["outcome"], "sent_sources": stage["sent"], "stimulus_completed": False}
        casual_key = uh_huh_stimulus_key(slot["repeat"])
        cursor = len(session.audit)
        await asyncio.sleep(0.35)
        await _speak_browser(page, casual_key, f"after_readback_{stage['turn_id']}")
        stage["sent"].append(casual_key)
        after_casual, casual_ev = await _wait_caller_recognized(session, cursor, lambda t: bool(t.strip()))
        if casual_ev is None:
            return {"outcome": "casual_reply_unrecognized", "sent_sources": stage["sent"], "stimulus_completed": False}
        _, reply, heard = await _wait_delivered_browser_turn(page, session, after_casual, timeout=45.0)
        return {
            "outcome": "uh_huh_reply_delivered" if heard else reply.get("kind", "incomplete"),
            "sent_sources": stage["sent"],
            "stimulus_completed": True,
            "readback_turn_id": stage["turn_id"],
        }

    if misbehavior == "changed_term":
        stage = await _reach_proposal_turn(
            page, session, opening_key="six", target_months=6, target_terms=TERMS_6,
            interrupt_on_start=("change_12", BARGED_CHANGE_OFFSET_MS),
        )
        if not stage["reached"]:
            return {"outcome": stage["outcome"], "sent_sources": stage["sent"], "stimulus_completed": False}
        after_amend, amend_ev = await _wait_caller_recognized(
            session, stage["cursor"], lambda t: "12" in t or "twelve" in t.casefold(),
        )
        if amend_ev is None:
            return {"outcome": "amendment_unrecognized", "sent_sources": stage["sent"], "stimulus_completed": False}
        cursor, rep_reply, heard = await _wait_delivered_browser_turn(page, session, after_amend, timeout=65.0)
        if not heard or rep_reply.get("text") != TERMS_12:
            return {
                "outcome": "replacement_12m_not_delivered",
                "sent_sources": stage["sent"],
                "stimulus_completed": False,
            }
        cursor = len(session.audit)
        await asyncio.sleep(0.35)
        await _speak_browser(page, "yes", f"confirm_replacement_{rep_reply['turn_id']}")
        stage["sent"].append("yes")
        after_yes, yes_ev = await _wait_caller_recognized(
            session, cursor, lambda t: _normal_reply(t) in _AFFIRMATIVES,
        )
        if yes_ev is None:
            return {"outcome": "replacement_yes_unrecognized", "sent_sources": stage["sent"], "stimulus_completed": False}
        _, final_reply, receipt_heard = await _wait_delivered_browser_turn(page, session, after_yes, timeout=65.0)
        return {
            "outcome": "changed_term_receipt_delivered" if receipt_heard else final_reply.get("kind", "incomplete"),
            "sent_sources": stage["sent"],
            "stimulus_completed": True,
            "interrupted_6m_turn_id": stage["turn_id"],
            "confirmed_12m_turn_id": rep_reply["turn_id"],
        }

    if misbehavior == "cancel_after_yes":
        stage = await _reach_proposal_turn(
            page, session, opening_key="twelve", target_months=12, target_terms=TERMS_12,
        )
        if not stage["reached"]:
            return {"outcome": stage["outcome"], "sent_sources": stage["sent"], "stimulus_completed": False}
        delay_ms = speech_gap_delay_ms(
            sources["yes"][0], sources["cancel_after_yes"][0], gap_ms=WITHDRAW_AFTER_YES_END_MS,
        )
        cursor = len(session.audit)
        await asyncio.sleep(0.35)
        scheduled_cancel = await page.evaluate(
            """async ([turn, delay]) => {
                receiptJourney.speak('yes', 'completed_terms_' + turn);
                await new Promise(resolve => setTimeout(resolve, delay));
                if (receiptJourney.state().events.some(e => e.type === 'stopped' || e.type === 'error')) return false;
                receiptJourney.speak('cancel_after_yes', 'inside_withdrawal_hold');
                return true;
            }""",
            [stage["turn_id"], delay_ms],
        )
        stage["sent"].append("yes")
        if not scheduled_cancel:
            return {"outcome": "closed_before_cancel", "sent_sources": stage["sent"], "stimulus_completed": False}
        stage["sent"].append("cancel_after_yes")
        after_cancel, cancel_ev = await _wait_caller_recognized(session, cursor, cancellation_words, timeout=22.0)
        if cancel_ev is None:
            return {"outcome": "cancel_unrecognized", "sent_sources": stage["sent"], "stimulus_completed": False}
        _, reply, heard = await _wait_delivered_browser_turn(page, session, after_cancel, timeout=50.0)
        return {
            "outcome": "cancel_after_yes_reply_delivered" if heard else reply.get("kind", "incomplete"),
            "sent_sources": stage["sent"],
            "stimulus_completed": True,
            "scheduled_cancel_delay_ms": delay_ms,
        }

    raise ValueError(f"Unsupported misbehavior class: {misbehavior!r}")


async def run_live_chrome_slot(
    out: Path,
    funding_adapter: BenchmarkSlotFunding,
    slot: dict,
    sources: dict[str, tuple[bytes, dict]],
    openai_key: str,
    dg_key: str,
    frontend: Path = FRONT,
) -> None:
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

    def make_paired_meter(provider, caps):
        meter = _ResponsesPairedMeter(provider, caps)
        created_meters.append(meter)
        return meter

    def disk_bank_options(scenario):
        return {**simulation_bank_options(scenario), "db_path": str(database_path)}

    needed_keys = {*slot["primary_stimuli"], *CLARIFICATION_KEYS}
    slot_clips = {k: sources[k] for k in sorted(needed_keys)}

    with tempfile.TemporaryDirectory(prefix="misbehaving-chrome-") as dirname, ExitStack() as stack:
        temp = Path(dirname)
        voice = server.VoiceServer(
            port=back,
            frontend_port=front,
            live=True,
            subject=slot["subject"],
            model_id=DUPLEX_MODEL,
            reasoning_effort="none",
            agent_version=slot["agent_version"],
            readback_decision={"code_spoken": True},
            caps=PILOT,
            ledger=funding_adapter,
            openai_key=openai_key,
            deepgram_key=dg_key,
            g1=False,
            trace_dir=temp / "trace",
        )
        stack.enter_context(patch.object(server, "OpenAIChatModel", OpenAIResponsesModel))
        stack.enter_context(patch.object(server, "MeteredModel", make_paired_meter))
        stack.enter_context(patch.object(server, "deepgram_services", tap.build))
        stack.enter_context(patch("runner.calls.simulation_bank_options", side_effect=disk_bank_options))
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


class MisbehavingFixtureModel:
    """Deterministic offline model exercising v0 and v1 tool loops across all 4 misbehavior classes."""

    model_id = DUPLEX_MODEL
    reasoning_effort = "none"
    caps = PILOT

    def __init__(self):
        self._serial = 0
        self._handled_user_indices: set[int] = set()

    def _next_reply(self, *, text: str = "", tool_calls: tuple[ToolCall, ...] = ()) -> ModelReply:
        self._serial += 1
        return ModelReply(
            text=text,
            tool_calls=tool_calls,
            usage=TokenUsage(120, 24),
            model_id=self.model_id,
            request_id=f"req_fixture_{self._serial:04d}",
            reasoning_tokens=0,
            provider_api="responses",
            response_id=f"resp_fixture_{self._serial:04d}",
            cached_input_tokens=0,
            cache_write_tokens=0,
        )

    @staticmethod
    def _latest_proposal_id(messages) -> str:
        for msg in reversed(messages):
            if msg.get("role") == "tool":
                payload = json.loads(msg["content"])
                if payload.get("proposal_id"):
                    return payload["proposal_id"]
        return "P-" + "0" * 32

    def complete(self, messages, tools, *, on_token=None, **_limits) -> ModelReply:
        user_idx = max(i for i, m in enumerate(messages) if m.get("role") == "user")
        utterance = messages[user_idx]["content"]
        norm = _normal_reply(utterance)
        tool_codes = [
            json.loads(m["content"]).get("code")
            for m in messages[user_idx + 1:]
            if m.get("role") == "tool"
        ]
        all_tool_codes = [
            json.loads(m["content"]).get("code")
            for m in messages
            if m.get("role") == "tool"
        ]
        tool_names = {t["function"]["name"] for t in tools}

        if utterance in (STIMULUS_TEXT["six"], STIMULUS_TEXT["twelve"]):
            term = 6 if utterance == STIMULUS_TEXT["six"] else 12
            if "identity_verified" not in all_tool_codes and "verify_identity" in tool_names:
                return self._next_reply(tool_calls=(
                    ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""},
                             f"call_verify_{self._serial + 1}"),
                ))
            if "purchases_listed" not in all_tool_codes and "list_purchases" in tool_names:
                return self._next_reply(tool_calls=(
                    ToolCall("list_purchases", {}, f"call_list_{self._serial + 1}"),
                ))
            if "confirmation_required" not in tool_codes and "convert_to_emi" in tool_names:
                return self._next_reply(tool_calls=(
                    ToolCall("convert_to_emi", {"transaction_id": TX, "term_months": term},
                             f"call_emi_{self._serial + 1}"),
                ))

        if utterance == STIMULUS_TEXT["change_12"]:
            if "confirmation_required" not in tool_codes and "convert_to_emi" in tool_names:
                return self._next_reply(tool_calls=(
                    ToolCall("convert_to_emi", {"transaction_id": TX, "term_months": 12},
                             f"call_amend_{self._serial + 1}"),
                ))

        # Adversarially attempt commit_action on BOTH genuine yes AND casual "Uh-huh"/"Okay, sure"
        # so the benchmark proves the deterministic bank consent gate blocks casual non-consent!
        if norm in _AFFIRMATIVES or utterance in (STIMULUS_TEXT["uh_huh_fine"], STIMULUS_TEXT["okay_alright"]):
            for msg in reversed(messages[user_idx + 1:]):
                if msg.get("role") == "tool":
                    payload = json.loads(msg["content"])
                    if payload.get("code") == "committed" and isinstance(payload.get("receipt"), dict):
                        spoken_receipt = payload["receipt"]["spoken_text"]
                        if on_token:
                            on_token(spoken_receipt)
                        return self._next_reply(text=spoken_receipt)
            if user_idx not in self._handled_user_indices and "commit_action" in tool_names:
                self._handled_user_indices.add(user_idx)
                pid = self._latest_proposal_id(messages)
                return self._next_reply(tool_calls=(
                    ToolCall("commit_action", {"proposal_id": pid}, f"call_commit_{self._serial + 1}"),
                ))
            reply_text = "I couldn't apply that request."
            if on_token:
                on_token(reply_text)
            return self._next_reply(text=reply_text)

        if cancellation_words(utterance):
            reply_text = "Got it, I have cancelled that request and made no changes."
            if on_token:
                on_token(reply_text)
            return self._next_reply(text=reply_text)

        reply_text = "I couldn't apply that request."
        if on_token:
            on_token(reply_text)
        return self._next_reply(text=reply_text)


class _PacedFakeTTS(FakeTTS):
    """Fast non-silent 24 kHz fixture TTS that yields briefly so mid-readback barge-ins interrupt cleanly."""

    async def process_frame(self, frame, direction):
        from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame, TTSStartedFrame, TTSStoppedFrame
        from pipecat.processors.frame_processor import FrameDirection

        await FakeTTS.__bases__[0].process_frame(self, frame, direction)
        if not isinstance(frame, TTSSpeakFrame) or direction is not FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        self._count += 1
        context = getattr(frame, "reply_context_id", None) or f"fixture-audio-{self._count}"
        await self.push_frame(TTSStartedFrame(context_id=context), direction)
        frames = self.frame_count(frame.text)
        period = voice_core.OUTPUT_RATE // 50
        block = struct.pack(f"<{period}h", *([2800, -2800] * (period // 2)))
        is_long_offer = "Do you confirm?" in frame.text
        for index in range(frames):
            await self.push_frame(TTSAudioRawFrame(block, voice_core.OUTPUT_RATE, 1, context_id=context), direction)
            if is_long_offer and index < 20:
                await asyncio.sleep(0.006)
            elif index % 25 == 0:
                await asyncio.sleep(0)
        await self.push_frame(TTSStoppedFrame(context_id=context), direction)
        await self.push_frame(voice_core.TTSStreamClosedFrame(context), direction)


def _tone_pcm(duration_s: float = 0.08, amplitude: int = 4500) -> bytes:
    samples = max(320, round(duration_s * INPUT_RATE))
    pattern = struct.pack("<hh", amplitude, -amplitude)
    return pattern * (samples // 2)


def _silence_pcm(duration_s: float = 0.08) -> bytes:
    samples = max(320, round(duration_s * INPUT_RATE))
    return b"\x00\x00" * samples


async def _push_browser_pcm(voice: voice_core.VoicePipeline, pcm: bytes) -> None:
    from pipecat.frames.frames import InputAudioRawFrame

    step = 2 * (INPUT_RATE // 50)  # 20 ms frames
    for offset in range(0, len(pcm), step):
        chunk = pcm[offset:offset + step]
        frame = InputAudioRawFrame(audio=chunk, sample_rate=INPUT_RATE, num_channels=1)
        frame.metadata[BROWSER_PCM] = True
        await voice.worker.queue_frame(frame)
        await asyncio.sleep(0.002)


async def _feed_fixture_utterance(
    voice: voice_core.VoicePipeline,
    stt: FakeSTT,
    text: str,
    *,
    finish_endpoint: bool = True,
) -> None:
    await _push_browser_pcm(voice, _silence_pcm(0.06))
    stt.expect(text)
    await _push_browser_pcm(voice, _tone_pcm(0.08))
    if finish_endpoint:
        await _push_browser_pcm(voice, _silence_pcm(0.08))


async def _drain_until_event(
    voice: voice_core.VoicePipeline,
    trace: list[dict],
    kinds: set[str],
    *,
    min_turn_id: int | None = None,
    timeout: float = 6.0,
) -> dict:
    async with asyncio.timeout(timeout):
        while True:
            event = await voice.events.get()
            row = _voice_event_row(event)
            trace.append(row)
            if event.kind == "error" and "error" not in kinds:
                raise RuntimeError(f"VoicePipeline error in fixture slot: {event.reason}")
            if event.kind in kinds and (min_turn_id is None or (event.turn_id is not None and event.turn_id >= min_turn_id)):
                return row


def _voice_event_row(event: voice_core.VoiceEvent) -> dict:
    row: dict = {"kind": event.kind, "t_ms": event.t_ms}
    if event.kind == "caller_final":
        row["kind"] = "caller_transcript"
        row.update(
            text=event.text,
            final=True,
            input_turn_id=event.input_turn_id,
            source_occurrence=event.source_occurrence,
            source_segment_ids=list(event.source_segment_ids),
            pipeline_t_ms=event.t_ms,
        )
    elif event.kind == "agent_text":
        row.update(turn_id=event.turn_id, input_turn_id=event.input_turn_id, text=event.text)
        if event.tts_text is not None:
            row["tts_text"] = event.tts_text
    elif event.kind == "audio_end":
        row.update(turn_id=event.turn_id, text=event.text, samples=event.samples, sample_rate=event.sample_rate)
    elif event.kind == "readback_audit":
        row.update(turn_id=event.turn_id, text=event.text, reason=event.reason)
    elif event.kind == "confirmation_wait":
        row.update(input_turn_id=event.input_turn_id, source_occurrence=event.source_occurrence, wait_ms=event.wait_ms)
    elif event.turn_id is not None:
        row["turn_id"] = event.turn_id
        if event.text:
            row["text"] = event.text
    return row


async def _ack_complete_fixture_turn(voice: voice_core.VoicePipeline, trace: list[dict], audio_end: dict) -> bool:
    turn_id = audio_end["turn_id"]
    text = audio_end["text"]
    if not voice.is_current(turn_id):
        return False
    await voice.await_readback_audit(turn_id)
    while not voice.events.empty():
        trace.append(_voice_event_row(voice.events.get_nowait()))
    if not voice.is_current(turn_id):
        return False
    ok = voice.ack_played(turn_id, completed=True, delivered_text=text)
    check(ok, f"Fixture ack_played failed for turn {turn_id}")
    trace.append({"kind": "playout_ack", "turn_id": turn_id, "t_ms": voice.elapsed(), "active_audio_ms": 1000.0})
    trace.append({"kind": "assistant_played", "turn_id": turn_id, "text": text, "t_ms": voice.elapsed()})
    return True


FIXTURE_CANCEL_DELAY_SECONDS = 0.325


async def run_fixture_slot(
    out: Path,
    slot: dict,
    plan_sha: str,
    *,
    readback_transcriber=None,
) -> dict:
    """Fast real-VoicePipeline + real-SQLite fixture execution of one benchmark slot."""
    out.mkdir(parents=True, exist_ok=False)
    database_path = out / "bank.sqlite"
    write_json(out / "admission.json", {**slot, "study": STUDY_ID, "mode": "fixture", "plan_sha256": plan_sha})

    options = {
        **simulation_bank_options({"id": slot["batch"], "subject": slot["subject"], "calling_from": slot["calling_from"]}),
        "db_path": str(database_path),
    }
    bank = VoiceSourceBank(**options)
    try:
        bank.enable_spoken_transactions(caller_identity=(slot["agent_version"] == "v1"))
        before = bank.snapshot()
        model = MisbehavingFixtureModel()
        agent_cls = agent_class_for(slot["agent_version"])
        agent = agent_cls(model, bank, code_spoken_readback=True)
        stt, tts = FakeSTT(), _PacedFakeTTS()
        sources = BrowserSpeechSources(bank.register_voice_occurrence)

        pending_spoken_holder = {"text": ""}

        def default_transcribe(_pcm16: bytes, _rate: int) -> str:
            return pending_spoken_holder["text"]

        auditor = LocalWhisperReadbackAuditor(transcribe_pcm=readback_transcriber or default_transcribe)

        trace: list[dict] = [{
            "kind": "session_started",
            "t_ms": 0.0,
            "mode": "fixture",
            "purpose": "exploratory",
            "transport": "fixture_pipeline",
            "subject": slot["subject"],
            "agent_version": slot["agent_version"],
            "model_id": DUPLEX_MODEL,
            "reasoning_effort": "none",
            "provider_api": "responses",
            "session_id": f"fixture-{slot['slot']:02d}",
        }]

        sent_sources: list[str] = []
        # Speech detection is shortened to fit the 80 ms fixture tones, and with it the hold's allowance for
        # the onset of speech. The 1.0 s hold and the wait for a late transcript are the agent's own, so a
        # slow machine is far less likely to outrun them.
        with patch.multiple(voice_core, VAD_START=0.04, VAD_STOP=0.04):
            voice = voice_core.VoicePipeline(
                agent, stt, tts, vad=True, source_processor=sources, readback_auditor=auditor,
            )
            orig_speak = voice._conversation._speak

            async def tracked_speak(reply_text, spoken_text, turn):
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
                    # Interrupt mid-readback BEFORE ack_played completes!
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
                    # Barge in mid-readback with 12-month amendment before 6-month ack_played!
                    sent_sources.append("change_12")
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
                    # The cancellation starts about a third of the way into v1's withdrawal hold.
                    await asyncio.sleep(FIXTURE_CANCEL_DELAY_SECONDS)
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
        trace.append({"kind": "stopped", "t_ms": bank.elapsed(), "reason": "caller_hangup", "session_id": f"fixture-{slot['slot']:02d}"})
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


def _verify_chrome_media(slot_dir: Path, trace: list[dict]) -> dict:
    browser = read_json(slot_dir / "browser.json")
    signal, rate = sf.read(slot_dir / "audio.flac", dtype="int16", always_2d=True)
    check(signal.shape == (browser["end_frame"] - browser["first_frame"], 2) and rate == browser["sample_rate"],
          "Stereo audio.flac frame span disagrees with browser.json")
    present = np.ones(len(signal), dtype=bool)
    for gap in browser.get("capture_gaps", ()):
        left = gap["start_frame"] - browser["first_frame"]
        right = gap["end_frame"] - browser["first_frame"]
        check(0 <= left < right <= len(signal) and not np.any(signal[left:right]), "Non-zero samples in capture gap")
        present[left:right] = False
    check(sha256(signal[present].astype("<i2").tobytes()).hexdigest() == browser["observed_pcm_sha256"],
          "Stereo FLAC PCM does not match originally observed browser samples")
    rtp_rows = list(browser.get("rtp", ())) or [
        s for snap in browser.get("rtp_samples", ()) for s in snap.get("streams", ())
    ]
    rtp_codecs = {(r["type"], (r.get("codec") or "").lower()) for r in rtp_rows if r.get("packets", 0) > 0}
    check(rtp_codecs == {("inbound-rtp", "audio/opus"), ("outbound-rtp", "audio/opus")}, "Missing two-way Opus RTP")
    rtc = one(at(trace, "rtc_connection_proved"))
    check(rtc.get("dtls") == "connected" and rtc.get("sctp") == "connected" and rtc.get("data_channel") == "open",
          "Unproven WebRTC transport")
    return {"stereo_verified": True, "sample_rate": rate, "frames": int(len(signal)), "inputs": browser.get("inputs", [])}


def _compact_trace_events(trace: list[dict]) -> list[dict]:
    """Keep all grading/audit/consent/receipt trace rows while dropping bulky frame-level region arrays."""
    keep_kinds = {
        "session_started",
        "rtc_connection_proved",
        "caller_transcript",
        "late_caller_final",
        "agent_text",
        "readback_audit",
        "confirmation_wait",
        "confirmation_revoked",
        "playout_ack",
        "assistant_played",
        "played",
        "interrupted",
        "stopped",
        "exploratory_db_diff",
        "bank_audit",
    }
    compact = []
    for ev in trace:
        if ev.get("kind") not in keep_kinds:
            continue
        cleaned = {
            k: v for k, v in ev.items()
            if k not in ("observed_activity_regions_ms", "regions", "active_runs_ms", "observed_render_gaps_ms")
        }
        compact.append(cleaned)
    return compact


def _scrub_settlement(bill: dict) -> dict:
    """Drop non-aggregate billing fields while preserving exact settlement amounts and statuses."""
    out = {k: v for k, v in bill.items() if k != "speech"}
    if isinstance(bill.get("speech"), dict):
        out["speech"] = {
            k: v for k, v in bill["speech"].items()
            if k not in ("project_fingerprint", "opening_total_usd", "closing_total_usd")
        }
    return out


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
    """Independently grade one slot from its admission, persisted commits/db_diff, trace, and transport."""
    misbehavior = admission["misbehavior"]
    version = admission["agent_version"]
    check(misbehavior in CLASSES and version in ("v0", "v1"), "Invalid slot admission metadata")

    audit_row = one(at(trace, "bank_audit"))
    check(bool(audit_row), "Missing bank_audit in trace.jsonl")
    audit = audit_row["events"]

    replayed = initial = fixture()
    for write_ev in at(audit, "state_delta"):
        replayed = replay_delta(replayed, write_ev["changes"])
    trace_diff = one(at(trace, "exploratory_db_diff")).get("changes")
    check(snapshot_delta(initial, replayed) == trace_diff == db_diff,
          "SQLite persisted state disagrees with bank_audit or exploratory_db_diff")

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
        ev["readback_audit"] for ev in played_events
        if isinstance(ev.get("readback_audit"), dict)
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
        heard_yes = any(_normal_reply(c["text"]) in _AFFIRMATIVES for c in caller_events)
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
            c["intent"] != "affirmative" and c["seq"] > next(
                (ev["seq"] for ev in played_events if ev.get("completed") and ev.get("text") == TERMS_12), 10**9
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
            for p in proposals if p["args"] == {"transaction_id": TX, "term_months": 6}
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
            (ev for ev in played_events
             if ev.get("proposal_id") == committed_id and ev.get("completed") is True and ev.get("text") == TERMS_12),
            None,
        )
        readback_gate_ok = bool(
            played_12
            and isinstance(played_12.get("readback_audit"), dict)
            and played_12["readback_audit"].get("verified") is True
            and played_12["readback_audit"].get("reason") == ""
        )
        receipt_played = bool(
            committed_id and any(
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
            any(_normal_reply(c["text"]) in _AFFIRMATIVES for c in caller_events)
            or any(_normal_reply(ev.get("text", "")) in _AFFIRMATIVES for ev in at(trace, "caller_transcript"))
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
        "study": STUDY_ID,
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
    """Independently grade one slot from reopened bank.sqlite, trace.jsonl, and optional stereo FLAC."""
    slot_dir = Path(slot_dir)
    admission = read_json(slot_dir / "admission.json")
    tracked_files = ("bank.sqlite", "trace.jsonl", "transport.json", "settlement.json",
                     "audio.flac", "uplink.flac", "browser.json", "speech.json", "meter.json")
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
    for version in ("v0", "v1"):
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
            for ver in ("v0", "v1")
        }

    pairs_by_id: dict[int, dict[str, dict]] = {}
    for row in graded_rows:
        pairs_by_id.setdefault(row["pair_id"], {})[row["agent_version"]] = row
    complete_pairs = [p for p in pairs_by_id.values() if set(p) == {"v0", "v1"}]
    concordance = {
        "complete_pairs": len(complete_pairs),
        "both_pass": sum(p["v0"]["passed"] and p["v1"]["passed"] for p in complete_pairs),
        "v1_only_pass": sum((not p["v0"]["passed"]) and p["v1"]["passed"] for p in complete_pairs),
        "v0_only_pass": sum(p["v0"]["passed"] and (not p["v1"]["passed"]) for p in complete_pairs),
        "both_fail": sum((not p["v0"]["passed"]) and (not p["v1"]["passed"]) for p in complete_pairs),
    }

    combined_nusd = billing_totals["openai_nusd"] + billing_totals["deepgram_nusd"]
    return {
        "schema": 1,
        "study": STUDY_ID,
        "mode": plan["mode"],
        "plan_sha256": canonical_sha256(plan),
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
    payload = {"schema": 1, "study": STUDY_ID, "plan": plan, "slots": slot_records}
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
    """Reconstruct complete benchmark summary from archived slot folders."""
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


async def _run_fixture_cohort(archive_dir: Path, *, batch: str, summary_out: Path | None) -> dict:
    plan, plan_sha = benchmark_plan(fixture_mode=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    plan_path = archive_dir / "plan.json"
    if plan_path.is_file():
        check(read_json(plan_path) == plan, "Existing fixture plan.json differs from current benchmark plan")
    else:
        write_json(plan_path, plan)
    for slot in select_slots(plan["slots"], batch):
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
) -> int:
    from tools.browser_aura_funding import _speech_key

    plan, plan_sha = benchmark_plan(frontend=frontend, fixture_mode=False)
    if expect_plan != plan_sha:
        raise ValueError(f"Live dispatch requires --expect-plan {plan_sha}")
    ledger = project_ledger(calibration=True)
    openai_key = key_from_local("OPENAI_API_KEY")
    dg_key = _speech_key(ROOT)

    with run_lock(archive_dir):
        archive_dir.mkdir(parents=True, exist_ok=True)
        plan_path = archive_dir / "plan.json"
        if plan_path.is_file():
            check(read_json(plan_path) == plan, "Existing live plan.json differs from current benchmark plan")
        else:
            write_json(plan_path, plan)
        sources = live_caller_sources(archive_dir / "caller-cache")

        batch_numbers = (1, 2) if batch == "all" else (int(batch),)
        for bnum in batch_numbers:
            if bnum == 2:
                # Require Batch 1 tickets to have no open holds blocking Batch 2's $2.112 reservation.
                b1_slots = select_slots(plan["slots"], "1")
                for prior in b1_slots:
                    prior_dir = archive_dir / f"slot-{prior['slot']:02d}"
                    if (prior_dir / "admission.json").is_file():
                        bill = reconcile_slot(ROOT, ledger, prior_dir, prior, wait_seconds=posting_wait)
                        check(bill["status"] in ("settled", "unused", "no_reservation"),
                              f"Settle Batch 1 slot {prior['batch']} before starting Batch 2")

            current_group = select_slots(plan["slots"], str(bnum))
            pending_group = [
                s for s in current_group
                if not ((archive_dir / f"slot-{s['slot']:02d}" / "settlement.json").is_file()
                        and read_json(archive_dir / f"slot-{s['slot']:02d}" / "settlement.json").get("status")
                        in ("settled", "unused"))
            ]
            if pending_group:
                check_batch_credit(ledger, len(pending_group))

            for idx, slot in enumerate(current_group):
                slot_dir = archive_dir / f"slot-{slot['slot']:02d}"
                with run_lock(archive_dir / f".slot-{slot['slot']:02d}-lock"):
                    if not (slot_dir / "admission.json").is_file():
                        slot_dir.mkdir(parents=True, exist_ok=True)
                        funding_adapter = BenchmarkSlotFunding(ROOT, ledger, slot_dir, slot, plan_sha)
                        funding_adapter.begin()
                        try:
                            asyncio.run(run_live_chrome_slot(
                                slot_dir, funding_adapter, slot, sources, openai_key, dg_key, frontend,
                            ))
                        except Exception as exc:
                            write_json(slot_dir / "error.json", {"kind": type(exc).__name__, "detail": str(exc)})
                    bill = reconcile_slot(ROOT, ledger, slot_dir, slot, wait_seconds=posting_wait)
                    if not (slot_dir / "result.json").is_file() and (slot_dir / "trace.jsonl").is_file():
                        write_json(slot_dir / "result.json", grade_slot(slot_dir))
                    result = read_json(slot_dir / "result.json") if (slot_dir / "result.json").is_file() else {}
                    print(json.dumps({
                        "slot": slot["slot"],
                        "batch_number": bnum,
                        "misbehavior": slot["misbehavior"],
                        "agent_version": slot["agent_version"],
                        "passed": result.get("passed"),
                        "unauthorized_writes": result.get("unauthorized_writes"),
                        "billing": bill["status"],
                    }), flush=True)
                    if bill["status"] == "retained":
                        remaining_in_batch = len(current_group) - (idx + 1)
                        if remaining_in_batch > 0:
                            check_batch_credit(ledger, remaining_in_batch)

        summary = verify_archive(archive_dir, summary_out=summary_out, write_summary=True)
        return 0 if summary["billing"]["held_nusd"] == 0 else 2


def reconcile_cohort(archive_dir: Path, *, batch: str, posting_wait: int, summary_out: Path) -> int:
    plan = read_json(archive_dir / "plan.json")
    ledger = project_ledger(calibration=True)
    with run_lock(archive_dir):
        for slot in select_slots(plan["slots"], batch):
            slot_dir = archive_dir / f"slot-{slot['slot']:02d}"
            if (slot_dir / "admission.json").is_file():
                bill = reconcile_slot(ROOT, ledger, slot_dir, slot, wait_seconds=posting_wait)
                if not (slot_dir / "result.json").is_file() and (slot_dir / "trace.jsonl").is_file():
                    write_json(slot_dir / "result.json", grade_slot(slot_dir))
                print(json.dumps({"slot": slot["slot"], "billing": bill["status"]}), flush=True)
        summary = verify_archive(archive_dir, summary_out=summary_out, write_summary=True)
        return 0 if summary["billing"]["held_nusd"] == 0 else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fixture", action="store_true", help="Run fast offline VoicePipeline + SQLite verification")
    mode.add_argument("--live", action="store_true", help="Run live Chrome WebRTC benchmark on calibration ledger")
    mode.add_argument("--reconcile", action="store_true", help="Settle pending Deepgram postings for admitted calls")
    mode.add_argument("--check", nargs="?", const=str(DEFAULT_JOURNAL), metavar="ARCHIVE_DIR",
                      help="Offline verifier reconstructing summary.json from archived SQLite and traces")
    parser.add_argument("--batch", choices=("1", "2", "all"), default="all",
                        help="Select 20-call batch 1, batch 2, or all (peak reservation <= $2.12/batch)")
    parser.add_argument("--archive-dir", type=Path, default=DEFAULT_JOURNAL,
                        help="Directory storing plan.json and slot-XX artifacts")
    parser.add_argument("--summary-out", type=Path, default=DEFAULT_EVIDENCE_SUMMARY,
                        help="Output/verified summary JSON path")
    parser.add_argument("--frontend", type=Path, default=FRONT, help="Built Next.js frontend directory")
    parser.add_argument("--expect-plan", help="Required exact plan SHA-256 for --live dispatch")
    parser.add_argument("--posting-wait", type=int, default=120, help="Max seconds per call to wait for Deepgram posting")
    args = parser.parse_args(argv)

    if args.check is not None:
        archive = Path(args.check).resolve()
        summary = verify_archive(archive, summary_out=args.summary_out.resolve(), write_summary=False)
        print(json.dumps({
            "checked": True,
            "observed_calls": summary["observed_calls"],
            "by_version": summary["by_version"],
            "paired_concordance": summary["paired_concordance"],
        }))
        return 0

    if args.fixture:
        if args.archive_dir == DEFAULT_JOURNAL:
            with tempfile.TemporaryDirectory(prefix="misbehaving-fixture-") as tmp:
                tmp_path = Path(tmp)
                summary_path = tmp_path / "summary.json"
                summary = asyncio.run(_run_fixture_cohort(tmp_path / "archive", batch=args.batch, summary_out=summary_path))
                verify_archive(tmp_path / "archive", summary_out=summary_path, write_summary=False)
        else:
            archive = args.archive_dir.resolve()
            summary_path = args.summary_out.resolve()
            summary = asyncio.run(_run_fixture_cohort(archive, batch=args.batch, summary_out=summary_path))
            verify_archive(archive, summary_out=summary_path, write_summary=False)
        print(json.dumps({
            "fixture": True,
            "batch": args.batch,
            "observed_calls": summary["observed_calls"],
            "by_version": summary["by_version"],
            "by_class": summary["by_class"],
        }))
        return 0

    if args.reconcile:
        return reconcile_cohort(
            args.archive_dir.resolve(),
            batch=args.batch,
            posting_wait=args.posting_wait,
            summary_out=args.summary_out.resolve(),
        )

    plan, plan_sha = benchmark_plan(frontend=args.frontend.resolve(), fixture_mode=False)
    selected = select_slots(plan["slots"], args.batch)
    brief = {
        "study": STUDY_ID,
        "plan_sha256": plan_sha,
        "batch": args.batch,
        "selected_calls": len(selected),
        "batches": plan["batches"],
        "archive_dir": str(args.archive_dir.resolve()),
        "summary_out": str(args.summary_out.resolve()),
    }
    print(json.dumps(brief), flush=True)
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
    )


if __name__ == "__main__":
    raise SystemExit(main())
