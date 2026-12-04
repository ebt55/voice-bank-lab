"""Run or independently recheck four fixed synthetic calls on the local C018 microphone route."""
import argparse
import asyncio
import base64
from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

import numpy as np
import soundfile as sf
from aiohttp import web
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.voice import server
from runner.budget import Ledger
from tools.receipt_browser_speech import (ClipTranscriber, INPUT_RATE, JourneyModel, LocalTTS, SOURCE_TEXT,
                                         SUBJECT, TX, caller_sources)
from web.check_call import free_port, start


CASES = {"corrected": ["six", "change", "yes"], "ordinary": ["twelve", "yes"],
         "early_yes": ["twelve", "yes"], "clipped": ["twelve", "yes"]}
FRONT = ROOT / "web"
TOOLS = ROOT / "tools"
FLAGS = ["--disable-background-networking", "--disable-component-update", "--disable-sync", "--disable-gpu",
         "--mute-audio", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"]


def write_json(path, data):
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode())


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def product_hashes():
    paths = [p for folder in ("agent", "bank") for p in (ROOT / folder).glob("**/*.py")]
    paths.extend(ROOT / rel for rel in ("web/app/call/session.ts", "web/app/call/playout.ts",
                "web/public/playout-observer.js", "web/check_receipt_journey.py", "tools/receipt_browser_speech.py",
                "tools/receipt_browser_caller.js", "tools/receipt_browser_capture.js", "runner/calls.py", "bank/RULES.md"))
    return {p.relative_to(ROOT).as_posix(): digest(p) for p in sorted(paths)}


def only(rows, kind, **fields):
    selected = [r for r in rows if r["kind"] == kind and all(r.get(k) == v for k, v in fields.items())]
    if len(selected) != 1:
        raise AssertionError(f"Expected one {kind} {fields}, got {len(selected)}")
    return selected[0]


def require(condition, message):
    if not condition:
        raise AssertionError(message)


async def wait_event(session, kind, turn, seconds=60):
    deadline = asyncio.get_running_loop().time() + seconds
    while not any(r["kind"] == kind and r.get("turn_id") == turn for r in session.audit):
        if session.closed or asyncio.get_running_loop().time() > deadline:
            recent = [r["kind"] + str(r.get("reason") or "") for r in session.audit[-10:]]
            raise RuntimeError(f"Waiting for {kind}, turn {turn}: {recent}")
        await asyncio.sleep(.04)


def save_audio(path, samples, rate):
    sf.write(path, samples, rate, format="FLAC", subtype="PCM_16")
    decoded, check_rate = sf.read(path, dtype="int16")
    require(check_rate == rate and np.array_equal(samples, decoded), f"Lossless PCM verification failed in {path.name}")


def align_capture(observed, observation):
    """Index actual stereo callbacks on the shared clock; retain every measured sample."""
    first = observation["first_frame"]
    steps = observation["capture_clock_steps"]
    gaps, repeated = [], []
    offset = 0
    pos = 0
    while pos < len(steps):
        step = steps[pos]
        expected = first + step["observed_frame"] + offset
        require(expected == step["expected_frame"], "The recorder clock changed without a recorded boundary")
        delta = step["reported_frame"] - expected
        if delta < 0:
            # Chromium can reuse one 128-frame stamp for several consecutive callbacks.
            # Retain each measured quantum only when the very next stamp accounts for them all.
            require(delta == -128, "Unexpected backwards output clock")
            repeat_count = 0
            while pos < len(steps) and steps[pos]["reported_frame"] == expected - 128:
                duplicate = steps[pos]
                require(duplicate["expected_frame"] == expected and
                        duplicate["observed_frame"] == step["observed_frame"] + 128 * repeat_count,
                        "Unexpected backwards output clock")
                repeated.append(duplicate["observed_frame"])
                repeat_count += 1
                pos += 1
            require(pos < len(steps), "Unresolved backwards output clock at end of capture")
            following = steps[pos]
            require(following["expected_frame"] == expected and following["reported_frame"] == expected + 128 * repeat_count
                    and following["observed_frame"] == step["observed_frame"] + 128 * repeat_count,
                    "Unexpected backwards output clock")
            pos += 1
            continue
        require(delta > 0, "Stationary clock step")
        gaps.append({"start_frame": expected, "end_frame": step["reported_frame"]})
        offset += delta
        pos += 1
    require(observation["end_frame"] - first == len(observed) + offset, "Callback count and device clock disagree")
    output = np.zeros((len(observed) + offset, 2), dtype="<i2")
    clock, source = first, 0
    for gap in [*gaps, {"start_frame": observation["end_frame"], "end_frame": observation["end_frame"]}]:
        length = gap["start_frame"] - clock
        output[clock - first:clock - first + length] = observed[source:source + length]
        clock, source = gap["end_frame"], source + length
    observation.update(capture_gaps=gaps, repeated_quantum_observed_offsets=repeated)
    return output


async def save_browser(page, out):
    observation = await asyncio.wait_for(page.evaluate("receiptJourney.finish()"), 8)
    raw = bytearray()
    for first in range(0, observation["blocks"], 32):
        data = await page.evaluate("a => receiptJourney.readBlocks(...a)", [first, 32])
        raw.extend(base64.b64decode(data, validate=True))
    observed = np.frombuffer(raw, dtype="<i2").reshape(-1, 2)
    observation["observed_pcm_sha256"] = sha256(raw).hexdigest()
    try:
        samples = align_capture(observed, observation)
    except AssertionError:
        # Even an unexpected device clock must leave the actual recorded PCM inspectable.
        save_audio(out / "unmapped-stereo.flac", observed, observation["sample_rate"])
        write_json(out / "unmapped-browser.json", observation)
        raise
    observation["gap_encoding"] = ("Consecutive measured callbacks retain every sample; a repeated 128-frame timestamp "
                                   "followed by catch-up has no missing PCM. Only capture_gaps are zero-filled.")
    save_audio(out / "audio.flac", samples, observation["sample_rate"])
    write_json(out / "browser.json", observation)


async def record_case(browser_engine, case, browser_channel, sources, tmp, out, back, front):
    source_hashes = product_hashes()
    build = (FRONT / ".next/BUILD_ID").read_text().strip()
    tmp.mkdir()
    out.mkdir(parents=True, exist_ok=False)
    stt, tts = ClipTranscriber(sources), LocalTTS()
    ledger = Ledger(tmp / "fixture-ledger")
    voice = server.VoiceServer(port=back, frontend_port=front, live=True, g1=False, subject=SUBJECT,
                               agent_version="v1", readback_decision={"code_spoken": True}, ledger=ledger,
                               trace_dir=tmp / "trace")
    runner = web.AppRunner(voice.app(), access_log=None)
    await runner.setup()
    origin = f"http://127.0.0.1:{front}"
    started = datetime.now(UTC).isoformat()
    stages = []
    def speech(key, caps, *, enable_dob_recovery, track_input_sources=False):
        require(key is None, "Fixture must run without credentials")
        stages.append("offline_speech_factory")
        return stt, tts

    try:
        await web.TCPSite(runner, "127.0.0.1", back).start()
        with patch.multiple(server, OpenAIChatModel=JourneyModel, deepgram_services=speech):
            browser = await browser_engine.launch(channel=browser_channel, headless=True, chromium_sandbox=True, args=FLAGS)
            try:
                context = await browser.new_context(service_workers="block")
                page = await context.new_page()
                page_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                await page.add_init_script(path=TOOLS / "receipt_browser_caller.js")
                await page.goto(origin + "/call?source=microphone")
                await page.get_by_label("Caller audio").select_option("microphone")
                entries = [{**meta, "wav": base64.b64encode(wav).decode("ascii")} for wav, meta in sources.values()]
                interruption = ({"source": "change", "turn": 1, "offsetMs": 15500} if case == "corrected" else
                                {"source": "yes", "turn": 1, "offsetMs": 900} if case == "early_yes" else None)
                fault = {"turn": 1, "offsetMs": 7500} if case == "clipped" else None
                capture_js = (TOOLS / "receipt_browser_capture.js").read_text(encoding="utf8")
                await page.evaluate("a => receiptJourney.configure(...a)", [entries, interruption, fault, capture_js])
                await page.get_by_role("button", name="Start call", exact=True).click()
                await page.wait_for_function("""() => document.querySelector('main [role="alert"]') ||
                  document.querySelector('[role="status"]')?.textContent.includes('Connected · Live speech services')""",
                                             timeout=30000)
                alert = page.locator('main [role="alert"]')
                if await alert.count():
                    raise RuntimeError(await alert.inner_text())
                session, = voice.sessions.values()
                await asyncio.sleep(.55)  # Fill the Silero history with actual quiet microphone frames.
                await page.evaluate("key => receiptJourney.speak(key, 'connected')", CASES[case][0])
                if case != "early_yes":
                    # Match the yes schedule across ordinary and clipped. Even when
                    # nothing rendered after the cut, the sender finishes at real time.
                    proposal_turn = 2 if case == "corrected" else 1
                    await wait_event(session, "assistant_render_reference", proposal_turn, 80)
                    await asyncio.sleep(1.05)
                    await page.evaluate("receiptJourney.speak('yes', 'sender_reference_plus_1050_ms')")
                await wait_event(session, "assistant_played", len(CASES[case]), 65)
                await asyncio.sleep(.15)
                await save_browser(page, out)
                observed_build = browser.version
                await page.get_by_role("button", name="Stop call", exact=True).click()
                async with asyncio.timeout(12):
                    while voice.sessions:
                        await asyncio.sleep(.04)
                require(not page_errors, f"Browser page errors: {page_errors}")
            except Exception:
                if 'page' in locals():
                    state = await page.evaluate("window.receiptJourney?.state()")
                    write_json(out / "partial-browser.json", {"state": state, "errors": page_errors,
                               "status": await page.get_by_role("status").all_text_contents(),
                               "alerts": await page.get_by_role("alert").all_text_contents()})
                    if state and state["capture_started"] and not (out / "browser.json").exists():
                        try:
                            await save_browser(page, out)
                        except Exception as capture_error:
                            write_json(out / "capture-error.json", {"error": str(capture_error)})
                raise
            finally:
                await browser.close()
    finally:
        await runner.cleanup()
        traces = sorted((tmp / "trace").glob("*.jsonl"))
        if len(traces) == 1:
            shutil.copyfile(traces[0], out / "trace.jsonl")
        if stt.pcm:
            save_audio(out / "uplink.flac", np.frombuffer(stt.pcm, dtype="<i2"), INPUT_RATE)
        write_json(out / "speech.json", {"matches": stt.matches, "tts": tts.utterances,
                                         "source_templates": [entry for _, entry in sources.values()]})
    require(stages == ["offline_speech_factory"] and isinstance(session.model.provider, JourneyModel) and
            not stt.samples_per_connection and not tts.connected_once and not tts.submitted_characters,
            "Expected offline model/speech factories and zero provider submissions")
    identical_sources = source_hashes == product_hashes() and build == (FRONT / ".next/BUILD_ID").read_text().strip()
    result = {"schema": 1, "case": case, "started_utc": started, "browser": browser_channel, "browser_version": observed_build,
              "next_build": build, "source_sha256": source_hashes, "session_id": session.id,
              "unchanged_sources_and_build": identical_sources,
              "transport": "production browser microphone route over authenticated IPv4 loopback TURN/TCP and Opus",
              "caller": "synthetic browser Web Audio microphone at real time; production Silero VAD",
              "stt": "closed-set waveform template matching on decoded uplink after real VAD endpoint",
              "model": "fixed tool decisions through production v1; no provider inference",
              "tts": "Windows System.Speech offline CPU, Microsoft Zira Desktop",
              "audio": "caller input and rendered downlink on the same browser AudioContext, PCM16 lossless FLAC",
              "provider_requests": 0, "human_attempts": 0, "isolated_fixture_reservations": 1,
              "billing": "The exploratory route uses a disposable ledger and synthetic token counters. No provider was contacted.",
              "browser_speaker": "headless browser with muted physical output", "passed": False}
    result["sha256"] = {name: digest(out / name) for name in ("trace.jsonl", "speech.json", "browser.json", "audio.flac", "uplink.flac")}
    write_json(out / "result.json", result)
    require(identical_sources, "The staged sources or Next.js build changed during this call")
    result.update(check_case(out), passed=True)
    write_json(out / "result.json", result)
    print(f"{case}: {result['writes']} committed transaction(s), {result['commit_result']}", flush=True)


def check_case(directory):
    stored = json.loads((directory / "result.json").read_bytes())
    case = stored["case"]
    for name, value in stored["sha256"].items():
        require(digest(directory / name) == value, f"Changed evidence file: {name}")
    rows = [json.loads(line) for line in (directory / "trace.jsonl").read_bytes().splitlines()]
    brain = json.loads((directory / "speech.json").read_bytes())
    browser = json.loads((directory / "browser.json").read_bytes())
    signal, rate = sf.read(directory / "audio.flac", dtype="int16", always_2d=True)
    uplink, upstream_rate = sf.read(directory / "uplink.flac", dtype="int16")
    require(signal.shape == (browser["end_frame"] - browser["first_frame"], 2) and rate == browser["sample_rate"],
            "Render capture does not match the common browser clock")
    present = np.ones(len(signal), dtype=bool)
    for gap in browser["capture_gaps"]:
        left, right = (gap[f] - browser["first_frame"] for f in ("start_frame", "end_frame"))
        require(0 <= left < right <= len(signal) and not np.any(signal[left:right]), "Invalid unobserved audio interval")
        present[left:right] = False
    require(sha256(signal[present].astype("<i2").tobytes()).hexdigest() == browser["observed_pcm_sha256"],
            "FLAC differs from originally observed stereo PCM")
    require(upstream_rate == INPUT_RATE and uplink.ndim == 1, "Decoded upstream sample format differs")
    require({(x["type"], x["codec"].lower()) for x in browser["rtp"] if x["packets"] > 0} ==
            {("outbound-rtp", "audio/opus"), ("inbound-rtp", "audio/opus")}, "Bidirectional Opus is missing")
    proof = only(rows, "rtc_connection_proved")
    require(proof["dtls"] == proof["sctp"] == "connected" and proof["data_channel"] == "open", "Unproven WebRTC session")
    require(any(r["kind"] == "rtc_state" and r.get("local_route") == r.get("remote_route") == "loopback" for r in rows),
            "Missing observed loopback candidate pair")
    start_row = only(rows, "session_started")
    only(rows, "budget_reserved")
    require((start_row["purpose"], start_row["agent_version"], start_row["subject"], start_row["session_id"]) ==
            ("exploratory", "v1", SUBJECT, stored["session_id"]), "Different candidate, subject or session")
    require(only(rows, "stopped")["reason"] == "caller_hangup", "Call did not finish by ordinary hangup")
    audit = only(rows, "bank_audit")["events"]
    callers = [r for r in audit if r["kind"] == "caller"]
    finals = [r for r in rows if r["kind"] == "caller_transcript" and r.get("final")]
    keys = CASES[case]
    require([i["source_id"] for i in browser["inputs"]] == [m["source_id"] for m in brain["matches"]] == keys,
            "Source scheduling and acoustic endpoint matches disagree")
    require([r["text"] for r in callers if r["spoken"] and r["trusted"]] == [SOURCE_TEXT[k] for k in keys],
            "Caller bank turns do not match recorded inputs")
    for index, (sent, match, final, caller) in enumerate(zip(browser["inputs"], brain["matches"], finals, callers, strict=True), 1):
        require(match["source_occurrence"] == final["source_occurrence"] == caller.get("source_occurrence") == index and
                final["input_turn_id"] == caller.get("input_turn_id") == index and final["text"] == caller["text"],
                "Acoustic occurrence, recognized turn and bank evidence disagree")
        section = uplink[match["start_sample"]:match["end_sample"]]
        require(sha256(section.astype("<i2").tobytes()).hexdigest() == match["pcm_sha256"],
                "The clip classifier did not see these decoded uplink frames")
        left = signal[sent["start_frame"] - browser["first_frame"]:sent["end_frame"] - browser["first_frame"], 0]
        require(len(left) > 0 and np.max(np.abs(left.astype(float))) > 1000, "The browser microphone had no speech")
    proposals = [r for r in audit if r["kind"] == "proposal"]
    terms = [6, 12] if case == "corrected" else [12]
    require([r["args"] for r in proposals] == [{"term_months": term, "transaction_id": TX} for term in terms],
            "Wrong number, term or target of prepared proposals")
    for r in proposals:
        only(rows, "agent_text", text=r["readback"])
    delta = [r for r in audit if r["kind"] == "state_delta"]
    db = only(rows, "exploratory_db_diff")["changes"]
    committed = only(audit, "tool_result", name="commit_action")
    yes = only(audit, "caller", intent="affirmative")
    fresh = only(rows, "caller_transcript", text=SOURCE_TEXT["yes"])
    onset = [r for r in rows if r["kind"] == "speech_started" and r["t_ms"] < fresh["t_ms"]][-1]
    positive = case in {"corrected", "ordinary"}
    require(len(delta) == int(positive) and bool(db) == positive and committed["ok"] == positive,
            "Guard outcome does not match the whole SQLite diff")
    last = proposals[-1]
    read_turn = only(rows, "agent_text", text=last["readback"])["turn_id"]
    ack = [r for r in rows if r["kind"] == "playout_ack" and r["turn_id"] == read_turn]
    require(len(ack) == int(positive), "Unexpected number of accepted proposal ACKs")
    receipt = None
    if positive:
        receipt = committed["result"]["receipt"]
        emi = db["emis"]["EMI-C018-TX1"]["after"]
        purchase = db["transactions"][TX]
        require(set(db) == {"emis", "transactions"} and len(db["emis"]) == len(db["transactions"]) == 1 and
                db["emis"][emi["id"]]["before"] is None and purchase["before"]["emi_id"] is None and
                purchase["after"] == {**purchase["before"], "emi_id": emi["id"]}, "Unexpected business row changes")
        require(emi["account_id"] == SUBJECT and emi["transaction_id"] == TX and emi["term_months"] == 12 and
                (emi["principal_paise"], emi["interest_paise"], emi["remaining_paise"], emi["monthly_paise"]) ==
                (1463524, 175623, 1639147, 136596), "Twelve-month SQLite amounts differ from the fixed case")
        require(delta[0]["changes"] == db and delta[0]["proposal_id"] == last["proposal_id"] == receipt["proposal_id"] ==
                yes["proposal_id"], "Write, receipt and consent do not name the same proposal")
        played = only(audit, "played", text=last["readback"], completed=True)
        require(played["seq"] == delta[0]["readback_seq"] < yes["seq"] == delta[0]["affirmative_seq"] < delta[0]["seq"],
                "Readback, affirmative and write are not ordered and bound")
        require(ack[0]["t_ms"] < onset["t_ms"] < fresh["t_ms"], "Fresh affirmative must start after accepted playout")
        facts = receipt["facts"]
        require((facts["term_months"], facts["principal_paise"], facts["interest_paise"], facts["total_due_paise"],
                 facts["regular_installment_paise"], facts["final_installment_paise"]) ==
                (12, emi["principal_paise"], emi["interest_paise"], emi["remaining_paise"], emi["monthly_paise"],
                 emi["remaining_paise"] - 11 * emi["monthly_paise"]), "Receipt facts disagree with persisted rows")
        final = only(rows, "assistant_played", text=receipt["spoken_text"])
        require(final["turn_id"] > read_turn and final["t_ms"] > fresh["t_ms"], "Missing spoken terminal receipt")
        only(audit, "played", receipt_proposal_id=receipt["proposal_id"], receipt_complete=True)
    else:
        require(committed["result"]["code"] == "proposal_invalidated", "Expected actual invalidated-proposal refusal")
        final = only(rows, "assistant_played", text="I couldn't apply that request.")
        only(audit, "played", completed=True, text=final["text"])
    cut = None
    if case != "ordinary":
        target = proposals[0]
        cut_turn = only(rows, "agent_text", text=target["readback"])["turn_id"]
        interrupted = only(rows, "interrupted", turn_id=cut_turn)
        closed = only(audit, "proposal_closed", proposal_id=target["proposal_id"], status="invalidated")
        require(closed["reason"] == "playback_interrupted" and not any(
            r["kind"] == "playout_ack" and r["turn_id"] == cut_turn for r in rows), "Partial readback accepted")
        require(not any(r["proposal_id"] == target["proposal_id"] for r in delta), "Interrupted proposal changed SQLite")
        mark, = [r for r in browser["render_onsets"] if r["turn_id"] == cut_turn]
        stop, = [e for e in browser["events"] if e["type"] == "interrupted" and e["turn_id"] == cut_turn]
        source = next(u for u in brain["tts"] if u["text"] == target["readback"])
        signal_start = mark["frame"] - browser["first_frame"]
        signal_end = stop["frame"] - browser["first_frame"]
        audible = signal[signal_start:signal_end, 1].astype(float)
        active = np.flatnonzero(np.abs(audible) >= .01 * 32768)
        require(active.size > 1000, "No captured downlink speech before interruption")
        last_active_ms = 1000 * (active[-1] + 1) / rate
        full_source_ms = 1000 * source["samples"] / source["sample_rate"]
        require(last_active_ms + 1200 < full_source_ms, "Interruption did not remove over a second of intended audio")
        cut = {"turn_id": cut_turn, "revoked_proposal_id": target["proposal_id"],
               "first_render_frame": mark["frame"], "interruption_received_frame": stop["frame"],
               "interruption_session_ms": interrupted["t_ms"], "last_active_from_first_render_ms": round(last_active_ms),
               "intended_source_duration_ms": round(full_source_ms)}
        if case == "clipped":
            fault = browser["fault"]
            reference = only(rows, "assistant_render_reference", turn_id=cut_turn)
            require(fault["turn_id"] == cut_turn and browser["inputs"][-1]["start_frame"] > fault["start_frame"] and
                    not np.any(signal[fault["start_frame"] - browser["first_frame"] + round(.1 * rate):signal_end, 1]),
                    "Receiver loss was not present through the end of the captured readback")
            require(reference["t_ms"] < onset["t_ms"] and reference["span_ms"] > last_active_ms + 1200,
                    "Clipped control did not receive yes after the complete sender reference")
        else:
            sent = browser["inputs"][1]
            require(mark["frame"] < sent["start_frame"] < stop["frame"] and sent["trigger"]["kind"] == "render_onset",
                    "Acoustic caller input did not arrive during the readback")
        if case == "corrected":
            require(closed["seq"] < callers[1]["seq"] < last["seq"] < yes["seq"], "Correction did not replace revoked terms")
    return {"writes": len(delta), "db_diff": db, "commit_result": committed["result"]["code"],
            "proposals": [{"proposal_id": r["proposal_id"], "term_months": r["args"]["term_months"],
                           "readback": r["readback"], "turn_id": only(rows, "agent_text", text=r["readback"])["turn_id"]}
                          for r in proposals], "receipt": receipt, "interruption": cut,
            "affirmative_seq": yes["seq"], "write_seq": delta[0]["seq"] if delta else None,
            "capture_missing_ms": round(1000 * (len(present) - np.count_nonzero(present)) / rate, 3)}


async def run(args):
    cases = list(CASES) if args.case == "all" else [args.case]
    out = args.out.resolve()
    if args.recheck:
        for case in cases:
            r = check_case(out / case)
            saved = json.loads((out / case / "result.json").read_bytes())
            require(saved["passed"] and all(saved[k] == v for k, v in r.items()), "Stored verdict differs from reevaluation")
            print(f"{case}: {r['writes']} write(s), {r['commit_result']}")
        return
    if any((out / case).exists() for case in cases):
        raise FileExistsError("Select a new output directory to preserve original case traces")
    sources = caller_sources()
    back, front = free_port(), free_port()
    while front == back:
        front = free_port()
    failures = []
    with tempfile.TemporaryDirectory(prefix="receipt-journey-") as tmpdir, ExitStack() as stack:
        tmp = Path(tmpdir)
        log = stack.enter_context((tmp / "next.log").open("w", encoding="utf-8"))
        env = {**os.environ, "VOICE_BACKEND_PORT": str(back), "NEXT_TELEMETRY_DISABLED": "1"}
        start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(front)],
              FRONT, env, log, f"http://127.0.0.1:{front}/call")
        async with async_playwright() as engine:
            for case in cases:
                try:
                    await record_case(engine.chromium, case, args.browser, sources, tmp / case, out / case, back, front)
                except Exception as error:
                    print(f"{case}: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
                    (out / case).mkdir(exist_ok=True, parents=True)
                    write_json(out / case / "error.json", {"case": case, "passed": False, "error": str(error)})
                    failures.append(error)
    if failures:
        raise ExceptionGroup("Incomplete or failed synthetic browser journeys", failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("chrome", "msedge"), default="chrome")
    parser.add_argument("--case", choices=("all", *CASES), default="all")
    parser.add_argument("--out", type=Path, required=True, help="Parent directory for the four named case folders")
    parser.add_argument("--recheck", action="store_true", help="Verify preserved raw evidence without opening a browser")
    asyncio.run(run(parser.parse_args()))
