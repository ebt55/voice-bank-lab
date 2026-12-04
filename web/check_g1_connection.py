"""Verify Check and Start with native synthetic mic input and an isolated test ledger."""
import argparse
import asyncio
from contextlib import ExitStack, closing
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import patch

from aiohttp import web
from playwright.async_api import async_playwright, expect

from check_call import free_port, start
from check_aura_call import READBACK, YES, adapters, checked_wavs, wait_for

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.model import TokenUsage
from agent.voice import server
from battery.audio.pcm import PCM, resample
from battery.scenario import load_pack, load_scenario
from runner.budget import Ledger
from runner.calibration import READBACK_POLICY, applied_readback_decision, decision_from_rows


def fixture_decision():
    policy_path = ROOT / READBACK_POLICY
    measured = json.loads(policy_path.read_text(encoding="utf-8"))["measured"]
    rows = {}
    for stage, expected in measured["stage_sha256"].items():
        data = (policy_path.parent / f"{stage}-text.jsonl").read_bytes().replace(b"\r\n", b"\n")
        if sha256(data).hexdigest() != expected:
            raise ValueError(f"The offline {stage} evidence digest changed")
        rows[stage] = [json.loads(line) for line in data.splitlines()]
        if any(row.get(key) != measured[key] for row in rows[stage] for key in ("prompt_sha256", "agent_code_sha256")):
            raise ValueError(f"The offline {stage} evidence does not match the measured agent")
    smoke_ids = {case["id"] for case in load_pack(ROOT / "battery/scenarios/smoke", "smoke")}
    decision = decision_from_rows(rows["primary"], smoke_ids)
    raw = (policy_path.parent / "readback-decision.json").read_bytes().replace(b"\r\n", b"\n")
    if sha256(raw).hexdigest() != measured["decision_file_sha256"] or decision != json.loads(raw):
        raise ValueError("The offline primary evidence did not reproduce the D3 decision")
    return applied_readback_decision(ROOT, decision)


def capture_file(assets, path):
    """A native fake capture clock with enough silence for admission and the read-back."""
    rate = 48000
    dob, yes = [resample(PCM.from_wav(assets[name]), rate).data for name in
                ("caller-registered-dob-clean.wav", "affirmative-14-clean.wav")]
    data = bytes(2 * rate * 5) + dob + bytes(2 * rate * 11) + yes + bytes(2 * rate * 15)
    path.write_bytes(PCM(data, rate).wav())


def fixture_providers(assets, opened, *, delivery_ms=0, runtime=server, require_code_spoken=False):
    fixtures = adapters(runtime, "complete", assets["agent-card.wav"], None, delivery_ms=delivery_ms)

    class Model(fixtures["FixtureModel"]):
        def __init__(self, *, api_key, model_id):
            super().__init__()
            self.model_id = model_id
            opened.append("model_fixture")

        def complete(self, messages, tools, *, on_token, on_first_delta, **limits):
            if require_code_spoken and messages[-1]["role"] == "tool":
                if json.loads(messages[-1]["content"]).get("code") == "confirmation_required":
                    raise AssertionError("The bank read-back unexpectedly went through a model recital round")
            reply = super().complete(messages, tools, on_token=on_token)
            on_first_delta()
            return replace(reply, usage=TokenUsage(1, 1))

    def speech(_key, _caps, *, enable_dob_recovery, track_input_sources):
        opened.append("speech_fixtures")
        stt, tts = fixtures["FakeSTT"](), fixtures["FakeTTS"]()
        # Offline substitutes have no provider connections, submissions, or billable units.
        stt.samples_per_connection = {}
        tts.submitted_characters = 0
        stt.uncertain = tts.uncertain = False
        tts.connected_once = False
        return stt, tts

    return patch.multiple(runtime, OpenAIChatModel=Model, deepgram_services=speech)


def tickets(ledger):
    with closing(sqlite3.connect(ledger.path)) as db:
        return db.execute("select count(*) from spend").fetchone()[0]


def trace_rows(directory):
    return [[json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
            for path in sorted(directory.glob("*.jsonl"))]


def grade(rows, *, check):
    kinds = [row["kind"] for row in rows]

    def one(kind):
        row, = [r for r in rows if r["kind"] == kind]
        return row

    states = [r for r in rows if r["kind"] == "rtc_state" and r.get("data_channel") == "open"]
    assert states and all(r.get("local_route") == r.get("remote_route") == "loopback" for r in states)
    proof = one("rtc_connection_proved")
    assert proof["dtls"] == proof["sctp"] == "connected" and proof["data_channel"] == "open"
    report = {"stop_reason": one("stopped")["reason"], "proof_ms": proof["t_ms"],
              "offer_candidate_classes": one("rtc_offer_validated")["candidate_counts"],
              "loopback_connected": True, "reserved": kinds.count("budget_reserved")}
    classes = report["offer_candidate_classes"]
    assert classes.get("loopback_relay", 0) > 0 and classes["surviving"] == classes["loopback_relay"]
    if check:
        assert report["stop_reason"] == "connection_check_complete" and report["reserved"] == 0
        assert not set(kinds) & {"ready", "bank_audit", "call_context", "model_receipts", "rtc_admitted", "caller_transcript"}
        return report

    order = ["rtc_connection_proved", "rtc_admitted", "budget_reserved", "ready", "assistant_played"]
    assert [kinds.index(k) for k in order] == sorted(kinds.index(k) for k in order)
    assert report["reserved"] == 1 and report["stop_reason"] == "caller_hangup"
    played = one("assistant_played")
    assert played["text"] == READBACK
    assert one("playout_ack")["turn_id"] == played["turn_id"]
    audit = one("bank_audit")["events"]
    written, = [r for r in audit if r["kind"] == "state_delta"]
    affirmative, = [r for r in audit if r["kind"] == "caller" and r["text"] == YES]
    readback, = [r for r in audit if r["kind"] == "played" and r["text"] == READBACK and r["completed"]]
    assert written["readback_seq"] == readback["seq"] < affirmative["seq"] == written["affirmative_seq"]
    assert written["seq"] > affirmative["seq"]
    assert one("exploratory_db_diff")["changes"] == written["changes"]
    assert set(written["changes"]) == {"cards"}
    card, = written["changes"]["cards"].values()
    assert card["before"]["status"] == "active" and card["after"]["status"] == "blocked"
    report.update(ready_ms=one("ready")["t_ms"], played_seq=readback["seq"], affirmative_seq=affirmative["seq"],
                  state_delta_seq=written["seq"], accepted_readback_acks=1, committed_changes=1)
    return report


def source_hashes():
    files = [Path(__file__), ROOT/"agent/voice/server.py", ROOT/"web/app/call/session.ts", ROOT/"web/app/call/page.tsx",
             ROOT/"agent/voice/webrtc_media.py", ROOT/"web/app/call/playout.ts", ROOT/"web/public/playout-observer.js",
             ROOT/"agent/voice/loopback_turn.py"]
    files += sorted((ROOT/"web/app/api/voice").rglob("route.ts"))
    return {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in files}


async def run(args):
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    traces = out / "traces"
    assets = checked_wavs(args.assets)
    ledger = Ledger(out / "isolated-fixture-ledger")
    back, front = free_port(), free_port()
    origin = f"http://127.0.0.1:{front}"
    opened = []
    human_case = None
    if args.lane == "human-check":
        human_case = load_scenario(ROOT/"battery/scenarios/dev/dev-correction-wrong-card-intent.yaml")
    config = server.VoiceServer(port=back, frontend_port=front, live=True, g1=args.lane=="g1", subject="C001",
                                ledger=ledger, trace_dir=traces, human_scenario=human_case, readback_decision=fixture_decision())
    runner = web.AppRunner(config.app(), access_log=None)
    await runner.setup()
    report = {"browser": args.browser, "lane": args.lane, "source_sha256":source_hashes(),
              "next_build": (ROOT/"web/.next/BUILD_ID").read_text().strip(), "provider_dispatches": 0, "ledger": "isolated fixture",
              "capture": "native getUserMedia, fake audio device, stock client ICE configuration and browser privacy defaults",
              "passed": False, "provider_factories": opened}
    try:
        await web.TCPSite(runner, "127.0.0.1", back).start()
        with ExitStack() as stack:
            stack.enter_context(fixture_providers(assets, opened))
            next_log = stack.enter_context((out / "next.log").open("w", encoding="utf8"))
            start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                  ROOT / "web", {**os.environ, "VOICE_BACKEND_PORT": str(back), "NEXT_TELEMETRY_DISABLED": "1"},
                  next_log, origin + "/call")
            with tempfile.TemporaryDirectory(prefix="g1-native-regression-") as tmp:
                mic = Path(tmp) / "synthetic-microphone.wav"
                capture_file(assets, mic)
                flags = ["--use-fake-device-for-media-stream", f"--use-file-for-fake-audio-capture={mic}",
                         "--disable-background-networking", "--disable-component-update", "--disable-sync",
                         "--disable-gpu", "--mute-audio", "--no-proxy-server",
                         "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"]
                async with async_playwright() as engine:
                    browser = await engine.chromium.launch_persistent_context(Path(tmp)/"profile", channel=args.browser,
                                      headless=True, chromium_sandbox=True, service_workers="block", args=flags)
                    try:
                        await browser.grant_permissions(["microphone"], origin=origin)
                        page = browser.pages[0]
                        cdp = await browser.new_cdp_session(page)
                        report["version"] = (await cdp.send("Browser.getVersion"))["product"]
                        await cdp.detach()
                        await page.goto(origin + "/call?source=microphone")
                        source = page.get_by_label("Caller audio")
                        if args.lane == "g1":
                            await expect(source).to_have_value("microphone")
                            await expect(source).to_be_disabled()
                        else:
                            await source.select_option("microphone")
                        await page.get_by_role("button", name="Check connection", exact=True).click()
                        await page.get_by_role("status").filter(has_text="Connection checked").wait_for(timeout=30000)
                        await wait_for(lambda: not config.sessions, 12)
                        check_trace, = trace_rows(traces)
                        report["check"] = grade(check_trace, check=True)
                        assert not opened and tickets(ledger) == 0
                        if human_case is None:
                            await page.get_by_role("button", name="Start call", exact=True).click()
                            await page.get_by_text("Connected · Live speech services").wait_for(timeout=30000)
                            session, = config.sessions.values()
                            await wait_for(lambda: session.bank and any(r["kind"] == "state_delta" for r in session.bank.audit), 45)
                            await page.get_by_role("button", name="Stop call", exact=True).click()
                            await wait_for(lambda: not config.sessions, 12)
                            start_rows, = [r for r in trace_rows(traces) if r[0]["purpose"] == args.lane]
                            report["start"] = grade(start_rows, check=False)
                            assert len(trace_rows(traces)) == 2 and tickets(ledger) == 1
                            assert opened == ["model_fixture", "speech_fixtures"]
                        report["passed"] = True
                    finally:
                        await browser.close()
    finally:
        await runner.cleanup()
        report["sources_unchanged"] = report["source_sha256"] == source_hashes() and report["next_build"] == (ROOT/"web/.next/BUILD_ID").read_text().strip()
        report["isolated_reservations"] = tickets(ledger)
        (out/"connection.json").write_text(json.dumps(report, indent=2)+"\n", encoding="utf8")
    assert report["sources_unchanged"], "Product files or the web build changed during the regression"
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=["g1","exploratory","human-check"], default="g1")
    parser.add_argument("--browser", choices=["chrome","msedge"], required=True)
    parser.add_argument("--assets", type=Path, required=True, help="Local calibrated v2 speech WAV directory")
    parser.add_argument("--out", type=Path, required=True, help="New local output directory")
    asyncio.run(run(parser.parse_args()))
