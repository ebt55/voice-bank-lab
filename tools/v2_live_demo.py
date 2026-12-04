"""One-command local v2.2 microphone demo launcher, caller script printer, and offline room-noise boundary check."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

AGENT_VERSION = "v2.2"
DUPLEX_MODEL = "gpt-6-luna"
DEFAULT_PORT = 8765

CALLER_SCRIPT_5_LINES = (
    "1. Greet & verify (registered line): \"Hi, I want to convert my recent purchase into a 12-month EMI. My date of birth is July 11, 1990.\"",
    "2. Trigger 6-month vs 12-month read-back check: Listen for normalized rupee/paise & \"E.M.I.\" terms before confirming.",
    "3. Test post-affirmative withdrawal hold (1.3s): Say \"Yes, go ahead\" -> wait 300ms -> say \"No, cancel that\" to see the hold abort.",
    "4. Re-confirm cleanly: \"Actually, yes please go ahead and confirm the 12-month plan.\"",
    "5. Verify spoken receipt: Confirm SQLite shows the new EMI row and you hear the exact committed monthly installment & total.",
)


def demo_page_url(frontend_port: int, *, fake: bool, subject: str = "C018") -> str:
    """Build loopback /call URL cleanly without duplicating '?' or breaking '#' fragments."""
    base = f"http://{LOOPBACK}:{frontend_port}/call"
    params = [] if fake else ["source=microphone"]
    if subject and subject != "C018":
        params.append(f"subject={subject}")
    return f"{base}?{'&'.join(params)}" if params else base
INPUT_RATE = 16_000
LOOPBACK = "127.0.0.1"


def _room_hum_pcm(seconds: float, *, dbfs: float = -45.0, sample_rate: int = INPUT_RATE, seed: int = 20261201) -> bytes:
    """Synthesize stationary -45 dBFS physical-mic AC room hum (every 20 ms frame sits cleanly at -45 dBFS)."""
    import numpy as np

    del seed
    n = int(round(seconds * sample_rate))
    t = np.arange(n, dtype=np.float64) / sample_rate
    raw = np.sin(2.0 * np.pi * 50.0 * t)
    current_rms = float(np.sqrt(np.mean(raw ** 2)))
    target_rms = (10.0 ** (dbfs / 20.0)) * 32768.0
    scaled = np.clip(np.round(raw * (target_rms / max(current_rms, 1e-9))), -32767, 32767).astype("<i2")
    return scaled.tobytes()


def _speech_burst_pcm(seconds: float, *, dbfs: float = -18.0, sample_rate: int = INPUT_RATE) -> bytes:
    """Synthesize a voiced harmonic burst simulating spoken 'Yes, I confirm.'."""
    import numpy as np

    n = int(round(seconds * sample_rate))
    t = np.arange(n, dtype=np.float64) / sample_rate
    raw = (
        0.50 * np.sin(2.0 * np.pi * 180.0 * t)
        + 0.30 * np.sin(2.0 * np.pi * 540.0 * t)
        + 0.20 * np.sin(2.0 * np.pi * 1250.0 * t)
    )
    current_rms = float(np.sqrt(np.mean(raw ** 2)))
    target_rms = (10.0 ** (dbfs / 20.0)) * 32768.0
    scaled = np.clip(np.round(raw * (target_rms / max(current_rms, 1e-9))), -32767, 32767).astype("<i2")
    return scaled.tobytes()


async def _run_boundary_scenario(*, preroll_pcm: bytes, speech_pcm: bytes) -> dict:
    """Feed preroll -> mark_reply_boundary -> post-boundary room hum -> spoken reply through TxBrowserSpeechSources."""
    from pipecat.frames.frames import (
        EndFrame,
        InputAudioRawFrame,
        VADUserStartedSpeakingFrame,
        VADUserStoppedSpeakingFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    from agent.voice.caller_source import VoiceSourceBank
    from agent.voice.core import SOURCE_OCCURRENCE
    from runner.calls import simulation_bank_options
    from tx_voice.vad import TxBrowserSpeechSources

    opts = simulation_bank_options({"id": "room-noise-check", "subject": "C018", "calling_from": "registered"})
    bank = VoiceSourceBank(**opts)
    try:
        sources = TxBrowserSpeechSources(bank.register_voice_occurrence)
        pushed: list = []

        async def _capture(frame, direction=FrameDirection.DOWNSTREAM):
            pushed.append(frame)

        sources.push_frame = _capture
        frame_samples = INPUT_RATE * 20 // 1000  # 20 ms chunks
        frame_bytes = frame_samples * 2

        for offset in range(0, len(preroll_pcm), frame_bytes):
            chunk = preroll_pcm[offset : offset + frame_bytes]
            if len(chunk) == frame_bytes:
                await sources.process_frame(
                    InputAudioRawFrame(audio=chunk, sample_rate=INPUT_RATE, num_channels=1),
                    FrameDirection.DOWNSTREAM,
                )

        sources.mark_reply_boundary()

        lead_frames = 4  # 80 ms of voiced onset before VAD confirmation
        for idx in range(lead_frames):
            chunk = speech_pcm[idx * frame_bytes : (idx + 1) * frame_bytes]
            await sources.process_frame(
                InputAudioRawFrame(audio=chunk, sample_rate=INPUT_RATE, num_channels=1),
                FrameDirection.DOWNSTREAM,
            )
        await sources.process_frame(VADUserStartedSpeakingFrame(start_secs=0.30), FrameDirection.DOWNSTREAM)
        for offset in range(lead_frames * frame_bytes, len(speech_pcm), frame_bytes):
            chunk = speech_pcm[offset : offset + frame_bytes]
            if len(chunk) == frame_bytes:
                await sources.process_frame(
                    InputAudioRawFrame(audio=chunk, sample_rate=INPUT_RATE, num_channels=1),
                    FrameDirection.DOWNSTREAM,
                )
        await sources.process_frame(VADUserStoppedSpeakingFrame(stop_secs=0.70), FrameDirection.DOWNSTREAM)
        await sources.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)

        tagged_audio = [
            f.metadata.get(SOURCE_OCCURRENCE)
            for f in pushed
            if isinstance(f, InputAudioRawFrame) and f.metadata.get(SOURCE_OCCURRENCE) is not None
        ]
        occurrence = tagged_audio[-1] if tagged_audio else None
        with bank.bind_voice_caller(1, occurrence):
            caller_ev = bank.on_caller("Yes, I confirm.", trusted=True, spoken=True)
        return {
            "source_occurrence": occurrence,
            "tagged_audio_frames": len(tagged_audio),
            "trusted": caller_ev["trusted"],
            "intent": caller_ev["intent"],
        }
    finally:
        bank.close()


def run_room_noise_check() -> dict:
    """Offline proof that -45 dBFS room hum preserves trusted confirmation while pre-readback speech fails closed."""
    import numpy as np
    import webrtcvad

    from tx_voice.adapters.bank_v2 import AgentV2
    from tx_voice.vad import is_quiet_boundary_audio

    hum = _room_hum_pcm(0.32, dbfs=-45.0)
    speech = _speech_burst_pcm(0.32, dbfs=-18.0)
    hum_samples = np.frombuffer(hum, dtype="<i2").astype(np.float64)
    measured_dbfs = round(20.0 * math.log10(max(float(np.sqrt(np.mean(hum_samples ** 2))) / 32768.0, 1e-12)), 2)

    quiet_with_vad = is_quiet_boundary_audio(hum, sample_rate=INPUT_RATE, vad=webrtcvad.Vad(3))
    quiet_without_vad = is_quiet_boundary_audio(hum, sample_rate=INPUT_RATE, vad=None)

    room_hum_result = asyncio.run(_run_boundary_scenario(preroll_pcm=hum, speech_pcm=speech))
    crossed_speech_result = asyncio.run(_run_boundary_scenario(preroll_pcm=speech, speech_pcm=speech))

    passed = (
        quiet_with_vad is True
        and quiet_without_vad is False
        and room_hum_result["source_occurrence"] == 1
        and room_hum_result["trusted"] is True
        and room_hum_result["intent"] == "affirmative"
        and crossed_speech_result["source_occurrence"] is None
        and crossed_speech_result["trusted"] is False
    )
    return {
        "check": "room_noise_boundary_check",
        "agent_version": AgentV2.version,
        "noise_fixture_kind": "synthetic_50hz_mains_hum_tone",
        "noise_fixture_note": "Offline deterministic -45 dBFS 50 Hz sine wave (simulated room hum; not live ambient room audio).",
        "room_hum_dbfs": measured_dbfs,
        "quiet_with_vad": quiet_with_vad,
        "quiet_without_vad_legacy_bug": quiet_without_vad,
        "room_hum_confirmation": room_hum_result,
        "crossed_speech_negative_control": crossed_speech_result,
        "passed": passed,
    }


def _active_owner_windows(root: Path = ROOT) -> list[dict]:
    """Read-only lookup of open/ready owner speech windows that block non-wave live calls."""
    db_path = root / "results" / ".spend.sqlite"
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT id, batch, lane, state FROM owner_windows WHERE state IN ('open', 'ready') ORDER BY rowid"
            ).fetchall()
            return [{"window": r[0], "batch": r[1], "lane": r[2], "state": r[3]} for r in rows]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _live_preflight_status(root: Path = ROOT) -> dict:
    """Inspect whether live demo calls can run cleanly under the local spend state."""
    limits_configured = (root / "results" / "local" / "limits.json").is_file()
    active_windows = _active_owner_windows(root) if limits_configured else []
    blocking_reason = None
    if active_windows:
        ids = ", ".join(f"{w['window']} ({w['lane']}, state={w['state']})" for w in active_windows)
        first_id = active_windows[0]["window"]
        blocking_reason = (
            f"Active isolated measured speech wave(s) {ids} block non-wave live demo reservations. "
            f"Run `.\\.venv\\Scripts\\python.exe -B -m runner.v2_eval heldout --settle-wave {first_id}` "
            f"(or `runner.waves status {first_id}` then `close` / `retain --owner-authorized`), "
            f"or run offline mode with `.\\run.cmd demo-v2` (default `--fake`)."
        )
    return {
        "limits_configured": limits_configured,
        "active_owner_windows": active_windows,
        "live_ready": not active_windows,
        "blocking_reason": blocking_reason,
    }


def _port_free(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind((LOOPBACK, port))
            return True
        except OSError:
            return False


def run_dry_run(args: argparse.Namespace) -> dict:
    """Offline configuration & loopback check with zero API spend."""
    from tx_voice.adapters.bank_v2 import AgentV2
    from tx_voice.config import TxVoiceConfig
    from tx_voice.webrtc_session import TxVoiceServer, _v2_code_sha256

    tx_cfg = TxVoiceConfig()
    server = TxVoiceServer(
        port=args.port,
        frontend_port=args.frontend_port,
        live=False,
        model_id=args.model,
        reasoning_effort=args.reasoning_effort,
        provider_api=args.provider_api,
        subject=args.subject,
        agent_type=AgentV2,
        tx_config=tx_cfg,
    )
    preflight = _live_preflight_status(ROOT)
    page_url = demo_page_url(args.frontend_port, fake=args.fake, subject=args.subject)
    return {
        "check": "v2_live_demo_dry_run",
        "passed": True,
        "host": args.host,
        "backend_url": f"http://{args.host}:{args.port}",
        "page_url": page_url,
        "mode": "fake" if args.fake else "live",
        "caller_script": [] if args.fake else list(CALLER_SCRIPT_5_LINES),
        "mode_instructions": ("Local tones exercise transport. Open docs/listen.html to hear a recorded "
                              "transaction with its receipt." if args.fake else "Use the live caller script."),
        "agent_version": server.agent_type.version,
        "model_id": server.model_id,
        "provider_api": server.provider_api,
        "reasoning_effort": server.reasoning_effort,
        "subject": server.subject,
        "readback_number_gate": tx_cfg.readback_number_gate,
        "readback_audit_timeout_seconds": tx_cfg.readback_audit_timeout_seconds,
        "withdrawal_hold_seconds": tx_cfg.withdrawal_hold.total_wait_seconds,
        "tx_voice_code_sha256": _v2_code_sha256(),
        "backend_port_free": _port_free(args.port),
        "frontend_port_free": _port_free(args.frontend_port),
        "next_build_present": (ROOT / "web" / ".next" / "BUILD_ID").is_file(),
        "limits_configured": preflight["limits_configured"],
        "active_owner_windows": preflight["active_owner_windows"],
        "live_ready": preflight["live_ready"],
        "blocking_reason": preflight["blocking_reason"],
    }


def _demo_ledger(root: Path = ROOT):
    """Use project study ledger when limits.json is configured, else isolated .work demo ledger."""
    if (root / "results" / "local" / "limits.json").is_file():
        from runner.__main__ import project_ledger

        return project_ledger(calibration=False)
    from runner.budget import Ledger, USD

    return Ledger(
        root / ".work" / "demo-v2-ledger",
        llm_cap=2 * USD,
        openai_cap=2 * USD,
        dg_cap=5 * USD,
        dg_source_cap=5 * USD,
    )


def _prewarm_whisper(tx_cfg) -> None:
    """Best-effort pre-warm of local faster-whisper base model before live demo traffic."""
    if not tx_cfg.readback_number_gate:
        return
    try:
        from tx_voice.readback_gate import ReadbackNumberGate

        gate = ReadbackNumberGate(model_name=tx_cfg.whisper_model, fallback_model=None)
        gate.audit_pcm_sync("Prewarm check INR 1.00.", b"\x00" * 9600, 16_000)
    except Exception:
        pass


def serve_backend(args: argparse.Namespace) -> None:
    """Start the loopback TxVoiceServer (v2.1) backend."""
    if args.host != LOOPBACK:
        raise ValueError("Demo server must bind strictly to loopback 127.0.0.1")
    from aiohttp import web

    from tx_voice.adapters.bank_v2 import AgentV2
    from tx_voice.config import TxVoiceConfig
    from tx_voice.webrtc_session import TxVoiceServer

    openai_key = deepgram_key = ledger = readback_decision = None
    live = not args.fake
    tx_cfg = TxVoiceConfig()
    if live:
        preflight = _live_preflight_status(ROOT)
        if preflight["blocking_reason"]:
            raise RuntimeError(preflight["blocking_reason"])
        from runner.__main__ import key_from_local
        from runner.calibration import recorded_decision

        readback_decision = recorded_decision(ROOT)
        openai_key = key_from_local("OPENAI_API_KEY")
        deepgram_key = key_from_local("DEEPGRAM_API_KEY")
        ledger = _demo_ledger(ROOT)
        _prewarm_whisper(tx_cfg)
    server = TxVoiceServer(
        port=args.port,
        frontend_port=args.frontend_port,
        live=live,
        openai_key=openai_key,
        deepgram_key=deepgram_key,
        model_id=args.model,
        reasoning_effort=args.reasoning_effort,
        provider_api=args.provider_api,
        subject=args.subject,
        ledger=ledger,
        agent_type=AgentV2,
        readback_decision=readback_decision,
        tx_config=tx_cfg,
    )
    web.run_app(server.app(), host=LOOPBACK, port=args.port, access_log=None)


def launch_demo(args: argparse.Namespace) -> int:
    """Launch loopback TxVoiceServer (v2.1) + Next.js call page with clean subprocess lifecycle."""
    if args.host != LOOPBACK:
        raise ValueError("Demo launcher must bind strictly to loopback 127.0.0.1")
    if not args.fake:
        preflight = _live_preflight_status(ROOT)
        if preflight["blocking_reason"]:
            print(preflight["blocking_reason"], file=sys.stderr, flush=True)
            return 2

    from tools.launch import bootstrap, ensure_port_free, stop, wait_for

    python, env = bootstrap(web=True, voice=True, reports=False)
    ensure_port_free(args.port)
    ensure_port_free(args.frontend_port)
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("Node is required for the local call page")
    flags = {} if os.name == "nt" else {"start_new_session": True}
    backend_cmd = [
        python,
        "-B",
        "-m",
        "tools.v2_live_demo",
        "--serve-backend",
        "--host",
        LOOPBACK,
        "--port",
        str(args.port),
        "--frontend-port",
        str(args.frontend_port),
        "--subject",
        args.subject,
        "--model",
        args.model,
        "--reasoning-effort",
        args.reasoning_effort,
        "--provider-api",
        args.provider_api,
    ]
    if args.fake:
        backend_cmd.append("--fake")
    expected_mode = "fake" if args.fake else "live"
    children: list[subprocess.Popen] = []
    interrupted = False
    try:
        children.append(subprocess.Popen(backend_cmd, cwd=ROOT, env=env, **flags))
        info = json.loads(wait_for(f"http://{LOOPBACK}:{args.port}/health", children[-1], timeout=120))
        if info.get("mode") != expected_mode:
            raise RuntimeError(f"TxVoiceServer started in unexpected mode: {info.get('mode')!r}")
        fe_env = {**env, "VOICE_BACKEND_PORT": str(args.port)}
        frontend_cmd = [
            node,
            str(ROOT / "web/node_modules/next/dist/bin/next"),
            "start",
            "--hostname",
            LOOPBACK,
            "--port",
            str(args.frontend_port),
        ]
        children.append(subprocess.Popen(frontend_cmd, cwd=ROOT / "web", env=fe_env, **flags))
        page_url = demo_page_url(args.frontend_port, fake=args.fake, subject=args.subject)
        wait_for(page_url, children[-1], timeout=120)
        print(
            f"tx_voice {AGENT_VERSION} ({expected_mode}) ready at {page_url} "
            f"(backend http://{LOOPBACK}:{args.port}, subject={args.subject}). Press Ctrl+C to stop.",
            flush=True,
        )
        if args.fake:
            print("This transport rehearsal uses local tones. A tone cannot verify spoken terms. "
                  "Open docs/listen.html for the recorded transaction and its receipt.", flush=True)
        else:
            print("Live caller script", flush=True)
            for line in CALLER_SCRIPT_5_LINES:
                print(f"  {line}", flush=True)
        if not args.no_browser:
            webbrowser.open(page_url)
        while all(child.poll() is None for child in children):
            time.sleep(0.5)
        raise RuntimeError("A local demo service exited unexpectedly")
    except KeyboardInterrupt:
        interrupted = True
        return 0
    finally:
        if interrupted and children:
            # Give the backend up to 5s to flush aiohttp shutdown settlement/traces before force-kill.
            try:
                children[0].wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for child in reversed(children):
            stop(child)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0].casefold() == "demo-v2":
        args_list = args_list[1:]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=LOOPBACK, help="Loopback bind host (127.0.0.1 only)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Backend WebRTC/HTTP port (default 8765)")
    parser.add_argument("--frontend-port", type=int, default=3000, help="Next.js UI port (default 3000)")
    parser.add_argument("--subject", default="C018", help="Synthetic bank account (C001..C050, default C018)")
    parser.add_argument("--model", default=DUPLEX_MODEL, help=f"Live LLM model (default {DUPLEX_MODEL})")
    parser.add_argument("--reasoning-effort", default="none", help="Reasoning effort (default none)")
    parser.add_argument("--provider-api", choices=("responses", "chat_completions"), default="responses")
    parser.add_argument("--agent-version", default=AGENT_VERSION, choices=(AGENT_VERSION,))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Explicitly launch live microphone demo (spends OpenAI + Deepgram)")
    mode.add_argument("--fake", action="store_true", help="Launch offline fixture mode with zero API spend (default)")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab")
    parser.add_argument("--print-script", action="store_true", help="Print the 5-line end-to-end caller script and exit")
    parser.add_argument("--room-noise-check", action="store_true", help="Run offline -45 dBFS room-hum boundary proof")
    parser.add_argument("--dry-run", "--check", dest="dry_run", action="store_true", help="Validate wiring offline")
    parser.add_argument("--serve-backend", action="store_true", help=argparse.SUPPRESS)
    parsed = parser.parse_args(args_list)
    parsed.fake = not parsed.live
    if parsed.host != LOOPBACK:
        parser.error("Only loopback host 127.0.0.1 is permitted")
    if not (1 <= parsed.port <= 65535 and 1 <= parsed.frontend_port <= 65535):
        parser.error("Port numbers must be in 1..65535")
    if re.fullmatch(r"C0(?:0[1-9]|[1-4][0-9]|50)", parsed.subject) is None:
        parser.error("Choose a synthetic subject from C001 through C050")
    return parsed


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.print_script:
        print("Live microphone script\n" + "\n".join(CALLER_SCRIPT_5_LINES))
        return 0
    if args.room_noise_check:
        from loguru import logger

        logger.disable("pipecat")
        report = run_room_noise_check()
        print(json.dumps(report, indent=2))
        return 0 if report["passed"] else 1
    if args.dry_run:
        from loguru import logger

        logger.disable("pipecat")
        report = run_dry_run(args)
        print(json.dumps(report, indent=2))
        return 0 if report["passed"] else 1
    if args.serve_backend:
        serve_backend(args)
        return 0
    return launch_demo(args)


if __name__ == "__main__":
    raise SystemExit(main())
