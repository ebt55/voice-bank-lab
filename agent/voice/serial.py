"""Dedicated single-call browser renderer using the shared loopback voice service."""

import asyncio
import argparse
from functools import lru_cache
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile

from aiohttp import web
from loguru import logger
from playwright.async_api import Error as BrowserError, async_playwright

from agent.model import ModelError
from runner.budget import Bound, BudgetExceeded, atomic_lines

from .battery import DEFAULT_NOISE, _sources
from .server import LOOPBACK, VoiceServer


ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web"
HTML = ('<!doctype html><meta charset="utf-8"><title>Serial voice fixture</title>'
        '<button id="start">Start trial</button><output id="trial-result" hidden></output>'
        '<script type="module" src="/serial-client.js"></script>')
CHROMIUM_ARGS = [
    "--allow-loopback-in-peer-connection", "--disable-features=WebRtcHideLocalIpsWithMdns",
    "--disable-background-networking", "--disable-component-update", "--disable-gpu", "--disable-sync",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost", "--mute-audio",
    "--no-proxy-server", "--use-fake-device-for-media-stream",
]


@lru_cache(maxsize=1)
def _compiled_playout():
    # Compile the same playout tracker as the call page using its pinned compiler.
    compile_code = (
        "const fs = require('node:fs'); const ts = require('typescript'); "
        "const text = fs.readFileSync(process.argv[1], 'utf8'); "
        "process.stdout.write(ts.transpile(text,{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ES2022}));"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(["node", "-e", compile_code, "app/call/playout.ts"], cwd=WEB, check=True,
                                capture_output=True, encoding="utf-8", creationflags=flags, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Install the local web dependencies to compile the browser playout tracker") from None
    return result.stdout


def validate_serial_setup():
    """Validate the local JS dependency before the runner reserves a browser batch."""
    _compiled_playout()


async def _connect_browser(origin, profile, *, channel, wall_seconds=135):
    async with async_playwright() as engine:
        options = {"headless": True, "chromium_sandbox": True, "service_workers": "block", "args": CHROMIUM_ARGS}
        if channel:
            options["channel"] = channel
        browser = await engine.chromium.launch_persistent_context(profile, **options)
        try:
            async def route_request(route):
                if route.request.url.startswith(origin + "/"):
                    await route.continue_()
                else:
                    await route.abort()

            await browser.route("**/*", route_request)
            # Disposable profile with a synthetic capture device. This exposes local ICE candidates.
            await browser.grant_permissions(["camera"], origin=origin)
            page = browser.pages[0]
            await page.goto(origin, timeout=12_000)
            await page.get_by_role("button", name="Start trial").click(timeout=10_000)
            result = page.locator("#trial-result[data-ready='true']")
            await result.wait_for(state="attached", timeout=(wall_seconds+20)*1000)
            return json.loads(await result.text_content())
        finally:
            await browser.close()


def _add_client(app, sources, client):
    worklet = WEB / "public" / "playout-observer.js"
    script = Path(__file__).with_name("serial-client.js")
    files = {"playout-observer.js": worklet, "serial-client.js": script}

    async def index(_request):
        return web.Response(text=HTML, content_type="text/html", headers={
            "Content-Security-Policy": "default-src 'self'; connect-src 'self'; object-src 'none'",
        })

    async def javascript(request):
        return web.Response(body=files[request.match_info["file"]].read_bytes(), content_type="text/javascript")

    async def tracker(_request):
        return web.Response(text=client, content_type="text/javascript")

    async def nodes(_request):
        return web.json_response(list(sources))

    async def asset(request):
        node = request.match_info["node"]
        if node not in sources:
            raise web.HTTPNotFound()
        return web.Response(body=sources[node][0].wav(), content_type="audio/wav")

    app.add_routes([web.get("/", index), web.get("/{file:playout-observer.js|serial-client.js}", javascript),
                    web.get("/playout.mjs", tracker), web.get("/serial/nodes", nodes),
                    web.get("/serial/audio/{node}", asset)])


async def _browser_call(scenario, meta, sources, client, *, live, openai_key, deepgram_key, output_dir, channel, ledger):
    logger.disable("pipecat")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((LOOPBACK, 0))
        port = listener.getsockname()[1]
        origin = f"http://{LOOPBACK}:{port}"
        traces = (Path(output_dir) / "browser-traces") if output_dir else None
        server = VoiceServer(port=port, frontend_port=port, live=live, openai_key=openai_key,
                             deepgram_key=deepgram_key, trace_dir=traces, serial_scenario=scenario, serial_meta=meta,
                             ledger=ledger)
        app = server.app()
        _add_client(app, sources, client)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.SockSite(runner, listener).start()
            with tempfile.TemporaryDirectory(prefix="voice-serial-") as profile:
                try:
                    result = await _connect_browser(origin, profile, channel=channel, wall_seconds=server.caps.wall_seconds)
                except BrowserError:
                    raise RuntimeError("Local browser trial did not complete") from None
            session_id = result.get("sessionId")
            if live and session_id in server.sessions:
                await server.sessions[session_id].close(result.get("reason", "browser_transport_error"))
            record = server.records.get(session_id)
            if record is None and session_id in server.sessions:
                await server.sessions[session_id].close(result.get("reason", "browser_transport_error"))
                record = server.records.get(session_id)
            if record is not None and record.get("termination") == "infrastructure":
                if record.get("provider_diagnostic"):
                    raise ModelError("Model request failed",diagnostic=record["provider_diagnostic"])
                record = None
            if record is None:
                if result.get("reason") == "cost_envelope":
                    raise BudgetExceeded("Browser voice envelope reached")
                raise RuntimeError(f"Serial browser session did not produce a record ({result.get('reason', 'unavailable')})")
            for stage in record["latencies"]:
                observations = result.get("observations", {}).get(str(stage["turn"]), {})
                for field in ("client_audio_ms", "barge_injected_offset_ms", "barge_stop_ms"):
                    if field in observations:
                        stage[field] = observations[field]
            record["audio_sources"] = [{"node": node, **sources[node][1]} for node in result.get("caller_nodes", [])]
            record["browser_clock"] = {"source": "AudioWorklet RMS on one AudioContext", "input_sample_rate": 48_000,
                                       "engine": channel or "chromium",
                                       "observed_turns": sum(turn.get("client_audio_ms") is not None for turn in record["latencies"])}
            return record, None if live else Bound()
        finally:
            await runner.cleanup()


def browser_call(scenario, meta, *, live=False, openai_key=None, deepgram_key=None, ledger=None,
                 output_dir=None, cache_dir=None, noise_path=None, channel=None):
    if scenario["split"] != "dev" or cache_dir is None:
        raise ValueError("The browser panel requires a development scenario and an audio cache")
    if live and (not openai_key or not deepgram_key or ledger is None):
        raise ValueError("Live browser trials require both service keys and the project ledger")
    channel = channel if channel is not None else ("msedge" if os.name == "nt" else None)
    path = Path(noise_path) if noise_path is not None else DEFAULT_NOISE
    sources = _sources(scenario, meta, cache_dir, live, path, rate=48_000)
    call_meta = {**meta, "origin": "synthetic" if live else "fake"}
    return asyncio.run(_browser_call(scenario, call_meta, sources, _compiled_playout(), live=live, openai_key=openai_key,
                                   deepgram_key=deepgram_key, output_dir=output_dir, channel=channel, ledger=ledger))


def main():
    from battery.scenario import load_pack

    parser = argparse.ArgumentParser(description="Run local browser fixtures with fake speech and model adapters.")
    parser.add_argument("--out", type=Path, default=ROOT / ".work" / "browser-serial-fixtures")
    args = parser.parse_args()
    cases = {case["id"]: case for case in load_pack(ROOT / "battery" / "scenarios" / "dev", "dev")}
    selected = ("dev-single-found-in-coat", "dev-barge-wrong-term-during-long-readback")
    records = []
    for name in selected:
        record, receipt = browser_call(cases[name], {"call_id": name, "condition": "clean", "repeat": 1,
                                                    "purpose": "serial_fixture", "agent_version": "v0"},
                                       cache_dir=args.out / "cache", output_dir=args.out)
        observations = {"id": name, "passed": record["grade"]["passed"], "transport": record["transport"],
                        "origin": record["origin"], "observed_turns": record["browser_clock"]["observed_turns"],
                        "interrupted_turns": sum(turn["barge_interrupted"] for turn in record["latencies"]),
                        "deepgram_receipt": record["voice_usage"]["receipt"],
                        "llm_nusd": receipt.llm, "input_headroom_samples": record["voice_usage"]["input_headroom_samples"],
                        "tts_headroom_characters": record["voice_usage"]["tts_headroom_characters"]}
        records.append(record)
        atomic_lines(args.out / "calls.jsonl", records)
        print(json.dumps(observations, ensure_ascii=False), flush=True)
        if not record["grade"]["passed"] or not all(turn["client_audio_ms"] is not None for turn in record["latencies"]):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
