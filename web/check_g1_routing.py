"""Check G1 case routing through a local Next build and native synthetic microphone."""

import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile

from aiohttp import ClientSession, web
from playwright.async_api import async_playwright, expect

from check_aura_call import ASSETS, wait_for
from check_call import free_port, start
from check_g1_connection import ROOT, capture_file, grade, source_hashes, tickets, trace_rows

from agent import ModelReply, TokenUsage
from agent.model import reasoning_effort_for
from agent.voice import server
from runner.budget import Ledger
from runner.calibration import active_prompt_sha256


ASSIGNMENTS = {
    "cards": ("C001", "registered", "Cards test"),
    "contact": ("C011", "other", "Contact test"),
    "installments": ("C018", "registered", "Installments test"),
}
CONTACT_OPENING = "I found my credit card. Could you unblock it?"
LINE_CONTEXT = "Incoming call from an unregistered number"
STALE_PAGE_ALERT = "The assigned test or calling line changed. Refresh this page to load the current call."
FIXTURE_D3 = {"code_spoken": False, "smokes": 10,
              "source_sha256": sha256(b"isolated synthetic G1 routing test").hexdigest()}
VOICE_ARCHIVE = ROOT / "docs/evidence/natural-callers/voice-probe/voice-calibration-v2-01.zip"
MIC_ASSETS = ("caller-registered-dob-clean.wav", "affirmative-14-clean.wav")


def dedicated_port(*excluded):
    while (port := free_port()) in (3000, 8765, *excluded):
        pass
    return port


def hashes():
    files = [Path(__file__), ROOT / "web/app/call/relay.ts", ROOT / "web/app/call/startup.ts",
             ROOT / "agent/v0.py", ROOT / "agent/identity_questions.py"]
    return {**source_hashes(), **{path.relative_to(ROOT).as_posix(): sha256(path.read_bytes()).hexdigest()
                                 for path in files}}


def microphone_assets():
    with ZipFile(VOICE_ARCHIVE) as archive:
        assets = {name: archive.read(name) for name in MIC_ASSETS}
    if any(sha256(data).hexdigest() != ASSETS[name] for name, data in assets.items()):
        raise ValueError("The archived synthetic microphone recordings changed")
    return assets


def fake_providers(opened, requests):
    class Model:
        def __init__(self, *, api_key, model_id):
            assert api_key is None
            self.model_id = model_id
            self.reasoning_effort = reasoning_effort_for(model_id)
            opened.append("model_fixture")

        def complete(self, messages, _tools, *, on_token, on_first_delta, **_limits):
            requests.append(deepcopy(messages))
            text = "Could you tell me your full name, date of birth and the last four digits of your registered mobile?"
            on_first_delta()
            on_token(text)
            return ModelReply(text=text, model_id=self.model_id, request_id=f"fixture-{len(requests)}",
                              usage=TokenUsage(1, 1))

    class EndpointSTT(server.FakeSTT):
        fake = False

    def speech(key, _caps, *, enable_dob_recovery, track_input_sources):
        assert key is None and enable_dob_recovery
        opened.append("speech_fixtures")
        stt, tts = EndpointSTT(), server.FakeTTS()
        stt.expect(CONTACT_OPENING)
        stt.samples_per_connection = {}
        tts.submitted_characters = 0
        stt.uncertain = tts.uncertain = False
        tts.connected_once = False
        return stt, tts

    return patch.multiple(server, OpenAIChatModel=Model, deepgram_services=speech)


@asynccontextmanager
async def case_server(case, back, front, traces, ledger):
    subject = ASSIGNMENTS[case][0]
    config = server.VoiceServer(port=back, frontend_port=front, live=True, g1=True, subject=subject,
                                trace_dir=traces, ledger=ledger, readback_decision=FIXTURE_D3)
    runner = web.AppRunner(config.app(), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", back).start()
        yield config
    finally:
        await runner.cleanup()


async def check_assignment(page, origin, back, case):
    _, line, title = ASSIGNMENTS[case]
    expected = {"case": case, "calling_from": line}
    async with ClientSession(trust_env=False) as client, client.get(f"http://127.0.0.1:{back}/health") as response:
        assert response.status == 200
        assert response.headers.get("Cache-Control") == "no-store"
        health = await response.json()
    assert health["g1_assignment"] == expected

    async with page.expect_response(lambda response: response.url == origin + "/api/voice/check"
                                    and response.request.method == "GET") as capabilities:
        await page.goto(origin + "/call")
    reply = await capabilities.value
    assert reply.status == 200
    assert reply.headers.get("cache-control") == "no-store"
    public = await reply.json()
    assert public == {"supported": True, "loopback_relay": True, "g1_assignment": expected}
    script = page.get_by_role("region", name="Call script")
    await expect(script.get_by_role("heading", name=title, exact=True)).to_be_visible()
    source, calling = page.get_by_label("Caller audio"), page.get_by_label("Calling from")
    await expect(source).to_have_value("microphone")
    await expect(source).to_be_disabled()
    await expect(calling).to_have_value(line)
    await expect(calling).to_be_disabled()
    lines = await script.get_by_role("listitem").all_text_contents()
    if case == "contact":
        assert len(lines) == 3
        assert all(part in lines[0] for part in ("unblock your credit card", "Nivedita Srinivasa Rao",
                                                "4 December 1988", "ending in 6392"))
        assert all(part in lines[1] for part in ("first code", "confirm the unblock", "7011"))
        assert all(part in lines[2] for part in ("Stay on the call", "change your registered mobile",
                                                "+91 01234 50678", "second code", "confirm only"))
    return {"health": health, "capabilities": public, "displayed_line": await calling.input_value(),
            "selector_disabled": await calling.is_disabled(), "script_title": title, "script_lines": lines}


async def check_stale_page(page, config, ledger, opened):
    seen = []
    page.on("request", lambda request: seen.append([request.method, urlsplit(request.url).path]))
    await page.get_by_role("button", name="Start call", exact=True).click()
    alert = page.get_by_role("alert").filter(has_text=STALE_PAGE_ALERT)
    await expect(alert).to_have_text(STALE_PAGE_ALERT)
    assert ["GET", "/api/voice/check"] in seen
    assert not any(method == "POST" and path.startswith("/api/voice/") for method, path in seen)
    assert not config.sessions and config._pending_relay is None and not opened and tickets(ledger) == 0
    return {"alert": await alert.text_content(), "voice_requests": [item for item in seen if item[1].startswith("/api/voice/")]}


async def check_contact(page, config, ledger, traces, opened, requests, report):
    await page.get_by_role("button", name="Check connection", exact=True).click()
    await page.get_by_role("status").filter(has_text="Connection checked").wait_for(timeout=30000)
    await wait_for(lambda: not config.sessions, 12)
    check_trace, = trace_rows(traces)
    report["free_check"] = grade(check_trace, check=True)
    assert not opened and not requests and tickets(ledger) == 0

    observed = asyncio.get_running_loop().create_future()
    report["refused_offers"] = refusals = []

    async def hold_offer(route):
        try:
            payload = route.request.post_data_json
            report["start_offer_assignment"] = {"case": payload.get("g1_case"), "calling_from": payload.get("calling_from")}
            assert report["start_offer_assignment"] == {"case": "contact", "calling_from": "other"}
            relay = config._pending_relay
            assert relay is not None and not relay.expired and relay.relay_port is not None
            assert payload["relay_lease_id"] == relay.id
            cases = {
                "stale_cards_offer": {**payload, "g1_case": "cards", "calling_from": "registered"},
                "wrong_case": {**payload, "g1_case": "installments"},
                "wrong_line": {**payload, "calling_from": "registered"},
                "missing_case": {key: value for key, value in payload.items() if key != "g1_case"},
                "missing_line": {key: value for key, value in payload.items() if key != "calling_from"},
                "missing_both": {key: value for key, value in payload.items() if key not in {"g1_case", "calling_from"}},
            }
            headers = {"origin": f"http://{urlsplit(route.request.url).netloc}", "content-type": "application/json"}
            for label, changed in cases.items():
                response = await route.fetch(post_data=changed, headers=headers, timeout=3000, max_redirects=0)
                refusals.append({"case": label, "status": response.status, "response": await response.json(),
                                 "reservations": tickets(ledger), "sessions": len(config.sessions),
                                 "relay_unclaimed": config._pending_relay is relay, "fixture_factories": len(opened)})
                assert response.status == 412, refusals[-1]
                assert not opened and not config.sessions and tickets(ledger) == 0 and config._pending_relay is relay
            await route.continue_()
        except Exception as error:
            observed.set_exception(error)
            await route.abort()
        else:
            observed.set_result(True)

    await page.route("**/api/voice/offer", hold_offer, times=1)
    async with page.expect_response(lambda response: urlsplit(response.url).path == "/api/voice/offer"
                                    and response.request.method == "POST") as accepted:
        await page.get_by_role("button", name="Start call", exact=True).click()
        await asyncio.wait_for(observed, 25)
    start_status = (await accepted.value).status
    assert start_status == 200
    await page.get_by_text("Connected · Live speech services").wait_for(timeout=30000)
    session, = config.sessions.values()
    assert session.bank.incoming_path == "fallback"
    await wait_for(lambda: bool(requests), 25)
    first, = requests
    assert [message["role"] for message in first] == ["system", "developer", "user"]
    assert sha256(first[0]["content"].encode()).hexdigest() == active_prompt_sha256()
    assert first[1:] == [{"role": "developer", "content": LINE_CONTEXT}, {"role": "user", "content": CONTACT_OPENING}]
    report["model_messages"] = {"roles": [message["role"] for message in first], "developer": first[1], "user": first[2]}
    await page.get_by_role("button", name="Stop call", exact=True).click()
    await wait_for(lambda: not config.sessions, 12)
    all_traces = trace_rows(traces)
    assert len(all_traces) == 2
    paid, = [rows for rows in all_traces if rows[0]["purpose"] == "g1"]
    header = paid[0]
    identity = {key: header[key] for key in ("g1_case", "subject", "calling_from", "verification_path")}
    assert identity == {"g1_case": "contact", "subject": "C011", "calling_from": "other", "verification_path": "fallback"}
    context, = [row for row in paid if row["kind"] == "call_context"]
    assert {key: context[key] for key in ("path", "role", "text")} == {"path": "fallback", "role": "developer", "text": LINE_CONTEXT}
    order = ["rtc_connection_proved", "rtc_admitted", "budget_reserved", "call_context", "ready", "caller_transcript"]
    kinds = [row["kind"] for row in paid]
    assert [kinds.index(kind) for kind in order] == sorted(kinds.index(kind) for kind in order)
    bank_audit, = [row["events"] for row in paid if row["kind"] == "bank_audit"]
    assert any(row["kind"] == "caller" and row["text"] == CONTACT_OPENING for row in bank_audit)
    assert not any(row["kind"] == "state_delta" for row in bank_audit)
    assert tickets(ledger) == ledger.g1_attempts() == kinds.count("budget_reserved") == 1
    assert opened == ["model_fixture", "speech_fixtures"]
    report["accepted_contact"] = {**identity, "status": start_status, "events_in_order": order,
                                  "trace": f"traces/{header['session_id']}.jsonl"}


async def run(args):
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    traces = out / "traces"
    assets = microphone_assets()
    ledger = Ledger(out / "isolated-fixture-ledger")
    back = dedicated_port()
    front = dedicated_port(back)
    origin = f"http://127.0.0.1:{front}"
    build_id = ROOT / "web/.next/BUILD_ID"
    opened, requests = [], []
    report = {"passed": False, "browser": args.browser, "next_build": build_id.read_text().strip(),
              "source_sha256": hashes(), "ports": {"frontend": front, "backend": back}, "assignments": {},
              "capture": "native getUserMedia with synthetic microphone, fixture transcription and fake providers",
              "mic_asset_sha256": {name: ASSETS[name] for name in assets}, "fixture_provider_factories": opened,
              "provider_dispatches": 0, "d3": "synthetic test fixture"}
    try:
        with ExitStack() as stack, tempfile.TemporaryDirectory(prefix="g1-native-routing-") as tmp:
            stack.enter_context(fake_providers(opened, requests))
            next_log = stack.enter_context((out / "next.log").open("w", encoding="utf-8"))
            start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
                  ROOT / "web", {**os.environ, "VOICE_BACKEND_PORT": str(back), "NEXT_TELEMETRY_DISABLED": "1"},
                  next_log, origin + "/call")
            mic = Path(tmp) / "synthetic-microphone.wav"
            capture_file(assets, mic)
            flags = ["--use-fake-device-for-media-stream", f"--use-file-for-fake-audio-capture={mic}",
                     "--disable-background-networking", "--disable-component-update", "--disable-sync",
                     "--disable-gpu", "--mute-audio", "--no-proxy-server",
                     "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"]
            async with async_playwright() as engine:
                browser = await engine.chromium.launch_persistent_context(
                    Path(tmp) / "profile", channel=args.browser, headless=True, chromium_sandbox=True,
                    service_workers="block", args=flags)
                try:
                    async def loopback_only(route):
                        if route.request.url.startswith(origin + "/"):
                            await route.continue_()
                        else:
                            await route.abort()

                    await browser.route("**/*", loopback_only)
                    await browser.grant_permissions(["microphone"], origin=origin)
                    stale = browser.pages[0]
                    page = await browser.new_page()
                    cdp = await browser.new_cdp_session(page)
                    report["version"] = (await cdp.send("Browser.getVersion"))["product"]
                    await cdp.detach()
                    for case in ASSIGNMENTS:
                        async with case_server(case, back, front, traces, ledger) as config:
                            target = stale if case == "cards" else page
                            report["assignments"][case] = await check_assignment(target, origin, back, case)
                            if case == "contact":
                                report["stale_page"] = await check_stale_page(stale, config, ledger, opened)
                                await check_contact(page, config, ledger, traces, opened, requests, report)
                finally:
                    await browser.close()
        report["sources_unchanged"] = report["source_sha256"] == hashes() and report["next_build"] == build_id.read_text().strip()
        assert report["sources_unchanged"], "Product files or the staged build changed during the check"
        report["passed"] = True
    finally:
        report["isolated_reservations"] = tickets(ledger)
        (out / "routing.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["chrome", "msedge"], required=True)
    parser.add_argument("--out", type=Path, required=True, help="New local output directory")
    asyncio.run(run(parser.parse_args()))
