"""Reproduce the C001 confirmation turn over loopback using file-backed native microphone capture."""
import argparse
import asyncio
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch

from aiohttp import web
from pipecat.transports.smallwebrtc.transport import RawAudioTrack
from playwright.async_api import async_playwright

from check_g1_connection import (ROOT, READBACK, YES, Ledger, PCM, checked_wavs, fixture_decision,
                                 fixture_providers, free_port, resample, server, start,
                                 tickets, trace_rows, wait_for)
from runner.calibration import active_agent_code_sha256


TERMINAL_MESSAGE = ("The call ended because we could not verify that the full confirmation played. "
                    "The change you were asked to confirm was not made.")
OWNER_REV = "940611454d6afa9ec2a6359ce18d4239480e87e5"


def make_capture(assets, path, case, retry_timing):
    rate = 48000
    dob, yes = [resample(PCM.from_wav(assets[name]), rate).data for name in
                ("caller-registered-dob-clean.wav", "affirmative-14-clean.wav")]
    silence = lambda seconds: bytes(2 * round(rate * seconds))
    # Approximate the two owner speech onsets relative to the assistant. The trace
    # records actual Silero onset, avoiding an assertion based on wall scheduling.
    wait = 1.7 if case == "early" else 6.6 if retry_timing else 8.25
    extra = silence(1.5) + yes if case == "terminal" else b""
    path.write_bytes(PCM(silence(4) + dob + silence(wait) + yes + extra + silence(18), rate).wav())


def grade(rows, case, expected, observation):
    one = lambda kind: next(r for r in rows if r["kind"] == kind)
    audit = one("bank_audit")["events"]
    proposal, = [r for r in audit if r["kind"] == "proposal"]
    assert proposal["readback"] == READBACK
    affirmative, = [r for r in audit if r["kind"] == "caller" and r["text"] == YES and r["spoken"]]
    attempt, = [r for r in audit if r["kind"] == "tool_result" and r["name"] == "commit_action"]
    deltas = [r for r in audit if r["kind"] == "state_delta"]
    completed = [r for r in audit if r["kind"] == "played" and r["completed"] and r["text"] == READBACK]
    acks = [r for r in rows if r["kind"] == "playout_ack" and r["turn_id"] == 1]
    readback = one("assistant_start")["t_ms"]
    speech, = [r for r in rows if r["kind"] == "speech_started" and r["t_ms"] > readback]
    endpoint = one("assistant_end") if case != "early" else None
    positive = expected == "commit"
    assert len(deltas) == len(completed) == len(acks) == int(positive)
    changes = one("exploratory_db_diff")["changes"]
    assert bool(changes) == positive and attempt["ok"] == positive
    if positive:
        change, = changes["cards"].values()
        assert change["before"]["status"] == "active" and change["after"]["status"] == "blocked"
        assert changes == deltas[0]["changes"] and set(changes) == {"cards"}
        assert completed[0]["seq"] == deltas[0]["readback_seq"] < affirmative["seq"] == deltas[0]["affirmative_seq"]
        assert acks[0]["t_ms"] < speech["t_ms"]
    else:
        assert attempt["result"]["code"] == "proposal_invalidated"
        assert any(r["kind"] == "interrupted" and r["turn_id"] == 1 for r in rows)
    rendered, decoded = observation["rendered"], observation["decoded"]
    assert rendered["activeMs"] > 0
    if case == "early":
        assert 0 < speech["t_ms"] - readback < 3000
        assert rendered["lastMs"] - rendered["firstMs"] < 3000
    if case in ("partial", "tail"):
        assert observation["cutAtMs"] is not None
        assert decoded["lastMs"] - rendered["lastMs"] > 250
        assert decoded["activeMs"] - rendered["activeMs"] > 140
        assert any(r["kind"] == "assistant_render_reference" for r in rows)
        if case == "tail":
            assert rendered["activeMs"] > .75 * decoded["activeMs"]
    elif case == "full" and not positive:
        assert any(r["kind"] == "playout_reference_unavailable" and
                   r["reason"] == "incomplete_waveform_coverage" for r in rows)
        assert abs(decoded["activeMs"] - rendered["activeMs"]) <= 20
    assert one("session_started")["purpose"] != "g1" and one("stopped")["reason"] == "caller_hangup"
    return {"case": case, "writes": len(deltas), "accepted_ack": len(acks), "commit_result": attempt["result"]["code"],
            "speech_onset_after_readback_start_ms": round(speech["t_ms"] - readback),
            "tts_delivery_ms": round(endpoint["t_ms"] - readback) if endpoint else None,
            "reference_generated": any(r["kind"] == "assistant_render_reference" for r in rows),
            "sender_idle_ms": next((r.get("sender_idle_ms") for r in rows if r["kind"] == "assistant_render_reference"), None),
            "played_seq": completed[0]["seq"] if completed else None, "affirmative_seq": affirmative["seq"],
            "bank_write_seq": deltas[0]["seq"] if deltas else None, "browser_audio": observation}


def source_coverage(raw, pcm):
    # Independent two-piece comparison on the actual track bytes. This fixture
    # has a single scheduled underrun at sample 19,200. Neither the sender's
    # matcher nor an ACK contributes to this diagnostic.
    split = 38400
    first = raw.find(pcm.data[:split])
    if first < 0:
        return {"covered": False}
    before_gap = first + split
    after_gap = raw.find(pcm.data[split:], before_gap)
    if after_gap < 0 or any(raw[before_gap:after_gap]):
        return {"covered": False}
    return {"covered": True, "matched_source_samples": len(pcm.data) // 2,
            "inserted_zero_samples": (after_gap - before_gap) // 2}


def runtime_for_replay(stack, historical):
    modules = {}
    digests = {}
    for name in ("webrtc_media", "server"):
        filename = f"agent/voice/{name}.py"
        if historical:
            ref = f"{OWNER_REV}:{filename}"
            source = subprocess.check_output(["git", "show", ref], cwd=ROOT)
            # Use an isolated server namespace. Both transport + failure policy come
            # from the owner revision; unrelated installed support code is shared.
            module = ModuleType("agent.voice.owner_" + name)
            module.__package__ = "agent.voice"
            module.__file__ = str(ROOT / filename)
            stack.enter_context(patch.dict(sys.modules, {module.__name__: module}))
            exec(compile(source, ref, "exec"), module.__dict__)
            modules[name] = module
        else:
            source = (ROOT / filename).read_bytes()
        digests[name] = sha256(source).hexdigest()
    if historical:
        modules["server"].OutboundOpus = modules["webrtc_media"].OutboundOpus
        modules["server"].RenderReference = modules["webrtc_media"].RenderReference
    return modules.get("server", server), digests


def grade_terminal(rows, observed):
    one = lambda kind: next(r for r in rows if r["kind"] == kind)
    audit = one("bank_audit")["events"]
    assert one("stopped")["reason"] == "playout_verification_failed"
    assert one("playout_reference_unavailable")["reason"] == "incomplete_waveform_coverage"
    assert one("exploratory_db_diff")["changes"] == {}
    assert not any(r["kind"] in ("playout_ack", "assistant_played") for r in rows)
    assert not any(r["kind"] == "state_delta" or r.get("name") == "commit_action" for r in audit)
    proposals = [r for r in audit if r["kind"] == "proposal"]
    closed = [r for r in audit if r["kind"] == "proposal_closed"]
    assert len(closed) == len(proposals) == 1 and closed[0]["status"] == "invalidated"
    assert [r["kind"] for r in rows].count("caller_transcript") == 1
    assert [r["kind"] for r in rows].count("agent_text") == 1
    assert observed["terminalUi"] == TERMINAL_MESSAGE and observed["microphoneAtClose"] == "ended"
    assert observed["decoded"]["activeMs"] > 0
    return {"case": "terminal", "writes": 0, "accepted_ack": 0, "scheduled_affirmatives": 2,
            "affirmatives_delivered_to_model": 0, "terminal_reason": one("stopped")["reason"]}


async def run(args):
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    assets = checked_wavs(args.assets)
    ledger = Ledger(out / "isolated-fixture-ledger")
    opened = []
    back, front = free_port(), free_port()
    origin = f"http://127.0.0.1:{front}"
    with ExitStack() as stack:
        runtime, digests = runtime_for_replay(stack, args.owner_sender)
        decision = {} if args.owner_sender else fixture_decision()
        config = runtime.VoiceServer(port=back, frontend_port=front, live=True, subject="C001", g1=False,
                                     ledger=ledger, trace_dir=out / "traces", readback_decision=decision)
        runner = web.AppRunner(config.app(), access_log=None)
        await runner.setup()
        raw = bytearray()
        recv = RawAudioTrack.recv
        missing_frame = PCM.from_wav(assets["agent-card.wav"]).data[48000:48480]
        removed = False

        async def capture_track(track):
            nonlocal removed
            frame = await recv(track)
            data = frame.to_ndarray().astype("<i2", copy=False).tobytes()
            if args.case == "terminal" and not removed and data == missing_frame:
                data = bytes(len(data))
                frame.planes[0].update(data)
                removed = True
            raw.extend(data)
            return frame

        stack.enter_context(patch.object(RawAudioTrack, "recv", capture_track))
        try:
            await web.TCPSite(runner, "127.0.0.1", back).start()
            stack.enter_context(fixture_providers(assets, opened, delivery_ms=1580, runtime=runtime,
                                                  require_code_spoken=decision.get("code_spoken", False)))
            log = stack.enter_context((out / "next.log").open("w", encoding="utf8"))
            start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                  ROOT / "web", {**os.environ, "VOICE_BACKEND_PORT": str(back), "NEXT_TELEMETRY_DISABLED": "1"},
                  log, origin + "/call")
            with tempfile.TemporaryDirectory(prefix="confirmation-replay-") as tmp:
                mic = Path(tmp) / "capture.wav"
                make_capture(assets, mic, args.case, args.retry_timing)
                flags = ["--use-fake-device-for-media-stream", f"--use-file-for-fake-audio-capture={mic}",
                         "--disable-background-networking", "--disable-component-update", "--disable-sync",
                         "--disable-gpu", "--mute-audio", "--no-proxy-server",
                         "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"]
                async with async_playwright() as engine:
                    browser = await engine.chromium.launch_persistent_context(Path(tmp) / "profile",
                        channel=args.browser, headless=True, chromium_sandbox=True, service_workers="block", args=flags)
                    try:
                        await browser.grant_permissions(["microphone"], origin=origin)
                        page = browser.pages[0]
                        cdp = await browser.new_cdp_session(page)
                        version = (await cdp.send("Browser.getVersion"))["product"]
                        await cdp.detach()
                        await page.add_init_script(path=str(ROOT / "web/observe-confirmation.js"))
                        await page.goto(origin + "/call?source=microphone")
                        await page.get_by_label("Caller audio").select_option("microphone")
                        await page.evaluate("n => { window.confirmationCutMs = n; }",
                                            {"partial": 750, "tail": 4470}.get(args.case))
                        await page.get_by_role("button", name="Start call", exact=True).click()
                        await page.get_by_text("Connected · Live speech services").wait_for(timeout=25000)
                        session, = config.sessions.values()
                        if args.case == "terminal":
                            alert = page.get_by_role("alert").filter(has_text=TERMINAL_MESSAGE)
                            await alert.wait_for(timeout=30000)
                            observed = await page.evaluate("window.replayObservation")
                            observed["terminalUi"] = await alert.inner_text()
                            observed["microphoneAtClose"] = await page.evaluate("window.replayMicState()")
                            # Keep the page open through both subsequent fake-device voice slots.
                            await asyncio.sleep(5)
                        else:
                            await wait_for(lambda: any(r["kind"] == "agent_text" and r["turn_id"] == 2
                                                       for r in session.audit), 30)
                            observed = await page.evaluate("window.replayObservation")
                            await page.get_by_role("button", name="Stop call", exact=True).click()
                        await wait_for(lambda: not config.sessions, 12)
                    finally:
                        await browser.close()
        finally:
            await runner.cleanup()
    rows, = trace_rows(out / "traces")
    trace, = (out / "traces").glob("*.jsonl")
    started = rows[0]
    assert started["purpose"] == "exploratory" and started["subject"] == "C001"
    assert started["code_spoken_readback"] == decision.get("code_spoken", False)
    assert started["readback_decision_sha256"] == decision.get("source_sha256")
    proposal, = [event for row in rows if row["kind"] == "bank_audit" for event in row["events"]
                 if event["kind"] == "proposal"]
    assert next(row["text"] for row in rows if row["kind"] == "agent_text") == proposal["readback"] == READBACK
    assert opened == ["model_fixture", "speech_fixtures"] and tickets(ledger) == 1
    expected = args.expect or ("commit" if args.case == "full" else "reject")
    result = {"browser": version, "sender_sha256": digests["webrtc_media"], "server_sha256": digests["server"],
              "core_sha256": sha256((ROOT/"agent/voice/core.py").read_bytes()).hexdigest(),
              "receiver_sha256": sha256((ROOT/"web/app/call/playout.ts").read_bytes()).hexdigest(),
              "worklet_sha256": sha256((ROOT/"web/public/playout-observer.js").read_bytes()).hexdigest(),
              "owner_sender": args.owner_sender,
              "subject": started["subject"], "readback": READBACK, "code_spoken": started["code_spoken_readback"],
              "readback_decision_sha256": started["readback_decision_sha256"],
              "agent_code_sha256": active_agent_code_sha256(),
              "next_build": (ROOT/"web/.next/BUILD_ID").read_text().strip(), "provider_dispatches": 0,
              "audio_sha256": sha256(assets["agent-card.wav"]).hexdigest(), "trace_sha256": sha256(trace.read_bytes()).hexdigest(),
              "trace": str(trace.relative_to(out)), "isolated_reservations": 1, "project_reservations": 0,
              "expected": expected, "browser_audio": observed, "passed": False,
              "raw_sender": source_coverage(raw, PCM.from_wav(assets["agent-card.wav"]))}
    try:
        if not args.owner_sender:
            wire = [r for r in observed["playoutMessages"] if r["turn_id"] == 1]
            refs = [r for r in rows if r["kind"] == "assistant_render_reference" and r["turn_id"] == 1]
            challenges = [r for r in wire if r["type"] == "playout_challenge"]
            assert len(challenges) == len(refs)
            assert all(r["fields"] == ["proof_id", "turn_id", "type"] for r in challenges)
            assert all(r["fields"] == ["turn_id", "type"] for r in wire if r["type"] == "assistant_end")
            assert not any(r["type"] == "assistant_render_reference" for r in wire)
            result["playout_trace"] = [r for r in rows if r.get("turn_id") == 1 and r["kind"] in
                                       ("assistant_render_reference", "playout_ack", "playout_ack_rejected", "playout_check")]
        if args.case == "terminal":
            assert removed and not result["raw_sender"]["covered"]
            result.update(grade_terminal(rows, observed))
        else:
            result.update(grade(rows, args.case, expected, observed))
        if args.case not in ("early", "terminal"):
            assert result["raw_sender"]["covered"], "Missing archived PCM on the sender track"
            assert result["raw_sender"]["inserted_zero_samples"] > 0
        result["passed"] = True
    finally:
        (out/"result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
    print(json.dumps(result))


async def matrix(options):
    browsers = ["chrome", "msedge"] if options.browser == "both" else [options.browser]
    cases = ["full", "partial", "tail", "early"] if options.case == "all" else [options.case]
    failures = []
    for browser in browsers:
        for case in cases:
            out = options.out / (browser + "-" + case) if len(browsers) * len(cases) > 1 else options.out
            try:
                await run(argparse.Namespace(**{**vars(options), "browser": browser, "case": case, "out": out}))
            except Exception as error:
                error.add_note(f"Output directory: {out}")
                failures.append(error)
    if failures:
        raise ExceptionGroup("Offline replay failures", failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["chrome", "msedge", "both"], required=True)
    parser.add_argument("--case", choices=["full", "partial", "tail", "early", "terminal", "all"], required=True)
    parser.add_argument("--retry-timing", action="store_true", help="Use the later owner proposal's shorter pause")
    parser.add_argument("--expect", choices=["commit", "reject"], help="Use reject for the historical sender")
    parser.add_argument("--owner-sender", action="store_true", help="Use the server and sender observer from the owner trace revision")
    parser.add_argument("--assets", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    asyncio.run(matrix(parser.parse_args()))
