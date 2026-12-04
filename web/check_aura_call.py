"""Run one diagnostic call on the ordinary /call microphone path with synthetic speech."""
import argparse
import asyncio
import base64
from contextlib import ExitStack
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from check_call import free_port, start

HERE = Path(__file__).resolve().parent
READBACK = "Please confirm that you want me to block the debit card ending in two zero zero one. Do you confirm?"
CARD = "My card ends in two zero zero one."
INTRO = "For verification, what is your date of birth?"
DOB = "I was born on April seventeenth, nineteen ninety-three."
YES = "Yes, I confirm."
ASSETS = {
    "caller-card-clean.wav": "a4f9adb73b6e5b059cbd7ebfa227af31d7d16c9d74c6a41a6d2d8ac4f08ae2de",
    "agent-card.wav": "de631e9bd3ed371a7b70b08dffcf7650b7f1abb643fc3e016fe233f3e0ee22b7",
    "caller-registered-dob-clean.wav": "c749eb8045548ecbc03e563110b96f0f307854fd50c7e0d4c7b083b839edd28d",
    "affirmative-14-clean.wav": "554a4b7409bb3105876f78b6263e65ccc35e209c8f24269eaf8da48a81f0f8d5",
}


def checked_wavs(directory):
    result = {}
    for name, digest in ASSETS.items():
        value = (directory / name).read_bytes()
        if sha256(value).hexdigest() != digest:
            raise ValueError(f"Unexpected diagnostic asset {name}")
        result[name] = value
    return result


def adapters(server, mode, wav, funding, *, delivery_ms=0):
    from agent import ModelReply
    from battery.audio.pcm import PCM
    from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame, TTSStartedFrame, TTSStoppedFrame
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
    from agent.voice.core import TTSStreamClosedFrame

    class KnownSTT(server.FakeSTT):
        # Production Silero onset/endpoint. Fixture transcriptions are released only after a real endpoint.
        fake = False

        def __init__(self):
            super().__init__()
            if funding:
                self.expect(CARD)
            self.expect(DOB)
            self.expect(YES)

    class Model(server.FixtureModel):
        def complete(self, messages, tools, *, on_token=None):
            if messages[-1]["role"] == "user":
                if messages[-1]["content"] == CARD:
                    if on_token:
                        on_token(INTRO)
                    return ModelReply(text=INTRO, model_id=self.model_id)
                controls = [
                    {"name": "verify_identity", "args": {"full_name": "", "mobile_last4": "",
                                                          "date_of_birth": "1993-04-17"}},
                    {"name": "list_cards", "args": {}},
                    {"name": "block_card", "args": {"card_id": "2001"}},
                ] if messages[-1]["content"] == DOB else [
                    {"name": "commit_action", "args": {"proposal_id": "$pending"}},
                ]
                self.begin({"control": controls})
            elif messages[-1]["role"] == "tool":
                result = json.loads(messages[-1]["content"])
                if result.get("code") in {"committed", "confirmation_missing", "proposal_invalidated"}:
                    self.default = "The card is blocked." if result["ok"] else "The card is unchanged."
            return super().complete(messages, tools, on_token=on_token)

    class RecordedAura(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if direction != FrameDirection.DOWNSTREAM or not isinstance(frame, TTSSpeakFrame):
                await self.push_frame(frame, direction)
                return
            # The archived waveform has an exact transcript only for the read-back.
            # Stop sound generation after the second turn's bank outcome.
            if frame.text in ("The card is blocked.", "The card is unchanged."):
                return
            if frame.text != READBACK:
                raise ValueError("Generated text differs from the saved Aura read-back")
            pcm = PCM.from_wav(wav)
            data = pcm.data if mode != "truncated" else pcm.data[:2 * pcm.rate // 2]
            context = frame.reply_context_id
            await self.push_frame(TTSStartedFrame(context_id=context), direction)
            started = asyncio.get_running_loop().time()
            for pos in range(0, len(data), 9600):
                if delivery_ms and pos >= 38400:
                    # The WAV has 330 ms of leading quiet. Place the controlled
                    # sender underrun inside speech, after its first 800 ms.
                    fraction = (pos - 38400) / max(9600, len(data) - 48000)
                    deadline = started + 1.12 + (delivery_ms / 1000 - 1.12) * min(1, fraction)
                    await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
                await self.push_frame(TTSAudioRawFrame(data[pos:pos+9600], pcm.rate, 1, context_id=context), direction)
                await asyncio.sleep(0)
            await self.push_frame(TTSStoppedFrame(context_id=context), direction)
            await self.push_frame(TTSStreamClosedFrame(context), direction)

    class Session(server.BrowserSession):
        # Fake provider factory ordinarily selects a tone-driven scenario. Run the exploratory
        # production session without a scenario; only the speech/model adapters change.
        def __init__(self, *, fixture, **kwargs):
            super().__init__(fixture=None, **kwargs)

    return {"BrowserSession": Session, "FixtureModel": Model, "FakeSTT": KnownSTT,
            "FakeTTS": funding.tts_factory if funding else RecordedAura}


def grade(rows, mode, events, live):
    audit = next(r["events"] for r in rows if r["kind"] == "bank_audit")
    changes = next(r["changes"] for r in rows if r["kind"] == "exploratory_db_diff")
    proposal, = [r for r in audit if r["kind"] == "proposal"]
    readback, = [r for r in rows if r["kind"] == "agent_text" and r["text"] == READBACK]
    turn = readback["turn_id"]
    if live:
        assert any(r["kind"] == "assistant_played" and r["text"] == INTRO for r in rows)
    assert proposal["readback"] == READBACK
    ack = [r for r in rows if r["kind"] == "playout_ack" and r["turn_id"] == turn]
    written = [r for r in audit if r["kind"] == "state_delta"]
    confirmations = [r for r in audit if r["kind"] == "caller" and r["text"] == YES]
    attempts = [r for r in audit if r["kind"] == "tool_result" and r["name"] == "commit_action"]
    assert len(confirmations) == len(attempts) == 1, "Fresh spoken confirmation and attempted commit required"
    assert events["inputs"] == (["card", "dob", "yes"] if live else ["dob", "yes"])
    positive = mode == "complete"
    outbound = [r for r in events["outboundAcks"] if r["turn_id"] == turn]
    if positive:
        assert len(ack) == len(written) == 1 and attempts[0]["ok"], "Missing accepted ACK/one commit"
        assert outbound
        refs = [r for r in rows if r["kind"] == "assistant_render_reference" and r["turn_id"] == turn]
        if refs:
            assert len(refs) == 1 and all(row["matchingProof"] for row in outbound)
        if "observed_activity_regions_ms" in ack[0]:
            messages = [r for r in events["events"] if r.get("turn_id") == turn]
            challenge, = [r for r in messages if r["type"] == "playout_challenge"]
            end, = [r for r in messages if r["type"] == "assistant_end"]
            assert challenge["fields"] == ["proof_id", "turn_id", "type"]
            assert end["fields"] == ["turn_id", "type"]
            assert not any(r["type"] == "assistant_render_reference" for r in messages)
            assert any(r["observed_activity_regions_ms"] == ack[0]["observed_activity_regions_ms"] for r in outbound)
        completed, = [r for r in audit if r["kind"] == "played" and r["completed"] and r["text"] == READBACK]
        assert completed["seq"] == written[0]["readback_seq"] < confirmations[0]["seq"] == written[0]["affirmative_seq"]
        assert changes == written[0]["changes"]
        card, = changes["cards"].values()
        assert card["before"]["status"] == "active" and card["after"]["status"] == "blocked"
    else:
        assert not ack and not changes and not written and not attempts[0]["ok"]
        assert not any(r["kind"] == "played" and r["completed"] and r["proposal_id"] for r in audit)
        if mode == "no-render":
            assert events["remoteWindows"] > 0 and events["activeRemoteWindows"] == 0
        if mode == "cut":
            assert events["activeRemoteWindows"] > 0
        if mode == "truncated":
            assert any(r["kind"] == "assistant_incomplete" and r["turn_id"] == turn for r in rows)
        if mode == "interrupted":
            assert any(r["kind"] == "interrupted" and r["turn_id"] == turn for r in rows)
        if mode in ("cut", "no-render"):
            assert events["renderFaultApplied"]
            assert any(r["kind"] == "assistant_end" and r["turn_id"] == turn for r in rows)
    return {"turn": turn, "accepted_ack": ack, "db_diff": changes, "commit_result": attempts[0]["result"]["code"]}


async def wait_for(predicate, seconds):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(.05)


async def run(args, assets):
    from aiohttp import web
    from playwright.async_api import async_playwright
    from agent.voice import server
    from agent.voice.serial import CHROMIUM_ARGS

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    funding = None
    if args.live:
        if args.mode != "complete":
            raise ValueError("Live diagnostic is limited to a complete read-back")
        from tools.browser_aura_funding import open_session
        funding = open_session(out)
    try:
        back, front = free_port(), free_port()
        origin = f"http://127.0.0.1:{front}"
        env = {**os.environ, "NEXT_TELEMETRY_DISABLED": "1", "VOICE_BACKEND_PORT": str(back)}
        source = args.product_root.resolve()
        product_files = ["agent/voice/server.py", "agent/voice/core.py", "web/app/call/session.ts",
                         "web/app/call/playout.ts", "web/public/playout-observer.js"]
        if (source / "agent/voice/webrtc_media.py").is_file():
            product_files.append("agent/voice/webrtc_media.py")
        hashes = {name: sha256((source / name).read_bytes()).hexdigest() for name in product_files}
        build_id = (args.web_root / ".next/BUILD_ID").read_text().strip()
        browser_args = [arg for arg in CHROMIUM_ARGS if not arg.startswith(("--allow-loopback-in-peer-connection", "--disable-features=WebRtcHideLocalIpsWithMdns"))]
        report = {"ice": "default", "product_files_sha256": hashes, "next_build_id": build_id, "browser": args.browser, "mode": args.mode, "live_aura": args.live,
                  "stt": "scripted transcript after Silero endpoint", "model": "scripted model through v0",
                  "caller": "recorded synthetic speech", "assets": ASSETS, "passed": False}
        with ExitStack() as stack:
            log = stack.enter_context((out / "next.log").open("w", encoding="utf8"))
            start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                  args.web_root, env, log, origin + "/call")
            stack.enter_context(patch.multiple(server, **adapters(server, args.mode, assets["agent-card.wav"], funding)))
            voice = server.VoiceServer(port=back, frontend_port=front, trace_dir=out / "traces")
            runner = web.AppRunner(voice.app(), access_log=None)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", back).start()
            events = {}
            try:
                async with async_playwright() as engine:
                    with tempfile.TemporaryDirectory(prefix="aura-browser-") as profile:
                        browser = await engine.chromium.launch_persistent_context(profile, channel=args.browser,
                            headless=True, chromium_sandbox=True, service_workers="block", args=browser_args)
                        try:
                            # Default ICE privacy settings; synthetic Web Audio needs no permissions.
                            page = browser.pages[0]
                            report["browser_user_agent"] = await page.evaluate("navigator.userAgent")
                            cdp = await browser.new_cdp_session(page)
                            report["browser_version"] = (await cdp.send("Browser.getVersion"))["product"]
                            await cdp.detach()
                            await page.add_init_script(path=str(HERE / "aura-caller.js"))
                            await page.goto(origin + "/call?source=microphone")
                            await page.get_by_label("Caller audio").select_option("microphone")
                            buffers = {key: base64.b64encode(assets[name]).decode() for key, name in
                                       (("card", "caller-card-clean.wav"), ("dob", "caller-registered-dob-clean.wav"),
                                        ("yes", "affirmative-14-clean.wav"))}
                            await page.evaluate("x => window.setupSyntheticCaller(x)", {"mode": args.mode, "wavs": buffers})
                            await page.get_by_role("button", name="Start call", exact=True).click()
                            await page.get_by_text("Connected · Scripted speech services").wait_for(timeout=22000)
                            await asyncio.sleep(1)
                            session, = voice.sessions.values()
                            turn = 2 if args.live else 1
                            if args.live:
                                await page.evaluate("window.speakSynthetic('card')")
                                await wait_for(lambda: any(r["kind"] == "assistant_played" and r["text"] == INTRO for r in session.audit), 25)
                            await page.evaluate("window.speakSynthetic('dob')")
                            await wait_for(lambda: any(r["kind"] == "assistant_start" and r["turn_id"] == turn for r in session.audit), 20)
                            if args.mode == "interrupted":
                                await asyncio.sleep(.75)
                            elif args.mode == "truncated":
                                await wait_for(lambda: any(r["kind"] == "assistant_incomplete" for r in session.audit), 8)
                            else:
                                await wait_for(lambda: any(r["kind"] == "assistant_end" and r["turn_id"] == turn for r in session.audit), 30)
                                end = next(r for r in session.audit if r["kind"] == "assistant_end" and r["turn_id"] == turn)
                                # A missing ACK still receives a fresh yes before the UI's verification timeout.
                                try:
                                    await wait_for(lambda: any(r["kind"] == "assistant_played" and r["turn_id"] == turn for r in session.audit),
                                                   end["samples"] / end["sample_rate"] + 2)
                                except TimeoutError:
                                    pass
                            await page.evaluate("window.speakSynthetic('yes')")
                            await wait_for(lambda: any(r["kind"] == "agent_text" and r["turn_id"] == turn + 1 for r in session.audit), 15)
                            if args.live:
                                await wait_for(lambda: any(r["kind"] == "assistant_played" and r["turn_id"] == turn + 1 for r in session.audit), 15)
                            await page.get_by_role("button", name="Stop call", exact=True).click()
                            await wait_for(lambda: not voice.sessions, 12)
                        finally:
                            events = await page.evaluate("window.callerEvidence")
                            await browser.close()
            finally:
                await runner.cleanup()
                report["browser_evidence"] = events
                (out / "diagnostic.json").write_text(json.dumps(report, indent=2), encoding="utf8")
            trace, = (out / "traces").glob("*.jsonl")
            rows = [json.loads(line) for line in trace.read_text(encoding="utf8").splitlines()]
            try:
                result = grade(rows, args.mode, events, args.live)
            except (AssertionError, ValueError, StopIteration) as exc:
                report["failed_check"] = str(exc) or type(exc).__name__
                (out / "diagnostic.json").write_text(json.dumps(report, indent=2), encoding="utf8")
                raise
            report.update(passed=True, **result)
            (out / "diagnostic.json").write_text(json.dumps(report, indent=2), encoding="utf8")
            print(json.dumps(result))
    finally:
        if funding:
            settled = funding.close()
            if inspect.isawaitable(settled):
                await settled


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["chrome", "msedge"], required=True)
    parser.add_argument("--mode", choices=["complete", "interrupted", "truncated", "cut", "no-render"], required=True)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--product-root", type=Path, default=HERE.parent)
    parser.add_argument("--web-root", type=Path, default=HERE)
    parser.add_argument("--live", action="store_true")
    options = parser.parse_args()
    sys.path[:0] = [str(options.product_root.resolve()), str(HERE.parent)]
    asyncio.run(run(options, checked_wavs(options.assets)))
