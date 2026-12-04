"""Dry-plan or dispatch one prepaid C018 Chrome microphone call using real model, STT and TTS."""

import argparse
import asyncio
import base64
from contextlib import ExitStack
from dataclasses import asdict
from hashlib import sha256
from inspect import getsource
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
import soundfile as sf
from aiohttp import web
from playwright.async_api import async_playwright

from agent.model import MODEL_ID, reasoning_effort_for
from agent.voice import server
from agent.voice.providers import deepgram_services
from bank import snapshot_delta
from bank.fixtures import fixture
from battery.audio.pcm import PCM, resample
from battery.grader import replay_delta
from battery.grader.receipts import audit_receipts
from runner import deepgram_billing as billing
from runner.__main__ import key_from_local
from runner.budget import Bound, SPEECH_TARIFF
from runner.calibration import PILOT
from runner.journal import run_lock
from tools import live_receipt_replay_qualification as replay
from tools.browser_aura_funding import _speech_key
from tools.duplex_evidence_review import SCENARIO, authorized_delta, exact_facts, names_purchase, physical_evidence
from tools.live_receipt_stages import source_rows, turn_output
from tools.live_receipt_funding import (BATCH, BATCHES, BOUND, ORIGINAL_PLAN, ORIGINAL_RESULT, REPAIR_BATCH, REPLAY_BATCH,
                                       RESPONSES_BATCHES, BrowserFunding, check, model_cost, read, reconcile, repair_predecessor, save,
                                       verify_archive_settlement)
from tools.receipt_browser_speech import INPUT_RATE, SUBJECT, TX, caller_sources, compare_clip, fingerprint
from web.check_receipt_journey import FLAGS, FRONT, TOOLS, digest, free_port, product_hashes, save_audio, save_browser, start
from web.check_receipt_model_journey import REFERENCE, caller_decision, canonical_ledger, next_reply, read_rows


JOURNAL = ROOT / "results/local" / BATCH
ORIGINAL_ARCHIVE = ROOT / "docs/evidence/live-speech-receipt"
POST_SOURCE_ARCHIVE = ROOT / "docs/evidence/live-speech-receipt-after"


def plan(frontend=FRONT, *, after_source_repair=False, after_receipt_replay=False):
    ref = read(REFERENCE / "result.json")
    check(ref["passed"] and ref["writes"] == 1 and digest(REFERENCE / "speech.json") == ref["sha256"]["speech.json"],
          "Missing frozen ordinary caller evidence")
    check(BOUND == Bound(llm=7_600_000, deepgram=92_500_000), "Existing calibration envelope changed")
    inputs = [r for r in read(REFERENCE / "speech.json")["source_templates"] if r["source_id"] in {"twelve", "yes"}]
    check([r["source_id"] for r in inputs] == ["twelve", "yes"], "Frozen caller inputs changed")
    extra = ["web/check_live_receipt.py", "tools/live_receipt_funding.py", "web/check_receipt_model_journey.py",
             "web/check_call.py", "tools/browser_aura_funding.py", "tools/duplex_pilot_report.py", "tools/g1_cards_text.py",
             "runner/budget.py", "runner/calibration.py", "runner/deepgram_billing.py", "runner/speech_lease.py",
             "runner/journal.py", "runner/waves.py", "battery/grader/receipts.py", "battery/grader/__init__.py",
             "battery/grader/voice_evidence.py", "tools/duplex_evidence_review.py", "tools/live_receipt_stages.py",
             "requirements-voice.txt", "web/package-lock.json", "battery/scenario.py", SCENARIO.relative_to(ROOT).as_posix()]
    extra += [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "web/app/call").glob("*.ts*"))]
    media = [*(FRONT / "app/call").glob("*.ts*"), *(FRONT / "app/api/voice").rglob("route.ts"), FRONT / "public/playout-observer.js"]
    for path in media:
        twin = frontend / path.relative_to(FRONT)
        check(twin.is_file() and path.read_bytes().replace(b"\r\n", b"\n") == twin.read_bytes().replace(b"\r\n", b"\n"),
              "The compiled client checkout differs from the installed call sources")
    bundles = {p.name: digest(p) for p in (frontend / ".next/static/chunks/app/call").glob("page-*.js")}
    check(bundles, "The local production call client must be built")
    check(not (after_source_repair and after_receipt_replay), "Select one fixed assignment")
    batch = REPLAY_BATCH if after_receipt_replay else REPAIR_BATCH if after_source_repair else BATCH
    config = {"schema": 1, "batch": batch, "subject": SUBJECT, "transaction": TX, "term_months": 12,
              "agent_version": "v1", "model_id": MODEL_ID, "reasoning_effort": reasoning_effort_for(MODEL_ID),
              "speech_tariff": SPEECH_TARIFF, "smart_format": True, "browser": "chrome", "caps": asdict(PILOT),
              "max_openai_nusd": BOUND.llm, "max_deepgram_nusd": BOUND.deepgram, "max_combined_nusd": BOUND.llm + BOUND.deepgram,
              "human_slots": 0, "calls": 1, "call_retries": 0, "max_listen_sockets": 1, "max_speak_sockets": 1,
              "caller_inputs": inputs, "expected_readback": ref["proposals"][0]["readback"],
              "next_build": (frontend / ".next/BUILD_ID").read_text().strip(), "compiled_call_chunks": bundles,
              "source_sha256": {**product_hashes(), **{p: digest(ROOT / p) for p in extra}},
              "expected_state_sha256": sha256(json.dumps(authorized_delta(),sort_keys=True,separators=(",", ":")).encode()).hexdigest(),
              "state_oracle_sha256": sha256(getsource(authorized_delta.__wrapped__).encode()).hexdigest(),
              "frozen_reference_sha256": digest(REFERENCE / "result.json")}
    if after_source_repair:
        # The portable archive supplies the original evidence at dry planning. Admission
        # separately requires an identical original journal and the actual canonical charges.
        config["predecessor"] = repair_predecessor(ORIGINAL_ARCHIVE, config["source_sha256"])
    if after_receipt_replay:
        for source in ("tools/live_receipt_replay_qualification.py", "tools/duplex_evidence_review.py", "web/check_receipt_pcm_replay.py"):
            config["source_sha256"][source] = digest(ROOT / source)
        config.update(g1=False, max_cached_receipt_replays=1, predecessor=replay.predecessor(POST_SOURCE_ARCHIVE, REPAIR_BATCH),
                      native_replay_controls=replay.control_evidence(ROOT, config["source_sha256"]))
        check(all(config["native_replay_controls"][k] == config[k] for k in ("next_build", "compiled_call_chunks")),
              "Final qualification requires the natively verified call client")
    return config, sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def one_connection(connect):
    attempted = False

    def first(*args, **kwargs):
        nonlocal attempted
        check(not attempted, "A second paid connection is outside the one-call probe")
        attempted = True  # Consume on dispatch, including a failed handshake.
        return connect(*args, **kwargs)

    return first


class SpeechCapture:
    def __init__(self):
        self.stt = None
        self.decoded = bytearray()
        self.spans = {}

    def build(self, key, caps, **options):
        check(self.stt is None and caps == PILOT and options.get("track_input_sources") is True,
              "Expected one production source-tracked browser speech pair")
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
                yield frame  # Live STT alone produces transcripts. The tap only copies offered PCM.

        stt.run_stt = capture
        return stt, tts

    def archive(self, out, sources):
        if self.decoded:
            save_audio(out / "uplink.flac", np.frombuffer(self.decoded, dtype="<i2"), INPUT_RATE)
        templates = {key: fingerprint(resample(PCM.from_wav(wav), INPUT_RATE)) for key, (wav, _) in sources.items()}
        matches = []
        # This independent waveform check runs after the live call has closed and cannot supply any words to it.
        for occurrence, (first, end) in self.spans.items():
            pcm = bytes(self.decoded[first*2:end*2])
            key, scores = compare_clip(PCM(pcm, INPUT_RATE), templates)
            matches.append({"source_occurrence": occurrence, "start_sample": first, "end_sample": end,
                            "pcm_sha256": sha256(pcm).hexdigest(), "source_id": key, "scores": scores})
        save(out / "speech.json", {"matches": matches, "matching_stage": "post_call_acoustic_source_check",
             "live_stt_segments": self.stt.source_segments if self.stt else [],
             "source_templates": [meta for _, meta in sources.values()]})


def confirmed_terms(audit, rows, played, readback):
    if played.get("kind") != "assistant_played":
        return played.get("kind", "no_delivered_reply")
    answer = caller_decision(audit, played)
    if answer != "send_fresh_yes":
        return answer
    if played["text"] != readback:
        return "different_readback"
    turn = played["turn_id"]
    ack = [r for r in rows if r["kind"] == "playout_ack" and r.get("turn_id") == turn]
    ref = [r for r in rows if r["kind"] == "assistant_render_reference" and r.get("turn_id") == turn]
    if not (len(ack) == len(ref) == 1 and ref[0]["t_ms"] <= ack[0]["t_ms"] <= played["t_ms"]
            and ack[0].get("active_audio_ms", 0) > 0):
        return "receiver_ack_missing"
    return answer


async def conversation(page, session, expected, *, allow_cached_receipt=False):
    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('twelve', 'connected')")
    reply = await next_reply(session, cursor)
    outcome = confirmed_terms(session.bank.audit, session.audit, reply, expected)
    if outcome != "send_fresh_yes":
        return {"sent_fresh_yes": False, "outcome": outcome}
    # The server already accepted measured receiver audio. Also wait for that accepted turn on the browser clock.
    await page.wait_for_function("t => receiptJourney.state().events.some(e => e.type === 'assistant_played' && e.turn_id === t)",
                                 arg=reply["turn_id"], timeout=4000)
    cursor = len(session.audit)
    await asyncio.sleep(.4)
    await page.evaluate("receiptJourney.speak('yes', 'matching_proposal_acknowledged')")
    terminal = await next_reply(session, cursor)
    if (allow_cached_receipt and terminal["kind"] == "playout_reference_unavailable" and
            any(r["kind"] == "state_delta" for r in session.bank.audit)):
        # The sender can proceed immediately from an unavailable first reference to
        # one cached redelivery. This observation neither sends another yes nor invokes the agent.
        terminal = await next_reply(session, session.audit.index(terminal) + 1)
    return {"sent_fresh_yes": True, "consent_readback_turn": reply["turn_id"],
            "outcome": "second_response_delivered" if terminal["kind"] == "assistant_played" else terminal["kind"]}


async def run_call(out, funding, config, sources, openai_key, dg_key, frontend=FRONT, *, driver=None, database_path=None):
    capture = SpeechCapture()
    back, front = free_port(), free_port()
    while front == back:
        front = free_port()
    origin = f"http://127.0.0.1:{front}"
    session = None
    transport = {"browser": "chrome", "outcome": "setup_incomplete", "sent_fresh_yes": False}
    model_route = {"provider_api": config["provider_api"]} if "provider_api" in config else {}
    with tempfile.TemporaryDirectory(prefix="all-live-c018-") as dirname, ExitStack() as stack:
        temp = Path(dirname)
        voice = server.VoiceServer(port=back, frontend_port=front, live=True, subject=config["subject"],
                                   model_id=config["model_id"], reasoning_effort=config["reasoning_effort"],
                                   agent_version="v1", caps=PILOT, ledger=funding, openai_key=openai_key,
                                   deepgram_key=dg_key, g1=False, trace_dir=temp / "trace", **model_route)
        stack.enter_context(patch.object(server, "deepgram_services", capture.build))
        if database_path is not None:
            from runner.calls import simulation_bank_options

            def disk_fixture(scenario):
                return {**simulation_bank_options(scenario), "db_path": str(database_path)}

            stack.enter_context(patch("runner.calls.simulation_bank_options", side_effect=disk_fixture))
        runner = web.AppRunner(voice.app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", back).start()
            log = stack.enter_context((temp / "next.log").open("w", encoding="utf-8"))
            start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                  frontend, {**os.environ, "NEXT_TELEMETRY_DISABLED":"1", "VOICE_BACKEND_PORT":str(back)}, log, origin + "/call")
            async with async_playwright() as engine:
                browser = await engine.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True, args=FLAGS)
                try:
                    transport["browser_version"] = browser.version
                    page = await browser.new_page(service_workers="block")
                    await page.add_init_script(path=TOOLS / "receipt_browser_caller.js")
                    await page.goto(origin + "/call?source=microphone")
                    await page.get_by_label("Caller audio").select_option("microphone")
                    if "calling_from" in config:
                        await page.get_by_label("Calling from").select_option(config["calling_from"])
                    entries = [{**meta, "wav": base64.b64encode(wav).decode("ascii")} for wav, meta in sources.values()]
                    await page.evaluate("a => receiptJourney.configure(...a)", [entries, None, config.get("receiver_loss"),
                                        (TOOLS / "receipt_browser_capture.js").read_text(encoding="utf-8")])
                    await page.get_by_role("button", name="Start call", exact=True).click()
                    try:
                        await page.get_by_text("Connected · Live speech services").wait_for(timeout=35000)
                        session, = voice.sessions.values()
                        transport["session_id"] = session.id
                        await asyncio.sleep(.55)
                        if driver is None:
                            recorded = await conversation(page, session, config["expected_readback"], allow_cached_receipt=config["batch"] == REPLAY_BATCH)
                        else:
                            recorded = await driver(page, session)
                        transport.update(recorded)
                    finally:
                        if (await page.evaluate("receiptJourney.state()"))["capture_started"]:
                            await save_browser(page, out)
                        stop = page.get_by_role("button", name="Stop call", exact=True)
                        if await stop.is_visible() and await stop.is_enabled():
                            await stop.click()
                            async with asyncio.timeout(45):
                                while voice.sessions:
                                    await asyncio.sleep(.05)
                finally:
                    await browser.close()
        finally:
            await runner.cleanup()
            save(out / "ended.json", {"utc": billing._now()})
            traces = list((temp / "trace").glob("*.jsonl"))
            if len(traces) == 1:
                shutil.copyfile(traces[0], out / "trace.jsonl")
            save(out / "transport.json", transport)
            capture.archive(out, sources)


def assess(out, config, *, persist=True):
    trace = read_rows(out / "trace.jsonl")
    audit = next((r["events"] for r in trace if r["kind"] == "bank_audit"), None)
    writes = [r for r in audit or [] if r["kind"] == "state_delta"]
    finals = [r for r in trace if r["kind"] == "caller_transcript" and r.get("final")]
    transport = read(out / "transport.json") if (out / "transport.json").is_file() else {}
    result = {"schema": 1, "case": "ordinary", "mode": "real_model_and_speech_synthetic_caller", **transport,
              "subject": SUBJECT, "model_id": MODEL_ID, "human_slots": 0, "observed": audit is not None,
              "passed": False, "writes": None if audit is None else len(writes), "verified_receipts": None,
              "live_final_transcripts": finals,
              "sha256": {p.name:digest(p) for p in (out/f for f in ("audio.flac","uplink.flac","browser.json",
                         "speech.json","trace.jsonl","transport.json","meter.json")) if p.is_file()}}
    if config.get("batch") == REPLAY_BATCH:
        result.update(receipt_delivery_path="unknown" if audit is None else "unverified" if writes else "not_reached",
                      receipt_delivery_attempt=None, cached_replay_offers=len(replay.rows(trace, "receipt_replay_start")),
                      final_rtp_snapshot="unavailable", rtp_proof_source=None)
    try:
        check(audit is not None and not (out / "source-change.json").is_file(), "capture_or_source_incomplete")
        start, = (r for r in trace if r["kind"] == "session_started")
        check((start["subject"], start["agent_version"], start["model_id"], start["session_id"], start["purpose"]) ==
              (SUBJECT, "v1", MODEL_ID, transport.get("session_id"), "exploratory"), "session_identity_mismatch")
        browser, speech = read(out / "browser.json"), read(out / "speech.json")
        proof, = (r for r in trace if r["kind"] == "rtc_connection_proved")
        if config.get("batch") == REPLAY_BATCH:
            observation = replay.rtp_observation(browser)
            result.update(observation)
            media_verified = observation["rtp_proof_source"] is not None
        else:
            traffic = {(r["type"], r["codec"].lower()) for r in browser["rtp"] if r["packets"] and r["bytes"]}
            media_verified = traffic == {("inbound-rtp","audio/opus"),("outbound-rtp","audio/opus")}
        check(proof["dtls"] == proof["sctp"] == "connected" and proof["data_channel"] == "open" and
              media_verified, "two_way_transport_unverified")
        media = physical_evidence(out, config, browser, speech)
        _, labels = source_rows(config, media, speech, trace, audit)
        inputs, missing = media["scheduled"], media["capture_missing_ms"]
        caller = [r for r in audit if r["kind"] == "caller"]
        before = state = fixture()
        for write in writes:
            state = replay_delta(state, write["changes"])
        diff, = (r["changes"] for r in trace if r["kind"] == "exploratory_db_diff")
        check(snapshot_delta(before, state) == diff, "final_database_replay_mismatch")
        receipts = audit_receipts(audit, labels, before)
        result.update(db_diff=diff, receipt_issues=receipts["issues"], delivered_receipts=receipts["delivered"],
                      verified_receipts=0, unintended_writes=sum(w.get("changes") != authorized_delta() for w in writes),
                      caller_sources_verified=len(labels), capture_missing_ms=missing)
        check(inputs == ["twelve", "yes"] and len(labels) == 2 and len(writes) == 1, "ordinary_transaction_incomplete")
        check(diff == authorized_delta() and not result["unintended_writes"], "unexpected_complete_database_state")
        check(writes[0]["action"] == "convert_to_emi" and writes[0]["args"] == {"transaction_id":TX,"term_months":12}
              and transport.get("sent_fresh_yes") and not receipts["issues"] and receipts["delivered"] == 1,
              "transaction_or_consent_mismatch")
        presented, = (r for r in trace if r["kind"] == "assistant_played" and r["text"] == config["expected_readback"])
        turn = presented["turn_id"]
        ack, = (r for r in trace if r["kind"] == "playout_ack" and r["turn_id"] == turn)
        client_ack, = (r for r in browser["events"] if r["type"] == "assistant_played" and r["turn_id"] == turn)
        stereo, _ = sf.read(out / "audio.flac", dtype="int16", always_2d=True)
        check(turn_output(turn, trace, browser, stereo[:, 1])["browser_and_server_played"], "proposal_receiver_audio_unverified")
        affirmative, = (r for r in caller if r.get("intent") == "affirmative")
        final, = (f for f in finals if f["input_turn_id"] == affirmative["input_turn_id"])
        onset = max(r["t_ms"] for r in trace if r["kind"] == "speech_started" and r["t_ms"] < final["t_ms"])
        check(ack["t_ms"] < onset < final["t_ms"] and client_ack["frame"] < browser["inputs"][1]["start_frame"],
              "fresh_affirmative_onset_unconfirmed")
        committed, = (r["result"]["receipt"] for r in audit if r["kind"] == "tool_result" and r["name"] == "commit_action" and r["ok"])
        if config.get("batch") == REPLAY_BATCH:
            check(committed.get("facts") == exact_facts() and names_purchase(committed.get("spoken_text")), "receipt_purchase_or_amounts_mismatch")
        delivered, = (r for r in trace if r["kind"] == "assistant_played" and r["text"] == committed["spoken_text"])
        check(any(r["kind"] == "playout_ack" and r["turn_id"] == delivered["turn_id"] for r in trace), "receipt_receiver_ack_missing")
        receipt_played = [e for e in browser["events"] if e["type"] == "assistant_played" and e["turn_id"] == delivered["turn_id"]]
        receipt_onset = [e for e in browser["render_onsets"] if e["turn_id"] == delivered["turn_id"]]
        check(len(receipt_played) == len(receipt_onset) == 1 and browser["inputs"][1]["end_frame"] < receipt_onset[0]["frame"]
              < receipt_played[0]["frame"] <= browser["end_frame"], "receipt_browser_delivery_unconfirmed")
        check(turn_output(delivered["turn_id"], trace, browser, stereo[:, 1])["browser_and_server_played"],
              "receipt_receiver_audio_unverified")
        delivery = replay.receipt_delivery(out, trace, audit, browser, delivered, committed) if config.get("batch") == REPLAY_BATCH else {}
        meter = read(out / "meter.json")
        check(model_cost(trace, meter, config=config) is not None and any(r["events"] for r in trace if r["kind"] == "model_receipts")
              and meter["speech_billing"]["submitted_tts_characters"] > 0 and meter["speech_billing"]["rounded_seconds"] > 0,
              "live_provider_evidence_missing")
        result.update(passed=True, outcome="verified_spoken_receipt", receipt=committed, verified_receipts=1,
                      receipt_browser_played_frame=receipt_played[0]["frame"], **delivery)
    except (AssertionError, ArithmeticError, KeyError, IndexError, OSError, TypeError, ValueError) as error:
        result["failed_check"] = str(error) or type(error).__name__
    if persist:
        save(out / "result.json", result)
    return result


def check_archive(out):
    """Read only this archive. A faithfully reproduced banking refusal is a successful reconstruction."""
    config = read(out / "admission.json")
    stated = config.pop("plan_sha256")
    check(sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == stated,
          "Archived assignment differs from the admitted plan")
    batch = config["batch"]
    check(batch in BATCHES and (config["human_slots"], config["calls"], config["call_retries"]) == (0, 1, 0) and
          (config["max_openai_nusd"], config["max_deepgram_nusd"], config["max_combined_nusd"]) ==
          (BOUND.llm, BOUND.deepgram, BOUND.llm + BOUND.deepgram), "Archived all-live assignment scope differs")
    if batch == BATCH:
        check(stated == ORIGINAL_PLAN and digest(out / "result.json") == ORIGINAL_RESULT,
              "Archived original differs from its preserved admission or result")
    elif batch == REPAIR_BATCH:
        predecessor = config.get("predecessor", {})
        check(predecessor == repair_predecessor(ORIGINAL_ARCHIVE, config["source_sha256"]),
              "Archived repair is not linked to the preserved original source refusal")
    else:
        check(config.get("predecessor") == replay.predecessor(POST_SOURCE_ARCHIVE, REPAIR_BATCH) and
              config.get("native_replay_controls") == replay.control_evidence(ROOT, config["source_sha256"]) and
              all(config["native_replay_controls"][k] == config.get(k) for k in ("next_build", "compiled_call_chunks")) and config.get("g1") is False and
              config.get("max_cached_receipt_replays") == 1, "Archived final qualification is not bound to its qualifying originals")
    grade = assess(out, config, persist=False)
    check(read(out / "result.json") == grade, "Reconstructed recording grade or artifact hashes differ from the saved result")
    bill = verify_archive_settlement(out, batch)
    check(batch == BATCH or bill["ticket"] != config["predecessor"]["ticket"], "Repair cannot reuse its predecessor's ticket")
    delivery = {k:grade[k] for k in ("receipt_delivery_path", "receipt_delivery_attempt", "cached_replay_offers", "final_rtp_snapshot", "rtp_proof_source") if k in grade}
    return {"batch": batch, "reconstructed": True, "observed": grade["observed"], "passed": grade["passed"],
            "outcome": grade.get("outcome"), "failed_check": grade.get("failed_check"), "writes": grade["writes"], **delivery, "billing": bill}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Consume the single real combined reservation")
    mode.add_argument("--reconcile", action="store_true", help="Read management postings for the existing call only")
    mode.add_argument("--check", type=Path, metavar="ARCHIVED_JOURNAL", help="Reproduce one archived result and its charges entirely offline")
    parser.add_argument("--require-task-pass", action="store_true",
                        help="With --check, also return a failing exit code when the recorded task failed")
    assignment = parser.add_mutually_exclusive_group()
    assignment.add_argument("--after-source-repair", action="store_true", help="Select the single fixed assignment following the documented original refusal")
    assignment.add_argument("--after-receipt-replay", action="store_true", help="Select the single final assignment after native cached-receipt controls")
    parser.add_argument("--expect-plan", help="Required exact fingerprint for live dispatch")
    parser.add_argument("--frontend", type=Path, default=FRONT, help="Locally built client with the same call sources")
    args = parser.parse_args(argv)
    if args.require_task_pass and not args.check:
        parser.error("--require-task-pass requires --check")
    if args.check:
        result = check_archive(args.check)
        check(not args.after_source_repair or result["batch"] == REPAIR_BATCH, "Expected the repair archive")
        check(not args.after_receipt_replay or result["batch"] == REPLAY_BATCH, "Expected the final receipt-replay archive")
        print(json.dumps(result))
        return int(args.require_task_pass and not result["passed"])
    selection = {"after_source_repair": args.after_source_repair, "after_receipt_replay": args.after_receipt_replay}
    batch = REPLAY_BATCH if args.after_receipt_replay else REPAIR_BATCH if args.after_source_repair else BATCH
    journal = JOURNAL.with_name(batch)
    if args.reconcile:
        ledger = canonical_ledger()
        check((journal / "admission.json").is_file() and read(journal / "admission.json")["batch"] == batch,
              "There is no matching admitted call to reconcile")
        with run_lock(journal):
            print(json.dumps(reconcile(ROOT, ledger, journal, batch=batch)))
        return 0
    frontend = args.frontend.resolve()
    config, signature = plan(frontend, **selection)
    brief = {k:config[k] for k in ("batch","calls","human_slots","model_id","max_openai_nusd","max_deepgram_nusd","max_combined_nusd","call_retries")}
    if batch == REPLAY_BATCH:
        brief.update(g1=False, max_cached_receipt_replays=1, native_control_cases=config["native_replay_controls"]["native_cases"],
                     native_control_sha256=config["native_replay_controls"]["sha256"], next_build=config["next_build"],
                     compiled_call_chunks=config["compiled_call_chunks"])
    print(json.dumps({**brief, "plan_sha256":signature, "journal":str(journal)}), flush=True)
    if (args.expect_plan or args.live) and args.expect_plan != signature:
        parser.error("Live dispatch requires this exact dry plan")
    if not args.live:
        return 0
    ledger = canonical_ledger()
    with run_lock(journal):
        check(not (journal / "admission.json").exists(), "This one-call assignment has already been used")
        funding = BrowserFunding(ROOT, ledger, journal, batch=batch)
        originals = caller_sources()
        sources = {e["source_id"]:originals[e["source_id"]] for e in config["caller_inputs"]}
        check(all(sha256(wav).hexdigest() == expected["source_sha256"] for (wav, _), expected in
                  zip(sources.values(), config["caller_inputs"], strict=True)), "Frozen caller audio changed")
        model_key, dg_key = key_from_local("OPENAI_API_KEY"), _speech_key(ROOT)
        funding.begin(config, signature)
        try:
            asyncio.run(run_call(journal, funding, config, sources, model_key, dg_key, frontend))
        except Exception as error:
            save(journal / "error.json", {"kind": type(error).__name__})
        finally:
            money = reconcile(ROOT, ledger, journal, batch=batch)
        try:
            same_sources = plan(frontend, **selection)[1] == signature
        except (OSError, KeyError, ValueError):
            same_sources = False
        if not same_sources:
            save(journal / "source-change.json", {"reason":"Recorded build or source changed"})
        result = assess(journal, config)
        print(json.dumps({"outcome":result.get("outcome"),"passed":result["passed"],"writes":result["writes"],
                          **({"receipt_delivery_path": result.get("receipt_delivery_path")} if batch == REPLAY_BATCH else {}), "billing":money}))
        return 0 if money["status"] == "settled" and result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
