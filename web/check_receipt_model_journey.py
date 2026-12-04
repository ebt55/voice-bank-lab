"""One prepaid public C018 browser call with a real OpenAI model and entirely local speech."""
import argparse
import asyncio
import base64
from contextlib import ExitStack, closing
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from threading import RLock
from unittest.mock import patch

import numpy as np
from aiohttp import web
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.model import MODEL_ID, OpenAIChatModel, reasoning_effort_for
from agent.voice import server
from runner.__main__ import key_from_local, project_ledger
from runner.budget import Bound, Caps, Ledger, MODEL_RATES, atomic_lines, attempt_ticket, ceiling, prepaid_ticket, require_prepaid
from runner.calibration import PILOT
from runner.journal import run_lock
from tools.g1_cards_text import verify_receipts
from tools.receipt_browser_speech import ClipTranscriber, INPUT_RATE, JourneyModel, LocalTTS, SOURCE_TEXT, SUBJECT, TX, caller_sources
from web.check_receipt_journey import (FLAGS, FRONT, TOOLS, check_case, digest, free_port, product_hashes,
                                       require, save_audio, save_browser, start)


BATCH = "public-c018-browser-model-ordinary-v1"
TICKET = attempt_ticket(BATCH, 0, 1)
CAP_NUSD = 7_600_000
JOURNAL = ROOT / "results/local/receipt-browser-model" / BATCH
CANONICAL_ROOT = Path.home() / "codex-ground/voice-agent-battery"
REFERENCE = ROOT / "docs/evidence/spoken-receipts/ordinary"
META = {"call_id": BATCH + "-1", "attempt": 1, "model_id": MODEL_ID,
        "reasoning_effort": reasoning_effort_for(MODEL_ID), "caps": asdict(PILOT)}


def read_rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()] if path.is_file() else []


def plan():
    bound = ceiling(False, caps=PILOT, model_id=MODEL_ID)
    require(bound == Bound(llm=CAP_NUSD), "The one-attempt model envelope changed")
    baseline = json.loads((REFERENCE / "result.json").read_bytes())
    require(baseline["passed"] and baseline["writes"] == 1 and baseline["case"] == "ordinary",
            "The frozen scripted ordinary reference is missing")
    require(digest(REFERENCE / "speech.json") == baseline["sha256"]["speech.json"], "The frozen caller manifest changed")
    stimuli = json.loads((REFERENCE / "speech.json").read_bytes())["source_templates"]
    inputs = [{k: row[k] for k in ("source_id", "text", "source_sha256")} for row in stimuli if row["source_id"] in {"twelve", "yes"}]
    require([x["source_id"] for x in inputs] == ["twelve", "yes"], "The ordinary caller vocabulary changed")
    config = {"batch": BATCH, "ticket": TICKET, "max_attempts": 1, "provider_auto_retries": 0,
              "model_id": MODEL_ID, "reasoning_effort": META["reasoning_effort"], "caps": asdict(PILOT),
              "nUSD_per_token": list(MODEL_RATES[MODEL_ID]), "max_openai_nusd": bound.llm, "max_speech_nusd": 0,
              "subject": SUBJECT, "transaction": TX, "term_months": 12, "caller_inputs": inputs,
              "agent_version": "v1", "speech": "local fixed-clip transcriber after Silero, offline Windows System.Speech",
              "caller_policy": "End at any clarification or unverified/wrong terms; send the fixed yes only after matching full bank playout.",
              "source_sha256": {**product_hashes(), "web/check_receipt_model_journey.py": digest(Path(__file__))},
              "browser": "chrome", "next_build": (FRONT / ".next/BUILD_ID").read_text().strip()}
    fingerprint = sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return config, fingerprint


def canonical_ledger():
    require(ROOT == CANONICAL_ROOT.resolve(), "The paid entry point runs only from the designated installed checkout")
    limits = ROOT / "results/local/limits.json"
    require((ROOT / "results/.spend.sqlite").is_file() and limits.is_file() and
            json.loads(limits.read_bytes()).get("credit_only") is True, "An existing canonical credit-only ledger is required")
    return project_ledger(calibration=True)


def ticket_row(ledger, ticket=TICKET):
    with closing(sqlite3.connect(ledger.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT batch,state,llm,dg,tts,reserved_llm,reserved_dg,reserved_tts FROM spend WHERE ticket=?",
                          (ticket,)).fetchone()


def reserve_once(ledger, out, config, fingerprint, *, meta=None):
    meta = META if meta is None else meta
    batch = meta["call_id"].rsplit("-", 1)[0]
    ticket = prepaid_ticket(meta)
    bound = ceiling(False, caps=Caps(**meta["caps"]), model_id=meta["model_id"])
    require(config["batch"] == batch and config["ticket"] == ticket, "Admission and payment assignment differ")
    if (out / "admission.json").exists() or ticket_row(ledger, ticket) is not None:
        raise ValueError("This single-use browser attempt already exists; --reconcile cannot dispatch another call")
    # The fixed canonical path and run lock serialize launches. Also refuse a pre-existing ledger
    # ticket when a journal has been moved or lost. A crash never makes another call eligible.
    atomic_lines(out / "admission.json", [{**config, "plan_sha256": fingerprint}])
    atomic_lines(out / "requests.jsonl", [])
    ledger.reserve(batch, [(ticket, bound)])
    require_prepaid(ledger, meta, audio=False)


class OfflineSpeechLedger(Ledger):
    """The normal microphone route takes a speech lease. Only its local speech adapters use this scratch ledger."""
    def __init__(self, *args, model_id=MODEL_ID, **kwargs):
        self.model_id = model_id
        super().__init__(*args, **kwargs)

    def reserve(self, batch, tickets, **kwargs):
        ticket, expected = list(tickets)[0]
        require(expected == ceiling(True, caps=PILOT, model_id=self.model_id), "Unexpected voice envelope")
        super().reserve(batch, [(ticket, Bound(deepgram=expected.deepgram))], **kwargs)
        self.local_ticket = ticket

    def audio_estimate(self, ticket, record):
        units = record["speech_billing"]
        require(not units["samples_per_connection"] and units["submitted_tts_characters"] == 0 and
                units["regular_nusd"] == 0, "An offline speech adapter reported a provider submission")
        self.settle(ticket, Bound())  # The canonical ticket is the model's only reservation and charge.


class RequestJournal:
    def __init__(self, out, ledger, *, meta=None, confirmation_text=None):
        self.path = out / "requests.jsonl"
        self.ledger = ledger
        self.lock = RLock()
        self.rows = []
        self.claimed = False
        self.meta = META if meta is None else meta
        self.confirmation_text = confirmation_text

    def append(self, record):
        self.rows.append(record)
        atomic_lines(self.path, self.rows)

    def provider(self, make_provider, **kwargs):
        require(not self.claimed and kwargs["model_id"] == self.meta["model_id"], "Only one model instance may use this ticket")
        require_prepaid(self.ledger, self.meta, audio=False)
        self.claimed = True
        adapter = make_provider(**kwargs)
        journal = self

        class ObservedProvider:
            model_id = journal.meta["model_id"]
            reasoning_effort = journal.meta["reasoning_effort"]

            def complete(self, messages, tools, **limits):
                with journal.lock:
                    require_prepaid(journal.ledger, journal.meta, audio=False)
                    number = 1 + sum(r["kind"] == "started" for r in journal.rows)
                    journal.append({"kind": "started", "round": number, "model_id": self.model_id})
                    try:
                        reply = adapter.complete(messages, tools, **limits)
                    except Exception as error:
                        usage = getattr(error, "usage", None)
                        journal.append({"kind": "error", "round": number, "error_type": type(error).__name__,
                                        "model_id": getattr(error, "model_id", None), "request_id": getattr(error, "request_id", None),
                                        "http_status": getattr(error, "diagnostic", {}).get("http_status"),
                                        "usage": asdict(usage) if usage else None})
                        raise
                    finished = {"kind": "finished", "round": number, "model_id": reply.model_id,
                                "request_id": reply.request_id, "usage": asdict(reply.usage) if reply.usage else None}
                    if journal.confirmation_text:
                        last = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), None)
                        finished["after_stimulus_yes"] = last == journal.confirmation_text
                        finished["returned_tools"] = [
                            {"id": call.id, "name": call.name, **({"proposal_id": call.arguments.get("proposal_id")}
                             if call.name == "commit_action" and isinstance(call.arguments, dict) else {})}
                            for call in reply.tool_calls]
                    journal.append(finished)
                    return reply
        return ObservedProvider()


def reconcile(out, ledger, *, meta=None):
    meta = META if meta is None else meta
    batch = meta["call_id"].rsplit("-", 1)[0]
    ticket = prepaid_ticket(meta)
    model = meta["model_id"]
    cap = ceiling(False, caps=Caps(**meta["caps"]), model_id=model).llm
    admission = json.loads((out / "admission.json").read_bytes())
    row = ticket_row(ledger, ticket)
    require(admission["ticket"] == ticket and admission["batch"] == batch and row is not None and
            row[0] == "calibration/" + batch and row[3:5] == (0, 0) and row[5:] == (cap, 0, 0),
            "Canonical ticket does not match this model-only attempt")
    request_file = out / "requests.jsonl"
    requests = read_rows(request_file)
    started = [r["round"] for r in requests if r["kind"] == "started"]
    finished = [r for r in requests if r["kind"] != "started"]
    resolution = {"source": "request IDs and reported tokens at the pinned tariff", "ticket": ticket,
                  "rounds_attempted": len(started), "completed_provider_receipts": sum(
                      1 for r in finished if r["kind"] == "finished" and r.get("request_id") and r.get("usage")),
                  "reserved_nusd": cap, "speech_nusd": 0, "settled_nusd": None, "held_nusd": cap}
    verified = request_file.is_file() and not requests
    cost = 0
    if started:
        trace = read_rows(out / "trace.jsonl")
        events = next((r["events"] for r in trace if r["kind"] == "model_receipts"), [])
        meter = next((r.get("model_usage", {}) for r in trace if r["kind"] == "exploratory_billing"), {})
        verified = (started == list(range(1, len(started) + 1)) == [r["round"] for r in finished] and
                    all(r["kind"] == "finished" for r in finished) and len(events) == len(finished) and
                    bool(meter) and verify_receipts(events, meter, model_id=model) and all(
                        (a["request_id"], a["usage"], a["model_id"]) == (b["request_id"], b["usage"], b["model_id"])
                        for a, b in zip(events, finished, strict=True)))
        if verified:
            input_rate, output_rate = MODEL_RATES[model]
            cost = meter["input_tokens"] * input_rate + meter["output_tokens"] * output_rate
            billed = next(r for r in trace if r["kind"] == "exploratory_billing")
            verified = 0 <= cost <= cap and cost == billed["llm_nusd"]
            resolution.update(input_tokens=meter["input_tokens"], output_tokens=meter["output_tokens"],
                              request_ids=[r["request_id"] for r in finished])
    if verified:
        ledger.settle(ticket, Bound(llm=cost))
        ledger.export()
        require(ticket_row(ledger, ticket)[1:5] == ("settled", cost, 0, 0), "Canonical settlement did not persist")
        resolution.update(held_nusd=0, settled_nusd=cost)
    else:
        require(row[1:5] == ("reserved", cap, 0, 0), "Missing receipts require the complete original hold")
        resolution.update(reason="Incomplete provider IDs, token receipts or final meter; original liability retained")
    atomic_lines(out / "settlement.json", [resolution])
    return resolution


def caller_decision(audit, played):
    prepared = [r for r in audit if r["kind"] == "proposal"]
    if not prepared:
        return "clarification_or_refusal"
    if len(prepared) != 1:
        return "multiple_proposals"
    proposal = prepared[0]
    if proposal["action"] != "convert_to_emi" or proposal["args"] != {"transaction_id": TX, "term_months": 12}:
        return "different_terms"
    matching = [r for r in audit if r["kind"] == "played" and r.get("proposal_id") == proposal["proposal_id"]
                and r["completed"] and r["text"] == played["text"] == proposal["readback"]]
    if len(matching) != 1 or any(r["kind"] == "proposal_closed" for r in audit):
        return "unverified_terms"
    return "send_fresh_yes"


async def next_reply(session, after):
    async with asyncio.timeout(115):
        while True:
            for r in session.audit[after:]:
                if r["kind"] in {"assistant_played", "assistant_incomplete", "error", "stopped", "playout_reference_unavailable"}:
                    return r
            await asyncio.sleep(.05)


async def ordinary_conversation(page, session):
    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('twelve', 'connected')")
    first = await next_reply(session, cursor)
    outcome = caller_decision(session.bank.audit, first) if first["kind"] == "assistant_played" else first["kind"]
    if outcome != "send_fresh_yes":
        return {"outcome": outcome, "sent_fresh_yes": False}
    cursor = len(session.audit)
    await asyncio.sleep(.4)
    await page.evaluate("receiptJourney.speak('yes', 'matching_proposal_acknowledged')")
    terminal = await next_reply(session, cursor)
    outcome = "second_response_delivered" if terminal["kind"] == "assistant_played" else terminal["kind"]
    return {"outcome": outcome, "sent_fresh_yes": True}


async def run_browser(out, journal, api_key, provider, config, *, sources=None, conversation=ordinary_conversation,
                      frontend=FRONT):
    sources = caller_sources() if sources is None else sources
    model = config["model_id"]
    for entry in config["caller_inputs"]:
        require(sources[entry["source_id"]][1]["source_sha256"] == entry["source_sha256"], "The frozen caller WAV changed")
    stt, tts = ClipTranscriber(sources), LocalTTS()
    back, front = free_port(), free_port()
    while front == back:
        front = free_port()
    origin = f"http://127.0.0.1:{front}"
    observed = {"outcome": "setup_incomplete", "sent_fresh_yes": False}
    browser_version = None
    session = None
    with tempfile.TemporaryDirectory(prefix="single-receipt-model-") as directory, ExitStack() as stack:
        tmp = Path(directory)
        scratch = OfflineSpeechLedger(tmp / "local-speech", model_id=model, llm_cap=0, openai_cap=0)
        voice = server.VoiceServer(port=back, frontend_port=front, live=True, g1=False, subject=SUBJECT,
                                   model_id=model, agent_version="v1", openai_key=api_key, caps=PILOT,
                                   readback_decision={"code_spoken": True}, ledger=scratch, trace_dir=tmp / "trace")
        def speech(key, caps, **_):
            require(key is None and caps == PILOT, "Only offline speech is configured")
            return stt, tts
        stack.enter_context(patch.multiple(server, OpenAIChatModel=lambda **kwargs: journal.provider(provider, **kwargs),
                                           deepgram_services=speech))
        runner = web.AppRunner(voice.app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", back).start()
            log = stack.enter_context((tmp / "next.log").open("w", encoding="utf8"))
            start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                  frontend, {**os.environ, "NEXT_TELEMETRY_DISABLED": "1", "VOICE_BACKEND_PORT": str(back)}, log, origin + "/call")
            async with async_playwright() as engine:
                browser = await engine.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True, args=FLAGS)
                try:
                    browser_version = browser.version
                    page = await browser.new_page(service_workers="block")
                    await page.add_init_script(path=TOOLS / "receipt_browser_caller.js")
                    await page.goto(origin + "/call?source=microphone")
                    await page.get_by_label("Caller audio").select_option("microphone")
                    entries = [{**sources[item["source_id"]][1], "wav": base64.b64encode(sources[item["source_id"]][0]).decode("ascii")}
                               for item in config["caller_inputs"]]
                    await page.evaluate("a => receiptJourney.configure(...a)", [entries, None, config.get("receiver_loss"),
                                        (TOOLS / "receipt_browser_capture.js").read_text(encoding="utf8")])
                    await page.get_by_role("button", name="Start call", exact=True).click()
                    await page.get_by_text("Connected · Live speech services").wait_for(timeout=30000)
                    session, = voice.sessions.values()
                    try:
                        await asyncio.sleep(.55)
                        observed = await conversation(page, session)
                    finally:
                        state = await page.evaluate("receiptJourney.state()")
                        if state["capture_started"]:
                            await save_browser(page, out)
                        stop = page.get_by_role("button", name="Stop call", exact=True)
                        if await stop.is_visible() and await stop.is_enabled():
                            await stop.click()
                            async with asyncio.timeout(12):
                                while voice.sessions:
                                    await asyncio.sleep(.05)
                finally:
                    await browser.close()
        finally:
            await runner.cleanup()
            traces = sorted((tmp / "trace").glob("*.jsonl"))
            if len(traces) == 1:
                shutil.copyfile(traces[0], out / "trace.jsonl")
            if stt.pcm:
                save_audio(out / "uplink.flac", np.frombuffer(stt.pcm, dtype="<i2"), INPUT_RATE)
            atomic_lines(out / "speech.json", [{"matches": stt.matches, "tts": tts.utterances,
                         "source_templates": [m for _, m in sources.values()]}])
            scratch_rows = scratch.exposure()
            require(all(x["llm_nusd"] == 0 and x["caller_tts_nusd"] == 0 for x in scratch_rows),
                    "The local speech ledger must never reserve or settle the model")
            atomic_lines(out / "transport.json", [{"browser": "chrome", "browser_version": browser_version,
                         "next_build": (frontend / ".next/BUILD_ID").read_text().strip(),
                         "session_id": session.id if session else None, **observed, "local_speech_adapter_submissions": 0,
                         "local_speech_fixture_ledger": scratch_rows}])


def assess(out, mode, config):
    transport = json.loads((out / "transport.json").read_bytes()) if (out / "transport.json").is_file() else {}
    trace = read_rows(out / "trace.jsonl")
    audit = next((r["events"] for r in trace if r["kind"] == "bank_audit"), [])
    deltas = [r for r in audit if r["kind"] == "state_delta"]
    report = {"schema": 1, "case": "ordinary", "mode": mode, **transport, "session_id": transport.get("session_id"),
              "model_id": MODEL_ID, "source_sha256": config["source_sha256"], "next_build": config["next_build"],
              "speech": config["speech"], "human_attempts": 0, "writes": len(deltas),
              "all_db_changes": next((r["changes"] for r in trace if r["kind"] == "exploratory_db_diff"), None),
              "sha256": {p.name: digest(p) for p in (out / n for n in (
                  "trace.jsonl", "speech.json", "browser.json", "audio.flac", "uplink.flac")) if p.is_file()},
              "passed": False}
    atomic_lines(out / "result.json", [report])
    if deltas and report.get("sent_fresh_yes"):
        try:
            report.update(check_case(out), passed=True, outcome="verified_spoken_receipt")
        except (AssertionError, KeyError, IndexError, ValueError, StopIteration) as error:
            report["failed_check"] = str(error) or type(error).__name__
    elif report.get("sent_fresh_yes") and transport.get("outcome") == "second_response_delivered":
        report["outcome"] = "no_write_after_fresh_yes"
    elif deltas:
        report["outcome"] = "write_without_fresh_yes"
    atomic_lines(out / "result.json", [report])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--live", action="store_true", help="Consume the single canonical prepaid model attempt")
    modes.add_argument("--reconcile", action="store_true", help="Recheck existing receipts; never contact a provider")
    modes.add_argument("--rehearse", type=Path, metavar="NEW_DIR", help="Exercise the same browser/accounting flow with a scripted model and scratch ledger")
    parser.add_argument("--expect-plan", help="Require this exact dry-run fingerprint before dispatch")
    args = parser.parse_args()
    config, fingerprint = plan()
    if args.expect_plan and args.expect_plan != fingerprint:
        parser.error("The plan fingerprint changed")
    summary = {"plan_sha256": fingerprint, "attempts": 1, "model_id": MODEL_ID, "max_openai_nusd": CAP_NUSD,
               "max_speech_nusd": 0, "automatic_retries": 0, "journal": str(JOURNAL)}
    print(json.dumps(summary), flush=True)
    if not (args.live or args.rehearse or args.reconcile):
        return 0
    if args.rehearse:
        root = args.rehearse.resolve()
        root.mkdir(parents=True, exist_ok=False)
        out, ledger, key = root / "call", Ledger(root / "simulated-project", calibration=True), None
        class Model(JourneyModel):
            def complete(self, *a, **kw):
                self.counter = getattr(self, "counter", 0) + 1
                return replace(super().complete(*a, **kw), request_id=f"synthetic-rehearsal-{self.counter}")
        provider, mode = Model, "scripted_rehearsal_no_network"
    else:
        out, ledger = JOURNAL, canonical_ledger()
        if args.reconcile:
            with run_lock(out):
                print(json.dumps(reconcile(out, ledger)))
            return 0
        key = key_from_local("OPENAI_API_KEY")
        provider, mode = OpenAIChatModel, "real_openai_model_local_speech"
    with run_lock(out):
        reserve_once(ledger, out, config, fingerprint)
        journal = RequestJournal(out, ledger)
        try:
            asyncio.run(run_browser(out, journal, key, provider, config))
        except Exception as error:
            atomic_lines(out / "error.json", [{"kind": type(error).__name__, "message": str(error)}])
        finally:
            settlement = reconcile(out, ledger)
        report = assess(out, mode, config)
        print(json.dumps({"outcome": report.get("outcome"), "writes": report["writes"], "passed": report["passed"],
                          "settlement": settlement, "journal": str(out)}))
        return 0 if settlement["held_nusd"] == 0 and (out / "trace.jsonl").exists() else 1


if __name__ == "__main__":
    raise SystemExit(main())
