"""Measure a single local Chromium / Pipecat synthetic WebRTC session."""

import argparse
import asyncio
from importlib.metadata import version
import json
import math
from pathlib import Path
import platform
import socket
import tempfile
from unittest.mock import patch

from aiohttp import web
import numpy as np
from pipecat.frames.frames import InputAudioRawFrame, OutputAudioRawFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.workers.runner import WorkerRunner
from playwright.async_api import Error as BrowserError, async_playwright


HERE = Path(__file__).resolve().parent
LOOPBACK = "127.0.0.1"
SAMPLE_RATE = 48000
UPLINK_HZ = 440
DOWNLINK_HZ = 880


class ToneBridge(FrameProcessor):
    """Measure decoded uplink PCM and return distinct synthetic downlink PCM."""

    def __init__(self):
        super().__init__()
        self.uplink_chunks = []
        self.downlink_offset = 0

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if not isinstance(frame, InputAudioRawFrame):
            await self.push_frame(frame, direction)
            return

        if (frame.sample_rate, frame.num_channels) != (SAMPLE_RATE, 1):
            raise ValueError("The probe requires 48 kHz mono PCM")
        uplink = np.frombuffer(frame.audio, dtype="<i2")
        self.uplink_chunks.append(uplink)
        sample_indices = np.arange(self.downlink_offset, self.downlink_offset + uplink.size)
        self.downlink_offset += uplink.size
        downlink = 0.2 * 32767 * np.sin(2 * np.pi * DOWNLINK_HZ * sample_indices / SAMPLE_RATE)
        await self.push_frame(
            OutputAudioRawFrame(
                audio=downlink.astype("<i2").tobytes(),
                sample_rate=SAMPLE_RATE,
                num_channels=1,
            ),
            direction,
        )

    def sample(self):
        chunks, self.uplink_chunks = self.uplink_chunks, []
        if not chunks:
            return {"frames": 0, "samples": 0, "nonSilentFrames": 0, "rms": 0, "peakHz": 0}

        pcm = np.concatenate(chunks).astype(np.float64) / 32768
        power = np.square(pcm)
        frame_starts = np.cumsum([0] + [chunk.size for chunk in chunks[:-1]])
        frame_lengths = [chunk.size for chunk in chunks]
        frame_mean_square = np.add.reduceat(power, frame_starts) / frame_lengths
        spectrum = abs(np.fft.rfft(pcm * np.hanning(pcm.size)))
        peak_bin = np.argmax(spectrum[1:]) + 1
        return {
            "frames": len(chunks),
            "samples": pcm.size,
            "nonSilentFrames": int(np.count_nonzero(frame_mean_square >= 0.01**2)),
            "rms": float(np.sqrt(np.mean(power))),
            "peakHz": float(peak_bin * SAMPLE_RATE / pcm.size),
        }


def check_loopback_sdp(sdp):
    candidates = [line.split() for line in sdp.splitlines() if line.startswith("a=candidate:")]
    if not candidates or any(
        len(candidate) < 8
        or candidate[2].lower() != "udp"
        or candidate[4] != LOOPBACK
        or candidate[6:8] != ["typ", "host"]
        for candidate in candidates
    ):
        raise web.HTTPBadRequest(text="The probe requires only loopback UDP host candidates")


class ProbeSession:
    def __init__(self):
        self.connection = None
        self.runner = WorkerRunner(handle_sigint=False)
        self.running = None
        self.bridge = ToneBridge()

    async def client_html(self, _request):
        return web.FileResponse(
            HERE / "client.html",
            headers={
                "Content-Security-Policy": "default-src 'self'; connect-src 'self'",
                "Permissions-Policy": "microphone=()",
            },
        )

    async def client_js(self, _request):
        return web.FileResponse(HERE / "client.js")

    async def offer(self, request):
        if self.connection is not None:
            raise web.HTTPConflict(text="The probe accepts one session")
        offer = await request.json()
        if offer["type"] != "offer":
            raise web.HTTPBadRequest(text="Expected an SDP offer")
        check_loopback_sdp(offer["sdp"])

        self.connection = SmallWebRTCConnection(ice_servers=[])
        await self.connection.initialize(offer["sdp"], offer["type"])
        answer = self.connection.get_answer()
        check_loopback_sdp(answer["sdp"])
        transport = SmallWebRTCTransport(
            webrtc_connection=self.connection,
            params=TransportParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                audio_in_sample_rate=SAMPLE_RATE,
                audio_out_sample_rate=SAMPLE_RATE,
            ),
        )
        worker = PipelineWorker(
            Pipeline([transport.input(), self.bridge, transport.output()]),
            enable_rtvi=False,
            enable_turn_tracking=False,
            idle_timeout_secs=None,
        )
        await self.runner.add_workers(worker)
        self.running = asyncio.create_task(self.runner.run())
        return web.json_response(answer)

    async def sample(self, _request):
        return web.json_response(self.bridge.sample())

    async def close(self):
        try:
            if self.running:
                await self.runner.cancel(reason="Probe complete")
                await asyncio.wait_for(self.running, timeout=8)
        finally:
            if self.connection is not None:
                await self.connection.disconnect()


async def run_browser(channel, seconds, url, work_dir, report):
    with tempfile.TemporaryDirectory(prefix="profile-", dir=work_dir) as profile:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch_persistent_context(
                profile,
                channel=channel,
                headless=True,
                chromium_sandbox=True,
                service_workers="block",
                ignore_default_args=[
                    "--disable-client-side-phishing-detection",
                    "--unsafely-disable-devtools-self-xss-warnings",
                ],
                args=[
                    "--allow-loopback-in-peer-connection",
                    "--disable-features=WebRtcHideLocalIpsWithMdns",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-domain-reliability",
                    "--disable-gpu",
                    "--disable-sync",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost",
                    "--mute-audio",
                    "--no-first-run",
                    "--no-proxy-server",
                    "--use-fake-device-for-media-stream",
                ],
                timeout=15000,
            )
            try:
                async def allow_local_requests(route):
                    if route.request.url.startswith(url + "/"):
                        await route.continue_()
                    else:
                        await route.abort()

                await browser.route("**/*", allow_local_requests)
                # Chromium enumerates the loopback ICE interface when the origin
                # has camera or microphone permission. The disposable profile
                # authorizes a fake camera for ICE only. The page opens no devices.
                await browser.grant_permissions(["camera"], origin=url)
                page = browser.pages[0]
                await page.goto(f"{url}/?seconds={seconds}", timeout=10000)
                devtools = await browser.new_cdp_session(page)
                report["browserProduct"] = (await devtools.send("Browser.getVersion"))["product"]
                await page.get_by_role("button", name="Start synthetic audio").click()
                return await asyncio.wait_for(
                    page.evaluate("() => window.probeResult"), timeout=3 * seconds + 25
                )
            finally:
                await browser.close()


async def run_session(channel, seconds, work_dir, report):
    # aioice normally excludes loopback. Constrain its address enumeration in this
    # dedicated probe process so the server never binds a media socket on the LAN.
    with patch("aioice.ice.get_host_addresses", return_value=[LOOPBACK]):
        session = ProbeSession()
        app = web.Application()
        app.add_routes(
            [
                web.get("/", session.client_html),
                web.get("/probe.js", session.client_js),
                web.post("/offer", session.offer),
                web.get("/sample", session.sample),
            ]
        )
        server = web.AppRunner(app)
        await server.setup()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind((LOOPBACK, 0))
                port = listener.getsockname()[1]
                await web.SockSite(server, listener).start()
                url = f"http://{LOOPBACK}:{port}"
                return await run_browser(channel, seconds, url, work_dir, report)
        finally:
            await server.cleanup()
            await session.close()


def check_result(result, seconds):
    if result.get("error"):
        return [result["error"]]
    windows = result["windows"]
    if len(windows) != 3 or windows[-1]["seconds"] < 3 * seconds:
        return ["Expected three completed measurement intervals"]

    expected_pair = {
        "state": "succeeded",
        "localAddress": LOOPBACK,
        "remoteAddress": LOOPBACK,
        "localType": "host",
        "remoteType": "host",
        "protocol": "udp",
    }
    failures = []
    previous = result["initialRtp"]
    for index, window in enumerate(windows, start=1):
        rtp = window["browserRtp"]
        if rtp["candidatePair"] != expected_pair:
            failures.append(f"Interval {index} did not select loopback UDP host candidates")
        if (rtp["connectionState"], rtp.get("dtlsState")) != ("connected", "connected"):
            failures.append(f"Interval {index} did not keep WebRTC and DTLS connected")
        for direction in ("up", "down"):
            flow = rtp[direction]
            if (flow["packets"] <= previous[direction]["packets"]
                    or flow["bytes"] <= previous[direction]["bytes"]
                    or flow.get("codec") != "audio/opus"):
                failures.append(f"Interval {index} had no new Opus RTP in direction {direction}")

        browser_pcm = window["browserPcm"]
        if (browser_pcm["observations"] < 4
                or browser_pcm["toneObservations"] < math.ceil(browser_pcm["observations"] * 0.9)):
            failures.append(f"Interval {index} had insufficient decoded 880 Hz browser PCM")
        server_pcm = window["serverPcm"]
        if (server_pcm["samples"] < seconds * SAMPLE_RATE * 0.9
                or server_pcm["nonSilentFrames"] < math.ceil(server_pcm["frames"] * 0.9)
                or server_pcm["rms"] < 0.01
                or abs(server_pcm["peakHz"] - UPLINK_HZ) > 10):
            failures.append(f"Interval {index} had insufficient decoded 440 Hz server PCM")
        previous = rtp
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("msedge", "chrome"), default="msedge")
    parser.add_argument("--seconds-per-interval", type=int, choices=range(1, 31), default=10,
                        metavar="1-30")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    work_dir = HERE.parents[1] / ".work" / "webrtc-probe"
    work_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "os": platform.platform(),
        "python": platform.python_version(),
        "machine": platform.machine(),
        "packages": {
            package: version(package)
            for package in ("pipecat-ai", "aiortc", "aioice", "av", "pylibsrtp", "playwright")
        },
        "browserChannel": args.browser,
        "secondsPerInterval": args.seconds_per_interval,
    }
    try:
        result = asyncio.run(run_session(args.browser, args.seconds_per_interval, work_dir, report))
    except (BrowserError, OSError, TimeoutError) as error:
        result = {"error": str(error) or type(error).__name__}
    report.update(result)
    report["failures"] = check_result(result, args.seconds_per_interval)
    report["passed"] = not report["failures"]
    evidence = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(evidence + "\n", encoding="utf-8")
    print(evidence)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
