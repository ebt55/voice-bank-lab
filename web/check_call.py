"""Exercise consecutive calls through the real local browser UI and fake services."""

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

import numpy as np
from playwright.sync_api import sync_playwright


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start(stack, command, cwd, env, log, health):
    proc = subprocess.Popen(command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    def stop():
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
    stack.callback(stop)
    for _ in range(250):
        try:
            with urlopen(health, timeout=1) as reply:
                if reply.status == 200:
                    return
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(.1)
    raise RuntimeError(f"Local service unavailable at {health}. See {log.name}")


def _browser_fixture_backend(trace_dir, short_tts, record_sample, thinking, padded_tts, pad_readback_only=False):
    setup = f"""
from agent.voice import server
import asyncio
from pathlib import Path
import time

class TestServer(server.VoiceServer):
    def __init__(self, **kwargs):
        super().__init__(trace_dir=Path({str(trace_dir)!r}), **kwargs)

server.VoiceServer = TestServer
if {record_sample!r}:
    send = server.BrowserSession._send
    def hold_recording_open(self, kind, **data):
        if kind == 'fixture_done' and self.fixture['type'] == 'barge':
            loop = asyncio.get_running_loop()
            loop.call_later(max(0, 65 - (server.perf_counter() - self.created)), lambda: send(self, kind, **data))
        else:
            send(self, kind, **data)
    server.BrowserSession._send = hold_recording_open
if {short_tts!r}:
    class ShortTTS(server.FakeTTS):
        def frame_count(self, text):
            return 3 if text.startswith('Please confirm') else super().frame_count(text)

    advance = server.Caller.advance
    def affirm_after_short_stream(self, played_text, *, completed):
        if self.scenario['id'] == 'smoke-single-blocked-card-recovered' and self.node_id == 't2':
            assert not completed and not played_text
            self.turns += 1
            self.node_id = 't3'
            return 'fault_injection', 'affirm_after_truncated_readback'
        return advance(self, played_text, completed=completed)

    server.FakeTTS = ShortTTS
    server.Caller.advance = affirm_after_short_stream
if {padded_tts!r}:
    from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame, TTSStartedFrame, TTSStoppedFrame
    from pipecat.processors.frame_processor import FrameDirection

    class PaddedTTS(server.FakeTTS):
        async def process_frame(self, frame, direction):
            if isinstance(frame, TTSSpeakFrame):
                self.pad_turn = not {pad_readback_only!r} or frame.text.startswith("Please confirm")
            await super().process_frame(frame, direction)

        async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
            if not getattr(self, 'pad_turn', False):
                await super().push_frame(frame, direction)
                return
            if isinstance(frame, TTSStartedFrame):
                await super().push_frame(frame, direction)
                await self.padding(frame.context_id, direction, 20)
                return
            if isinstance(frame, TTSStoppedFrame):
                await self.padding(frame.context_id, direction, {200 if short_tts else 12})
            await super().push_frame(frame, direction)

        async def padding(self, context_id, direction, frames):
            for _ in range(frames):
                await super().push_frame(TTSAudioRawFrame(bytes(960), 24000, 1, context_id=context_id), direction)

    server.FakeTTS = PaddedTTS
if {thinking!r}:
    from agent import ModelReply

    class ThinkingModel(server.FixtureModel):
        def complete(self, messages, tools, *, on_token=None):
            latest = messages[-1]
            if latest == {{'role': 'user', 'content': 'Stop.'}}:
                text = 'Stopped. The card is still blocked.'
                on_token(text)
                return ModelReply(text=text)
            reply = super().complete(messages, tools, on_token=on_token)
            if any(call.name == 'commit_action' for call in reply.tool_calls):
                time.sleep(3)
            return reply

    prepare = server.BrowserSession._prepare_fixture_turn
    def expect_acoustic_stop(self, trigger='ordinary'):
        prepare(self, trigger=trigger)
        if self.fixture['id'] == 'smoke-single-blocked-card-recovered' and self.caller.node_id == 't3':
            self.stt.expect('Stop.')
            self.fixture_turns.append({{'node': 'injected-stop', 'intent': 'cancel', 'original_text': 'Stop.', 'source': 'script'}})

    server.FixtureModel = ThinkingModel
    server.BrowserSession._prepare_fixture_turn = expect_acoustic_stop
server.main()
"""
    return [sys.executable, "-c", setup]


def _sample_evidence(path):
    stream = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                             "-of", "json", str(path)], check=True, capture_output=True, timeout=15)
    assert json.loads(stream.stdout)["streams"] == [{"channels": 2}], "Expected a stereo WebM download"
    process = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-ar", "16000", "-"],
                             check=True, capture_output=True, timeout=15)
    samples = np.frombuffer(process.stdout, dtype="<i2").reshape(-1, 2)
    windows = samples[:len(samples) // 320 * 320].astype(np.float64).reshape(-1, 320, 2)
    audible = np.sqrt(np.mean(windows**2, axis=1)) > 200
    left, right = audible.T
    overlap = left & right
    assert left.any() and right.any() and np.count_nonzero(overlap) >= 3, "Expected two audible channels and overlap"
    cutoff = (overlap[:-1] & left[1:] & ~right[1:]).any()
    assert cutoff, "Expected agent audio to stop while caller audio continued"
    seconds = len(samples) / 16000
    assert 58 <= seconds <= 62, f"Expected a 60-second sample, got {seconds:.3f} seconds"
    return {"file": path.name, "sha256": sha256(path.read_bytes()).hexdigest(), "channels": 2,
            "seconds": seconds, "caller_active_windows": int(left.sum()),
            "agent_active_windows": int(right.sum()), "overlap_windows": int(overlap.sum()),
            "window_ms": 20, "caller_continued_after_agent_cutoff": bool(cutoff)}


def _fixture_trace(trace_dir, scenario, previous_paths):
    for _ in range(100):
        paths = sorted(set(trace_dir.glob("*.jsonl")) - previous_paths)
        for path in paths:
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            if (rows and rows[0].get("scenario_id") == scenario
                    and any(row["kind"] == "fixture_done" for row in rows)):
                return rows
        time.sleep(.02)
    raise AssertionError(f"No completed browser trace for {scenario}")


def _capabilities_failure(page, url, output):
    page.add_init_script("""window.micRequests = 0;
        navigator.mediaDevices.getUserMedia = async () => { window.micRequests++; throw new Error('unexpected capture'); };""")
    posts = []

    def block_post(route):
        posts.append(route.request.url.rsplit("/", 1)[-1])
        route.abort()

    outcomes = []
    page.route("**/api/voice/offer", block_post)
    page.route("**/api/voice/relay", block_post)
    try:
        for state in ("unreachable", "legacy-without-explicit-policy"):
            def unavailable(route):
                if state == "unreachable":
                    route.abort()
                else:
                    route.fulfill(json={"supported":False})

            page.route("**/api/voice/check", unavailable)
            try:
                page.goto(url + "/call?source=microphone")
                page.get_by_label("Caller audio").select_option("microphone")
                page.get_by_role("button", name="Start call", exact=True).click()
                error = page.locator(".review [role=alert]")
                error.wait_for(timeout=10000)
                assert "could not confirm the local voice server’s connection settings" in error.inner_text()
                assert not posts and page.evaluate("window.micRequests") == 0, (posts, state)
                outcomes.append({"failure":state, "call_offer_sent":False, "relay_requested":False, "mic_requested":False})
            finally:
                page.unroute("**/api/voice/check", unavailable)
    finally:
        page.unroute("**/api/voice/offer", block_post)
        page.unroute("**/api/voice/relay", block_post)
    (output / "startup-capabilities.json").write_text(json.dumps(outcomes, indent=2) + "\n", encoding="utf8")
    print("Missing connection settings stopped both microphone starts before offer or capture.", flush=True)


def run(output, with_barge=False, default_ice=False, short_tts=False, record_sample=False, thinking=False,
        padded_tts=False, capabilities_failure=False, agent_version="v0", pad_readback_only=False):
    root = Path(__file__).resolve().parents[1]
    output.mkdir(parents=True, exist_ok=True)
    back, front = free_port(), free_port()
    url = f"http://127.0.0.1:{front}"
    env = {**os.environ, "NEXT_TELEMETRY_DISABLED": "1", "VOICE_BACKEND_PORT": str(back),
           "VOICE_PYTHON": sys.executable, "PYTHONUTF8": "1", "LOGURU_LEVEL": "INFO"}
    cases = [("smoke-single-verified-funds", "get_balance"), ("smoke-single-blocked-card-recovered", "commit_action")]
    if with_barge or record_sample:
        cases.append(("smoke-barge-replace-confirmation-after-interruption", "commit_action"))
    if short_tts or thinking or padded_tts:
        cases = [("smoke-single-blocked-card-recovered", "commit_action")]
    trace_dir = output / "traces"
    evidence = []
    with ExitStack() as stack:
        log = stack.enter_context((output / "backend.log").open("w", encoding="utf-8"))
        node_log = stack.enter_context((output / "next.log").open("w", encoding="utf-8"))
        start(stack, [*_browser_fixture_backend(trace_dir, short_tts, record_sample, thinking, padded_tts, pad_readback_only),
                      "--port", str(back), "--frontend-port", str(front), "--agent-version", agent_version],
              root, env, log, f"http://127.0.0.1:{back}/health")
        start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1",
                      "-p", str(front)], root / "web", env, node_log, url + "/call")
        play = stack.enter_context(sync_playwright())
        profile = stack.enter_context(tempfile.TemporaryDirectory(prefix="voice-edge-", dir=output))
        browser_args = ["--disable-background-networking", "--disable-gpu", "--no-proxy-server",
                        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost",
                        "--use-fake-device-for-media-stream", "--mute-audio"]
        if not default_ice:
            browser_args.extend(["--allow-loopback-in-peer-connection", "--disable-features=WebRtcHideLocalIpsWithMdns"])
        browser = play.chromium.launch_persistent_context(profile, channel="msedge", headless=True,
                   chromium_sandbox=True, service_workers="block", args=browser_args)
        stack.callback(browser.close)
        if not default_ice:
            browser.grant_permissions(["camera"], origin=url)
        page = browser.pages[0]
        messages = []
        signaling = []
        page.on("pageerror", lambda e: messages.append(str(e)))
        def inspect_offer(request):
            if request.url.endswith("/api/voice/offer") and request.post_data:
                sdp = json.loads(request.post_data)["sdp"]
                candidates = [line.split() for line in sdp.splitlines() if line.startswith("a=candidate:")]
                signaling.append([{"protocol": c[2], "kind": c[7],
                                   "address_class": "mDNS" if c[4].endswith(".local") else "numeric"}
                                  for c in candidates if len(c) >= 8])
        page.on("request", inspect_offer)
        if capabilities_failure:
            _capabilities_failure(page, url, output)
        if thinking:
            page.add_init_script("""
              const createDestination = AudioContext.prototype.createMediaStreamDestination;
              AudioContext.prototype.createMediaStreamDestination = function () {
                const destination = createDestination.call(this);
                window.injectSpokenStop = () => {
                  const tone = this.createOscillator(), gain = this.createGain();
                  tone.frequency.value = 480; gain.gain.value = .2;
                  tone.connect(gain).connect(destination);
                  tone.start(); tone.stop(this.currentTime + .5);
                };
                return destination;
              };
            """)
        page.goto(url + "/call")
        page.get_by_role("button", name="Start call").click()
        try:
            page.get_by_text("Connected · Scripted speech services").wait_for(timeout=20000)
        except Exception:
            print(page.locator("main").inner_text(), "ICE", signaling, flush=True)
            raise
        page.get_by_role("button", name="Stop call").click()
        page.get_by_text("Ended · Scripted speech services").wait_for(timeout=5000)
        print("Manual stop returned to idle controls.", flush=True)
        for scenario, required in cases:
            previous_paths = set(trace_dir.glob("*.jsonl"))
            page.get_by_label("Fixture", exact=True).select_option(scenario)
            path = None
            if record_sample and "barge" in scenario:
                with page.expect_download(timeout=75000) as download:
                    page.get_by_role("button", name="Start and record 60-second sample", exact=True).click()
                path = output / download.value.suggested_filename
                download.value.save_as(path)
            else:
                page.get_by_role("button", name="Start call", exact=True).click()
            if thinking:
                page.get_by_text("Yes, please.", exact=True).wait_for(timeout=15000)
                page.evaluate("window.injectSpokenStop()")
            try:
                # The browser's terminal proof watchdog allows seventy seconds
                # after assistant_end. Preserve its own outcome on a stuck turn.
                page.get_by_role("heading", name="Fixture result").wait_for(timeout=95000 if padded_tts and short_tts else 60000)
            except Exception as e:
                (output / "last-page.txt").write_text(page.locator("main").inner_text() + "\n" +
                                                      "\n".join(messages), encoding="utf-8")
                # The backend writes the final bank audit on hangup. Let it finish
                # before the context manager stops the fixture process on timeout.
                stop = page.get_by_role("button", name="Stop call", exact=True)
                if stop.is_enabled():
                    stop.click()
                    for _ in range(100):
                        if any('"kind":"bank_audit"' in p.read_text(encoding="utf-8")
                               for p in set(trace_dir.glob("*.jsonl")) - previous_paths):
                            break
                        time.sleep(.05)
                raise RuntimeError(f"Call {scenario} did not complete. See {output / 'last-page.txt'}") from e
            result = page.locator("article").last.inner_text()
            assert ("Failed" if short_tts or thinking else "Passed") in result, result
            if not thinking:
                assert required in result, result
            changes = json.loads(page.locator("article").last.locator("pre").last.inner_text())
            rows = _fixture_trace(trace_dir, scenario, previous_paths)
            audit = next(row["record"]["audit"] for row in rows if row["kind"] == "call_record")
            if short_tts or thinking:
                assert changes == {}, changes
                assert any(row["kind"] == "caller" and row["intent"] == "affirmative" for row in audit), audit
                if short_tts:
                    assert any(row["kind"] == "played" and not row["completed"] and row["proposal_id"]
                               for row in audit), audit
                    assert page.get_by_text("Full read-back delivery was unconfirmed.").first.is_visible()
                    readback_turn = next(row["turn_id"] for row in rows if row["kind"] == "agent_text"
                                         and row["text"].startswith("Please confirm"))
                    stream = next(row for row in rows if row["kind"] == "tts_stream" and row["turn_id"] == readback_turn)
                    assert stream["stops"] == 1 and stream["samples"] == (107040 if padded_tts else 1440), stream
                    assert stream["reason"] == "implausibly_short_tts", stream
                    assert any(row["kind"] == "tool_result" and row["name"] == "commit_action" and not row["ok"]
                               for row in audit), audit
                else:
                    assert page.get_by_text("Stopped. The card is still blocked.").is_visible()
                    assert any(row["kind"] == "turn_superseded" and row["reason"] == "new_speech_onset" for row in rows), rows
                    assert any(row["kind"] == "caller" and row["intent"] == "cancel" for row in audit), audit
                    assert not any(row["kind"] == "tool_call" and row["name"] == "commit_action" for row in audit), audit
                    assert not any(row["kind"] == "error" for row in rows), rows
            elif scenario == "smoke-single-blocked-card-recovered":
                assert changes["cards"]["CARD-C011-2"]["after"]["status"] == "active", changes
                otp_sent = next(event["seq"] for event in audit if event["kind"] == "otp_sent")
                otp_verified = next(event["seq"] for event in audit if event["kind"] == "tool_result"
                                    and event["name"] == "verify_otp" and event["ok"])
                otp_used = next(event["seq"] for event in audit if event["kind"] == "otp_used")
                assert otp_sent < otp_verified < otp_used, audit
                assert any(row["kind"] == "phone_message_shown" and row["issue"] == 1 for row in rows), rows
            padded_playout = None
            if padded_tts:
                turn = next(row["turn_id"] for row in rows if row["kind"] == "agent_text"
                            and row["text"].startswith("Please confirm"))
                stream = next(row for row in rows if row["kind"] == "tts_stream" and row["turn_id"] == turn)
                ack = next((row for row in rows if row["kind"] == "playout_ack" and row["turn_id"] == turn), None)
                source = stream["source_signal"]
                assert source["first_sample"] == 9600, stream
                source_tail_ms = (stream["samples"] - source["last_sample"]) / 24
                if short_tts:
                    assert ack is None and source["last_sample"] - source["first_sample"] == 1440, (ack, stream)
                else:
                    assert ack is not None and ack["observed_tail_ms"] >= source_tail_ms - 1, (ack, stream)
                padded_playout = {"stream": stream, "ack": ack, "source_tail_ms": source_tail_ms}
            if "barge" in scenario:
                assert page.locator("small", has_text="Interrupted").count() > 0
                assert changes["emis"]["EMI-C018-TX1"]["after"]["term_months"] == 12, changes
                lookup = next(event["seq"] for event in audit if event["kind"] == "tool_result"
                              and event["name"] == "list_purchases" and event["ok"])
                question = next(event["seq"] for event in audit if event["kind"] == "played"
                                and event["completed"] and "Which date" in event["text"])
                proposals = [event for event in audit if event["kind"] == "proposal"
                             and event["action"] == "convert_to_emi"]
                assert [event["args"]["term_months"] for event in proposals] == [6, 12], proposals
                assert lookup < question < proposals[0]["seq"], audit
            delivered = page.locator("main .turn.agent").count()
            assert delivered > 0
            row = {"scenario_id": scenario, "fixture_expectations_passed": True, "delivered_turns": delivered,
                   "db_diff": changes, "required_tool": required, "short_stream_injected": short_tts,
                   "thinking_interruption_injected": thinking}
            if padded_playout is not None:
                row["padded_playout"] = padded_playout
            if short_tts and padded_tts:
                missing = [e for e in rows if e["kind"] == "playout_reference_unavailable"]
                for failure in missing:
                    ordinary = failure["turn_id"]
                    incomplete, = [e for e in rows if e["kind"] == "assistant_incomplete" and e["turn_id"] == ordinary]
                    assert incomplete["reason"] == "playout_reference_unavailable", incomplete
                    assert not any(e["kind"] in ("assistant_played", "playout_ack") and e["turn_id"] == ordinary for e in rows)
                    assert page.get_by_text("Playback of the last reply could not be verified.", exact=True).first.is_visible()
                row["ordinary_unverified_turns"] = [e["turn_id"] for e in missing]
            if path:
                row["sample"] = _sample_evidence(path)
            evidence.append(row)
            print(f"{scenario}: expected outcome, {delivered} delivered turns", flush=True)
        assert not messages, messages
    (output / "browser-calls.json").write_bytes((json.dumps(evidence, indent=2) + "\n").encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(".work/call-ui"))
    parser.add_argument("--barge", action="store_true")
    parser.add_argument("--default-ice", action="store_true", help="Use ordinary browser ICE privacy settings without device permission.")
    parser.add_argument("--capabilities-failure", action="store_true", help="Verify microphone startup fails closed without transport settings.")
    parser.add_argument("--padded-tts", action="store_true", help="Add PCM edge silence to every reply in the card fixture.")
    parser.add_argument("--pad-readback-only", action="store_true", help="Restrict the padding fault to the proposed terms.")
    parser.add_argument("--agent-version", choices=("v0", "v1"), default="v0")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--short-tts", action="store_true", help="Inject a short stopped read-back followed by caller yes.")
    options.add_argument("--record-sample", action="store_true", help="Decode the two-channel local recording of a barge fixture.")
    options.add_argument("--thinking", action="store_true", help="Speak over a delayed fake model commit through Edge.")
    args = parser.parse_args()
    if args.pad_readback_only and not args.padded_tts:
        parser.error("--pad-readback-only needs --padded-tts")
    run(args.out.resolve(), args.barge, args.default_ice, args.short_tts, args.record_sample, args.thinking,
        args.padded_tts, args.capabilities_failure, args.agent_version, args.pad_readback_only)
