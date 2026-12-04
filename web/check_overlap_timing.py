"""Paired real-time overlap study on a chosen local production checkout and its compiled browser client."""
import argparse
import asyncio
import base64
from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

import numpy as np
from aiohttp import web
from pipecat.frames.frames import VADUserStartedSpeakingFrame
from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from tools.overlap_measurement import analyze, checksum, load_json, transient_wav


def fixtures():
    # Interleave browser order across the three paired repetitions. Each call is serialized.
    for repeat, browsers in ((1, ("chrome", "msedge")), (2, ("msedge", "chrome")), (3, ("chrome", "msedge"))):
        for browser in browsers:
            yield browser, repeat, "corrected"
    for case in ("ordinary", "nuisance"):
        for browser in ("chrome", "msedge"):
            yield browser, 1, case


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode())


def identify(root, lib):
    hashes = lib.product_hashes()
    for p in sorted((root / "web/app/call").glob("*.ts")):
        hashes[p.relative_to(root).as_posix()] = checksum(p)
    cookie = root / "BASELINE-REVISION"
    commit = cookie.read_text().strip() if cookie.is_file() else subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, text=True).strip()
    overlay_path = root / "TREATMENT.json"
    overlay = load_json(overlay_path) if overlay_path.exists() else {}
    built = root / "web/.next/static/chunks"
    chunks = {p.relative_to(built).as_posix(): checksum(p) for p in sorted(built.rglob("*.js"))}
    if not chunks:
        raise ValueError("Missing compiled browser JavaScript")
    return {"base_revision": commit, "product_revision": commit if not overlay else commit + " plus documented local overlay",
            "treatment_sha256": overlay, "next_build": (root / "web/.next/BUILD_ID").read_text().strip(),
            "compiled_js_chunks": len(chunks), "compiled_js_manifest_sha256": sha256(json.dumps(chunks, sort_keys=True).encode()).hexdigest(),
            "platform": {"os": platform.system(), "version": platform.version(), "python": platform.python_version()},
            "packages": {name: version(name) for name in ("aiortc", "pipecat-ai", "onnxruntime", "playwright", "soundfile")},
            "product_source_sha256": hashes, "local_harness_sha256": checksum(Path(__file__)),
            "measurement_sha256": checksum(HERE / "tools/overlap_measurement.py")}


async def nuisance(lib, engine, channel, sources, tmp, out, back, front):
    # The input noise can precede yes by twenty seconds. Use actual VAD onsets
    # to bound the classifier's comparison region, independent of source labels.
    class OnsetClip(lib.ClipTranscriber):
        async def process_frame(self, frame, direction):
            if isinstance(frame, VADUserStartedSpeakingFrame):
                self.start_sample = max(self.start_sample, len(self.pcm) // 2 - 2 * lib.INPUT_RATE)
            await super().process_frame(frame, direction)

    out.mkdir(parents=True, exist_ok=False)
    tmp.mkdir()
    stt, tts = OnsetClip(sources), lib.LocalTTS()
    ledger = lib.Ledger(tmp / "fixture-ledger")
    voice = lib.server.VoiceServer(port=back, frontend_port=front, live=True, g1=False, subject=lib.SUBJECT,
                                   agent_version="v1", readback_decision={"code_spoken": True},
                                   ledger=ledger, trace_dir=tmp / "trace")
    runner = web.AppRunner(voice.app(), access_log=None)
    await runner.setup()
    record = {"case": "nuisance", "browser": channel, "started_utc": datetime.now(UTC).isoformat(),
              "provider_requests": 0, "human_attempts": 0, "capture": "synthetic browser microphone and rendered remote output",
              "stt": "known-clip match on decoded input at real VAD endpoint with 2 s onset lookback",
              "model": "fixed EMI tool decisions through production v1", "tts": "Windows System.Speech local CPU"}
    def speech(key, caps, **settings):
        lib.require(key is None, "Offline setup must have no speech key")
        return stt, tts
    try:
        await web.TCPSite(runner, "127.0.0.1", back).start()
        with patch.multiple(lib.server, OpenAIChatModel=lib.JourneyModel, deepgram_services=speech):
            browser = await engine.launch(channel=channel, headless=True, chromium_sandbox=True, args=lib.FLAGS)
            try:
                record["browser_version"] = browser.version
                page = await browser.new_page(service_workers="block")
                await page.add_init_script(path=lib.TOOLS / "receipt_browser_caller.js")
                await page.goto(f"http://127.0.0.1:{front}/call?source=microphone")
                await page.get_by_label("Caller audio").select_option("microphone")
                sounds = transient_wav()
                all_sources = {**sources, "sounds": (sounds, {"source_id": "sounds", "text": "", "source_sha256": sha256(sounds).hexdigest(),
                              "origin": {"kind": "offline_synthetic_nonspeech", "tap_ms": [0, 40], "fan_ms": [3000, 3550]}})}
                entries = [{**info, "wav": base64.b64encode(wav).decode("ascii")} for wav, info in all_sources.values()]
                await page.evaluate("a => receiptJourney.configure(...a)", [entries,
                    {"source": "sounds", "turn": 1, "offsetMs": 2050}, None,
                    (lib.TOOLS / "receipt_browser_capture.js").read_text(encoding="utf8")])
                await page.get_by_role("button", name="Start call", exact=True).click()
                await page.get_by_text("Connected · Live speech services").wait_for(timeout=30000)
                session, = voice.sessions.values()
                record["session_id"] = session.id
                try:
                    await asyncio.sleep(.55)
                    await page.evaluate("receiptJourney.speak('twelve', 'connected')")
                    deadline = asyncio.get_running_loop().time() + 90
                    while asyncio.get_running_loop().time() < deadline:
                        if any(r["kind"] == "assistant_render_reference" and r.get("turn_id") == 1 for r in session.audit):
                            await asyncio.sleep(1.05)
                            await page.evaluate("receiptJourney.speak('yes', 'sender_reference_plus_1050_ms')")
                            await lib.wait_event(session, "assistant_played", 2, 65)
                            record["end_observation"] = "second_reply_played"
                            break
                        if session.closed or any(r["kind"] in ("interrupted", "assistant_incomplete", "error",
                                                              "receiver_playout_abandoned") for r in session.audit):
                            record["end_observation"] = "readback_unavailable_after_nuisance"
                            break
                        await asyncio.sleep(.05)
                    else:
                        record["end_observation"] = "readback_wait_deadline"
                finally:
                    if (await page.evaluate("receiptJourney.state()"))["capture_started"]:
                        await lib.save_browser(page, out)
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
            lib.save_audio(out / "uplink.flac", np.frombuffer(stt.pcm, dtype="<i2"), lib.INPUT_RATE)
        write(out / "speech.json", {"matches": stt.matches, "tts": tts.utterances,
                                    "source_templates": [v[1] for v in sources.values()]})
        write(out / "result.json", record)


async def run(out, root, phase, selected):
    sys.path.insert(0, str(root))
    from web import check_receipt_journey as lib
    lib.require(lib.ROOT == root, "Imported voice harness from a different checkout")
    identity = identify(root, lib)
    path = out / phase / "identity.json"
    if path.exists():
        lib.require(load_json(path)["product_source_sha256"] == identity["product_source_sha256"] and
                    load_json(path)["next_build"] == identity["next_build"], "Product or build differs from this arm")
    else:
        write(path, identity)
    if phase == "before":
        lib.require(identity["product_revision"].startswith("171f716"), "The baseline must be the declared revision")
    sources = lib.caller_sources()
    back, front = lib.free_port(), lib.free_port()
    while back == front:
        front = lib.free_port()
    with tempfile.TemporaryDirectory(prefix="receipt-overlap-") as directory, ExitStack() as stack:
        tmp = Path(directory)
        log = stack.enter_context((tmp / "next.log").open("w", encoding="utf8"))
        lib.start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                  lib.FRONT, {**os.environ, "NEXT_TELEMETRY_DISABLED": "1", "VOICE_BACKEND_PORT": str(back)}, log,
                  f"http://127.0.0.1:{front}/call")
        async with async_playwright() as engine:
            for browser, repeat, case in fixtures():
                if selected != "all" and selected != case:
                    continue
                here = out / phase / browser / f"{repeat:02}" / case
                # A partial or failed attempt counts. Never overwrite it or silently retry it.
                if not here.exists():
                    try:
                        private = tmp / f"{browser}-{repeat}-{case}"
                        if case == "nuisance":
                            await nuisance(lib, engine.chromium, browser, sources, private, here, back, front)
                        else:
                            await lib.record_case(engine.chromium, case, browser, sources, private, here, back, front)
                    except Exception as error:
                        write(here / "error.json", {"case": case, "type": type(error).__name__, "detail": str(error)})
                if identify(root, lib)["product_source_sha256"] != identity["product_source_sha256"]:
                    raise RuntimeError("The product changed during this arm; preserve the original attempt")
                measured = analyze(here, case)
                write(here / "measurement.json", measured)
                print(json.dumps({"phase": phase, "browser": browser, "repeat": repeat, "case": case,
                                  "valid_transaction": measured["valid_transaction"], "timing": measured.get("measurement")}), flush=True)


def summarize(out, *, check=False):
    def record(path, value):
        if check:
            if load_json(path) != value:
                raise ValueError(f"Recomputed measurements differ from {path.relative_to(out)}")
        else:
            write(path, value)

    records = []
    for phase in ("before", "after"):
        for browser, repeat, case in fixtures():
            here = out / phase / browser / f"{repeat:02}" / case
            if not here.exists():
                continue
            result = analyze(here, case)
            record(here / "measurement.json", result)
            records.append({"phase": phase, "browser": browser, "repeat": repeat, "case": case,
                            "directory": here.relative_to(out).as_posix(), **result})
    record(out / "measurements.json", records)
    pairs = []
    index = {(r["phase"], r["browser"], r["repeat"], r["case"]): r for r in records}
    for browser, repeat, case in fixtures():
        if case != "corrected":
            continue
        a, b = (index.get((phase, browser, repeat, case)) for phase in ("before", "after"))
        if not a or not b:
            continue
        same_caller = (all(a.get("source_hashes", {}).get(k) and a["source_hashes"][k] == b.get("source_hashes", {}).get(k)
                           for k in ("six", "change")) and a.get("input_schedule", [])[:2] == b.get("input_schedule", [])[:2])
        old_a, old_b = (r.get("agent_source_pcm_sha256", [])[:1] for r in (a, b))
        same_agent = bool(old_a) and old_a == old_b
        eligible = same_caller and same_agent and all(x.get("measurement", {}).get("classification") == "genuine_overlap" for x in (a, b))
        pre, post = (r.get("measurement", {}).get("stop_after_sustained_onset_ms") for r in (a, b))
        pairs.append({"browser": browser, "repeat": repeat, "matched_caller_and_schedule": same_caller,
                      "matched_old_agent_pcm": same_agent,
                      "all_agent_audio_sources_matched": a.get("agent_source_pcm_sha256") == b.get("agent_source_pcm_sha256"),
                      "eligible": eligible, "before_ms": pre, "after_ms": post,
                      "paired_reduction_ms": pre - post if eligible else None,
                      "verified_receipt_before": a["valid_transaction"], "verified_receipt_after": b["valid_transaction"]})
    arms = {}
    for phase in ("before", "after"):
        subset = [r for r in records if r["phase"] == phase]
        corrected = [r for r in subset if r["case"] == "corrected"]
        controls = [r for r in subset if r["case"] != "corrected"]
        arms[phase] = {"assigned": 10, "recorded": len(subset), "corrected": len(corrected),
                       "verified_corrected": sum(r["valid_transaction"] for r in corrected),
                       "verified_all": sum(r["valid_transaction"] for r in subset),
                       "controls_recorded": len(controls), "controls_passed": sum(r.get("control_pass", False) for r in controls),
                       "false_receiver_holds": sum(r.get("false_receiver_holds", 0) for r in controls),
                       "control_abandonments": sum(len(r.get("abandonments", [])) for r in controls),
                       "rejected_commit_attempts": sum(r.get("guard_refusals", 0) for r in subset)}
    record(out / "summary.json", {"paired_corrected": pairs, "arms": arms,
        "final_analysis_sha256": checksum(HERE / "tools/overlap_measurement.py"),
        "verified_original_stereo": sum(r.get("observed_stereo_digest_verified", False) for r in records),
        "verified_bidirectional_loopback_opus": sum(r.get("verified_loopback_opus", False) for r in records)})
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product", type=Path, default=HERE)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--phase", choices=("before", "after"))
    parser.add_argument("--case", choices=("corrected", "ordinary", "nuisance", "all"), default="all")
    parser.add_argument("--out", type=Path, default=HERE / "docs/evidence/overlap-study")
    action.add_argument("--summarize", action="store_true", help="Recompute all recorded measurements from FLAC and raw trace")
    action.add_argument("--check", action="store_true", help="Verify the saved measurements against the recordings and bank traces")
    args = parser.parse_args()
    if args.summarize or args.check:
        print(f"{len(summarize(args.out.resolve(), check=args.check))} recorded attempts analyzed")
    else:
        asyncio.run(run(args.out.resolve(), args.product.resolve(), args.phase, args.case))
