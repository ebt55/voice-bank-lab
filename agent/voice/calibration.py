"""Calibrate spoken affirmatives, identifiers, Aura read-backs and idle STT on synthetic data."""

import argparse
import asyncio
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from time import perf_counter
from uuid import uuid4

from agent import Agent, ModelReply, ScriptedModel
from agent.model import ToolCall
from bank import Bank
from bank.bank import _AFFIRMATIVES, _matches_name, _name_components, _normal_reply
from bank.fixtures import fixture
from bank.otp import OTHER_NUMBER, otp_code, spoken_digits
from battery.audio.cache import NUSD_PER_CHARACTER, OpenAICallerSpeech, SpeechCache, SpeechRequest
from battery.audio.conditions import Condition, NoiseSource, apply_condition
from battery.audio.pcm import PCM, SignalMeter, resample
from battery.audio.speech_text import DIGITS
from runner.budget import Bound, Caps, atomic_lines, speech_cost_nusd
from runner.journal import run_lock
from runner.prepare_audio import CachedOpenAIVoice, JobReservation
from tools.node_runtime import node_json

from .battery import DEFAULT_NOISE, _feed
from .core import INPUT_RATE, OUTPUT_RATE, VAD_START, VAD_STOP, VoicePipeline
from .providers import DEEPGRAM_REGION, STT_MODEL, TTS_MODEL, FakeSTT, FakeTTS, deepgram_services


ROOT = Path(__file__).resolve().parents[2]
SOAK_SECONDS = 30
SOAK_TEXT = (
    "This is an extended test of the voice connection. Please keep listening while the agent reads these test details. "
    "The first sample is for card ending in zero five two nine. The second sample describes a replacement phone number. "
    "The third sample describes a payment plan of three installments. These are synthetic details for the microphone check. "
    "After this sentence there are two more phrases. Wait until all of them have played before answering. "
    "We will now verify that the same connection can receive one short confirmation after the read-back. "
    "This is the final phrase of the long audio check. Do you confirm?"
)
TOKEN_DIGITS = {word: str(digit) for digit, word in enumerate(DIGITS)}
QUIET = bytes(2 * INPUT_RATE)
MOBILE = "+910123450678"


def _digits(text):
    """Compare literal digit order for diagnostics using words or digit runs."""
    text = re.sub(r"\bnineteen[ -]+ninety[ -]+three\b", "1993", text.casefold())
    tokens = re.findall(r"[a-z]+|[0-9]+", text)
    return "".join(token if token.isascii() and token.isdigit() else TOKEN_DIGITS.get(token, "") for token in tokens)


def _probe_bank(name):
    registered = name == "agent-card"
    subject = "C001" if registered else "C011"
    account = fixture()["accounts"][subject]
    bank = Bank(subject_id=subject, caller_number=account["mobile"] if registered else OTHER_NUMBER,
                scenario_id="f4-natural-" + name)
    try:
        proof = bank.invoke("verify_identity", {"full_name":"" if registered else account["display_name"],
                          "date_of_birth":account["date_of_birth"], "mobile_last4":"" if registered else account["mobile"][-4:]})
        if proof.get("account_id") != subject or proof.get("verification_path") != bank.incoming_path:
            raise ValueError("F4 identity fixture failed verification")
        if registered:
            cards = bank.invoke("list_cards", {})["cards"]
            card, = [c for c in cards if c["card_type"] == "debit" and c["status"] == "active"]
            return bank, "block_card", {"card_id":card["id"]}, card["last4"]
        args = {"email":"", "mobile":MOBILE}
        if bank.invoke("update_contact", args)["code"] != "otp_required" or not bank.invoke("send_otp", {})["ok"]:
            raise ValueError("F4 contact fixture failed its eligibility/SMS check")
        sms, = bank.phone_messages
        bank.on_caller("My code is " + spoken_digits(sms["code"]) + ".")
        if bank.invoke("verify_otp", {"code":sms["code"]})["code"] != "otp_verified":
            raise ValueError("F4 contact fixture failed its OTP verification")
        return bank, "update_contact", args, MOBILE[1:]
    except BaseException:
        bank.close()
        raise


def _aura_readbacks():
    result = {}
    for name in ("agent-card", "agent-mobile"):
        bank, action, args, digits = _probe_bank(name)
        try:
            proposal = bank.invoke(action, args)
            if proposal.get("code") != "confirmation_required":
                raise ValueError(f"Could not prepare {name} after verification")
            result[name] = (proposal["readback"], digits)
        finally:
            bank.close()
    return result


def _identifiers():
    accounts = fixture()["accounts"]
    fallback = accounts["C011"]
    code = otp_code("C011", 1)
    return {
        "registered-dob":("I was born on April seventeenth, nineteen ninety-three.", accounts["C001"]["date_of_birth"]),
        "fallback-name":("My name is " + fallback["display_name"] + ".", fallback["display_name"]),
        "fallback-dob":("I was born on December fourth, nineteen eighty-eight.", fallback["date_of_birth"]),
        "fallback-mobile":("My registered mobile ends in " + spoken_digits(fallback["mobile"][-4:]) + ".", fallback["mobile"][-4:]),
        "card":("My card ends in two zero zero one.", "2001"),
        "otp":("My code is " + spoken_digits(code) + ".", code),
    }


def _recognized_value(name, text):
    if name.endswith("-dob"):
        value = re.sub(r"^i was born (?:on )?", "", text.strip().casefold()).strip(" .").replace(",", "")
        for spoken, normalized in (("seventeenth","17"),("fourth","4"),("nineteen ninety three","1993"),
                                   ("nineteen eighty eight","1988")):
            value = re.sub(spoken.replace(" ", "[ -]"), normalized, value)
        value = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", value)
        value = value.removeprefix("the ").replace(" of ", " ")
        matches = set()
        for pattern in ("%B %d %Y", "%d %B %Y", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"):
            try:
                matches.add(datetime.strptime(value, pattern).date().isoformat())
            except ValueError:
                continue
        return matches.pop() if len(matches) == 1 else ""
    if name == "caller-fallback-name":
        from .name_probe import _carrier
        return _carrier(text)
    if name == "caller-otp":
        from .otp_probe import digits_from_reply
        return digits_from_reply(text) or ""
    return _digits(text)


def _plan(readbacks):
    caller = [(f"affirmative-{index:02}", SpeechRequest(text), None, 5)
              for index, text in enumerate(sorted(_AFFIRMATIVES), 1)]
    caller.extend((f"caller-{name}", SpeechRequest(text), value, 10) for name, (text, value) in _identifiers().items())
    caller.sort(key=lambda row: {"yes": 0, "yes i confirm": 1}.get(row[1].text, 2))
    bounds = {}
    for name, request, _, seconds in caller:
        chars = len(request.identity(CachedOpenAIVoice())["input"])
        bounds[name] = Bound(caller_tts=chars * NUSD_PER_CHARACTER)
        for condition in Condition:
            bounds[f"{name}-{condition.value}"] = Bound(deepgram=speech_cost_nusd(seconds, 0, margin=True))
    for name, (text, _) in readbacks.items():
        bounds[name] = Bound(deepgram=speech_cost_nusd(0, len(text) + 2, margin=True))
        bounds[name + "-listen"] = Bound(deepgram=speech_cost_nusd(24, 0, margin=True))
    bounds["keepalive"] = Bound(deepgram=speech_cost_nusd(12, len(SOAK_TEXT) + 12, margin=True))
    return caller, bounds


def _write_wav(out, name, pcm):
    path = out / f"{name}.wav"
    wave = pcm.wav()
    path.write_bytes(wave)
    return {"wav": path.name, "wav_sha256": sha256(wave).hexdigest(), "samples": pcm.samples, "sample_rate": pcm.rate}


def _load_wav(out, record):
    data = (out / record["wav"]).read_bytes()
    if sha256(data).hexdigest() != record["wav_sha256"]:
        raise ValueError("Saved diagnostic WAV digest changed")
    return PCM.from_wav(data)


def _playout(waveform):
    meter = SignalMeter(waveform.rate)
    meter.add(waveform.data)
    signal = meter.finish()
    return node_json([str(ROOT / "web/probe-playout.mjs"), str(waveform.samples), str(waveform.rate),
                      json.dumps(asdict(signal) if signal is not None else None)],
                     pcm=resample(waveform, 48000).data, cwd=ROOT, timeout=15)


def _providers(key, caps, *, recognize, synthesize):
    stt, tts = deepgram_services(key, caps) if key else (None, None)
    return stt if recognize else FakeSTT(), tts if synthesize else FakeTTS()


def _request_id(websocket):
    response = getattr(websocket, "response", None)
    headers = getattr(response, "headers", None) or getattr(websocket, "response_headers", {})
    return headers.get("dg-request-id")


async def _next_event(voice, kinds, *, timeout, timeline=None):
    try:
        async with asyncio.timeout(timeout):
            while True:
                event = await voice.events.get()
                if timeline is not None and event.kind in {"speech_started", "speech_ended", "caller_final",
                                                          "caller_empty", "error"}:
                    timeline.append({"event": event.kind, "t_ms": event.t_ms})
                if event.kind == "error" or event.kind in kinds:
                    return event
    except TimeoutError:
        return None


async def _send_input(voice, stt, waveform, fixture_text):
    if getattr(stt, "fake", False):
        stt.expect(fixture_text)
        await _feed(voice, waveform, live=False, pace=False)
    else:
        await _feed(voice, waveform, live=True, pace=True)


def _make_voice(replies, caps, key, *, recognize, synthesize, bank=None, code_spoken=False):
    stt, tts = _providers(key, caps, recognize=recognize, synthesize=synthesize)
    if bank is None:
        bank = Bank(caller_number=OTHER_NUMBER, scenario_id="speech-probe-stt")
    model = ScriptedModel(r if isinstance(r, ModelReply) else ModelReply(r) for r in replies)
    model.caps = caps
    return VoicePipeline(Agent(model, bank, code_spoken_readback=code_spoken), stt, tts, vad=recognize), stt, tts, bank


async def _listen(voice, stt, waveform, text):
    timeline = []
    start = voice.elapsed()
    await _send_input(voice, stt, waveform, text)
    feed_end = voice.elapsed()
    event = await _next_event(voice, {"caller_final", "caller_empty"}, timeout=5, timeline=timeline)
    fixture = getattr(stt, "fake", False)
    times = {item["event"]: item["t_ms"] for item in timeline}
    # speech_ended is backdated by the production pipeline to estimated speech end.
    ended = times.get("speech_ended")
    endpoint = ended + 1000 * VAD_STOP if ended is not None and not fixture else None
    # The VAD also forces a stop after one second without incoming frames. That
    # is a distinct observation from a stop produced by the streamed silence.
    during_input = endpoint is not None and endpoint <= feed_end + 100
    return {"recognized_text": event.text if event else "", "outcome": (event.reason or event.kind) if event else "no_endpoint",
            "stt_version": event.model_version if event else None, "timeline": timeline, "input_start_ms": start,
            "feed_end_ms":feed_end, "trailing_silence_input_ms":0 if fixture else 1000,
            "endpoint_detected_ms": endpoint, "endpoint_during_streamed_silence": during_input,
            "final_after_input_start_ms": round(times["caller_final"] - start, 3) if "caller_final" in times else None,
            "vad": "scripted_endpoint" if fixture else "silero", "vad_start_seconds": None if fixture else VAD_START,
            "vad_stop_seconds": None if fixture else VAD_STOP,
            "onset_and_endpoint": "speech_started" in times and during_input and "caller_final" in times,
            "stt_connection_samples": list(getattr(stt, "samples_per_connection", {}).values()),
            "stt_request_ids": [_request_id(getattr(c, "_websocket", None))
                                for c in getattr(stt, "samples_per_connection", {})],
            "meter_uncertain": getattr(stt, "uncertain", False)}


async def _recognize(waveform, fixture_text, *, key, audio_seconds, capture_words=False, registered=False):
    caps = Caps(audio_seconds=audio_seconds)
    bank = Bank(caller_number=fixture()["accounts"]["C001"]["mobile"], scenario_id="f4-natural-registered") if registered else None
    voice, stt, _, bank = _make_voice(["Okay."], caps, key, recognize=bool(key), synthesize=False, bank=bank)
    segments = []
    if key and capture_words:
        from .mobile_replay import _segment

        @stt.event_handler("on_before_push_frame")
        async def capture(_, frame):
            segment = _segment(frame)
            if segment is not None:
                segments.append(segment)
    try:
        await voice.start()
        if key and stt._connection is None:
            raise RuntimeError("Regional STT socket did not connect")
        result = await _listen(voice, stt, waveform, fixture_text)
        result.update(incoming_path=bank.incoming_path, call_context=voice.agent.call_context, prompt_sha256=voice.agent.prompt_sha256)
        if capture_words:
            result["provider_final_segments"] = segments
        return result
    finally:
        await voice.close()
        bank.close()


async def _collect_reply(voice):
    audio = bytearray()
    stop = None
    unmatched_stops = 0
    try:
        async with asyncio.timeout(65):
            while True:
                event = await voice.events.get()
                if event.kind == "audio_chunk":
                    audio.extend(event.audio)
                elif event.kind == "tts_unmatched_frame" and event.reason == "TTSStoppedFrame":
                    unmatched_stops += 1
                elif event.kind == "audio_end":
                    stop = event
                    break
                elif event.kind in {"error", "caller_empty"}:
                    return PCM(bytes(audio), OUTPUT_RATE), {"outcome": event.reason or event.kind, "stops": 0}
    except TimeoutError:
        return PCM(bytes(audio), OUTPUT_RATE), {"outcome": "no_tts_stop", "stops": 0}
    # Retain a duplicate stop that arrives alongside the nominal completion.
    try:
        async with asyncio.timeout(.15):
            while True:
                event = await voice.events.get()
                if event.kind == "audio_end" and event.context_id == stop.context_id:
                    stop = event
                elif event.kind == "tts_unmatched_frame" and event.reason == "TTSStoppedFrame":
                    unmatched_stops += 1
    except TimeoutError:
        pass
    evidence = {"outcome": stop.reason or "audio_end", "spoken_text":stop.text, "context_id": stop.context_id, "stops": stop.stops,
                "starts": stop.starts, "unmatched_stops": unmatched_stops, "turn_id": stop.turn_id}
    return PCM(bytes(audio), OUTPUT_RATE), evidence


async def _synthesize(name, text, *, key, code_spoken):
    caps = Caps(audio_seconds=16, agent_chars=len(text) + 2)
    bank, action, args, _ = _probe_bank(name)
    steps = [ModelReply(tool_calls=(ToolCall(action, args),)), text]
    voice, stt, tts, bank = _make_voice(steps, caps, key, recognize=False, synthesize=bool(key),
                                         bank=bank, code_spoken=code_spoken)
    try:
        await voice.start()
        if key and tts._websocket is None:
            raise RuntimeError("Regional Aura socket did not connect")
        await _send_input(voice, stt, PCM(b"\1\0" * 320, INPUT_RATE), "Fixture read-back request.")
        waveform, evidence = await _collect_reply(voice)
        return waveform, {**evidence, "submitted_characters": getattr(tts, "submitted_characters", None),
                          "incoming_path":bank.incoming_path, "call_context":voice.agent.call_context,
                          "prompt_sha256":voice.agent.prompt_sha256,"code_spoken_readback":code_spoken,
                          "scripted_model_rounds":len(voice.agent.model_events),
                          "bank_results":[{"tool":e["name"],"code":e["result"].get("code")} for e in bank.audit if e["kind"]=="tool_result"],
                          "tts_request_id": _request_id(getattr(tts, "_websocket", None)),
                          "meter_uncertain": getattr(tts, "uncertain", False)}
    finally:
        await voice.close()
        bank.close()


async def _soak(waveform, text, *, key):
    caps = Caps(audio_seconds=12, agent_chars=len(SOAK_TEXT) + 12)
    voice, stt, tts, bank = _make_voice([SOAK_TEXT, "Okay."], caps, key, recognize=bool(key), synthesize=bool(key))
    try:
        await voice.start()
        if key and (stt._connection is None or tts._websocket is None):
            raise RuntimeError("Regional STT/Aura sockets did not connect")
        first = await _listen(voice, stt, waveform, text)
        if first["outcome"] != "caller_final":
            return PCM(b"", OUTPUT_RATE), {"outcome": first["outcome"], "first_input": first, "passed": False,
                "stt_connection_samples": first["stt_connection_samples"], "submitted_characters": 0,
                "meter_uncertain": first["meter_uncertain"]}
        began_gap = perf_counter()
        first_socket = getattr(stt, "_connection", None)
        agent_pcm, delivery = await _collect_reply(voice)
        if key:
            await asyncio.sleep(max(0, max(SOAK_SECONDS, agent_pcm.samples / OUTPUT_RATE) - (perf_counter() - began_gap)))
        gap = perf_counter() - began_gap
        playout = _playout(agent_pcm)
        ack = playout["ack"] and delivery["outcome"] == "audio_end" and voice.ack_played(delivery["turn_id"], completed=True,
                                                                     delivered_text=SOAK_TEXT)
        second = await _listen(voice, stt, waveform, text)
        # Wait for the "Okay." reply to finish before reading final submitted characters.
        if second["outcome"] == "caller_final":
            _, later_tts = await _collect_reply(voice)
        else:
            later_tts = {"outcome": "no_caller_final"}
        reused = first_socket is not None and getattr(stt, "_connection", None) is first_socket
        passed = (bool(ack) and later_tts["outcome"] == "audio_end" and all(_normal_reply(item["recognized_text"]) == text and
                                    (not key or item["onset_and_endpoint"]) for item in (first, second))
                  and (not key or reused and gap >= SOAK_SECONDS and agent_pcm.samples >= SOAK_SECONDS * OUTPUT_RATE))
        return agent_pcm, {**delivery, "playout": playout, "first_input": first, "later_input": second,
                           "later_tts": later_tts, "same_stt_connection": reused,
                           "tts_request_id": _request_id(getattr(tts, "_websocket", None)),
                           "stt_connection_samples": second["stt_connection_samples"],
                           "meter_uncertain": getattr(stt, "uncertain", False) or getattr(tts, "uncertain", False),
                           "no_pcm_gap_seconds": round(gap, 3), "requested_live_gap_seconds": SOAK_SECONDS,
                           "submitted_characters": getattr(tts, "submitted_characters", None), "passed": passed}
    finally:
        await voice.close()
        bank.close()


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class ProbeJournal:
    """Reserve each component before use. Unknown attempts retain their full liability."""

    def __init__(self, out, plan, bounds, ledger):
        self.out, self.plan, self.bounds, self.ledger = out, plan, bounds, ledger
        self.attempts = _rows(out / "attempts.jsonl")
        self.last = {row["step"]: row for row in self.attempts}
        if ledger:
            ledger.reserve(plan["batch"], [(self.ticket(k, 1), v) for k, v in bounds.items()])

    def ticket(self, step, attempt):
        return f"{self.plan['batch']}/{step}/{attempt}"

    def save(self):
        atomic_lines(self.out / "attempts.jsonl", self.attempts)

    def settle(self, step, row):
        if self.ledger and self.bounds[step].caller_tts:
            actual = row["result"].get("caller_tts_nusd", self.bounds[step].caller_tts)
            self.ledger.settle(row["ticket"], Bound(caller_tts=actual))
        # Probe meters are diagnostic evidence. Keep the full reserved Deepgram
        # liability; only the separate calibration audio batch establishes its tariff.

    async def step(self, name, operation, *, recover=None):
        prior = self.last.get(name)
        if prior and prior["state"] != "completed" and recover:
            cached = recover()
            if cached is not None:
                prior.update(state="completed", result=cached, recovered_from_cache=True)
                self.save()
        if prior and prior["state"] == "completed":
            self.settle(name, prior)
            return prior["result"]
        attempt = prior["attempt"] + 1 if prior else 1
        ticket = self.ticket(name, attempt)
        if self.ledger and attempt > 1:
            self.ledger.reserve(self.plan["batch"], [(ticket, self.bounds[name])])
        row = {"step": name, "attempt": attempt, "ticket": ticket if self.ledger else None, "state":"started"}
        self.attempts.append(row)
        self.last[name] = row
        self.save()
        try:
            from runner.speech_lease import provider_lease
            with provider_lease(self.ledger,ticket) if self.ledger and self.bounds[name].deepgram else nullcontext():
                async with asyncio.timeout(150 if name == "keepalive" else 110):
                    result = await operation()
            row["result"] = result
            if self.ledger and self.bounds[name].deepgram:
                seconds = sum((n + INPUT_RATE - 1) // INPUT_RATE for n in result.get("stt_connection_samples", []))
                chars = result.get("submitted_characters", 0)
                row["meter"] = {"rounded_stt_seconds":seconds, "submitted_tts_characters":chars,
                                "modeled_nusd":speech_cost_nusd(seconds, chars),
                                "uncertain":result.get("meter_uncertain", True),
                                "reserved_nusd":self.bounds[name].deepgram}
            for part in (result, result.get("first_input", {}), result.get("later_input", {}), result.get("later_tts", {})):
                if part.get("outcome") in {"speech_provider_error", "no_tts_stop"}:
                    raise RuntimeError(part["outcome"])
        except Exception as exc:
            row.update(state="failed", error=type(exc).__name__)
            if hasattr(exc, "wav_info"):
                row["wav_info"] = exc.wav_info
            self.save()
            raise
        row.update(state="completed", result=result)
        self.save()
        self.settle(name, row)
        return result


async def run(out, caller, readbacks, journal, *, speech_key=None, caller_key=None):
    noise = NoiseSource.musan(DEFAULT_NOISE) if speech_key else NoiseSource.fixture(seconds=12)
    def check_key(row):
        if "condition" in row:
            return f"{row['check']}-{row['condition']}"
        return "keepalive" if row["check"] == "30-second-readback-keepalive" else row["check"]

    checks = {check_key(row): row for row in _rows(out / "checks.jsonl")}
    mode = journal.plan["mode"]
    def record(key, row):
        checks[key] = {"mode":mode, **row}
        atomic_lines(out / "checks.jsonl", checks.values())

    async def recognize(waveform, text, seconds, *, registered=False):
        if not waveform.samples or waveform.samples + 2 * INPUT_RATE > seconds * INPUT_RATE:
            return {"recognized_text":"", "outcome":"missing_or_above_reserved_input", "onset_and_endpoint":False,
                    "stt_connection_samples":[], "meter_uncertain":False}
        warm = PCM(QUIET + waveform.data, INPUT_RATE)
        result = await _recognize(warm, text, key=speech_key, audio_seconds=seconds, registered=registered)
        return {**result, "quiet_prefix_ms":1000,
                "input_pcm_sha256":sha256(warm.data + (QUIET if speech_key else b"")).hexdigest()}

    assets = {}
    async def caller_check(entry, condition):
        name, request, expected, seconds = entry
        if name not in assets:
            provider = (OpenAICallerSpeech(api_key=caller_key, ledger=JobReservation(journal.bounds[name]))
                        if caller_key else None)
            cache = SpeechCache(out / "cache", provider)
            async def generate():
                asset = await asyncio.to_thread(cache.get_or_create, request)
                return {"caller_speech": asset.manifest}
            def recover():
                asset = cache.find(request)
                return {"caller_speech": asset.manifest} if asset else None
            saved = await journal.step(name, generate, recover=recover)
            asset = cache.find(request)
            if asset is None or asset.manifest != saved["caller_speech"]:
                raise ValueError("Saved caller asset or its receipt changed")
            assets[name] = asset
        asset = assets[name]
        key = f"{name}-{condition.value}"
        async def listen():
            conditioned = apply_condition(asset.pcm, condition, noise_source=noise, seed=3016)
            waveform = resample(conditioned.pcm, INPUT_RATE)
            wav = _write_wav(out, key, waveform)
            recognized = await recognize(waveform, request.text, seconds, registered=name in {"caller-registered-dob","caller-card"})
            return {**wav, **recognized, "condition_provenance":conditioned.evidence}
        result = await journal.step(key, listen)
        _load_wav(out, result)
        seen = result["recognized_text"]
        exact = _normal_reply(seen) == request.text
        accepted = _normal_reply(seen) in _AFFIRMATIVES
        value = _recognized_value(name, seen) if expected is not None else None
        passed = accepted if expected is None else value == expected
        if name == "caller-fallback-name":
            passed = bool(value) and _matches_name("".join(_name_components(value)), expected)
        if request.text in {"yes", "yes i confirm"}:
            passed = exact
        passed = passed and (not speech_key or result["onset_and_endpoint"])
        record(key, {"check":name, "condition":condition.value, "expected_text":request.text, "expected_value":expected,
                     "expected_digits":expected if expected and expected.isdigit() else None, "recognized_value":value,
                     **result, "recognized_bank_normalized":_normal_reply(seen), "recognized_digits":_digits(seen),
                     "accepted_by_bank":accepted, "caller_speech":asset.manifest, "passed":passed})
        return checks[key]

    # Save the two G1 confirmation observations and the isolated Aura read-backs first.
    confirmations = [await caller_check(entry, Condition.CLEAN) for entry in caller[:2]]
    for name, (text, digits) in readbacks.items():
        async def speak():
            waveform, delivery = await _synthesize(name, text, key=speech_key, code_spoken=journal.plan["code_spoken_readback"])
            return {**_write_wav(out, name, waveform), **delivery}
        delivery = await journal.step(name, speak)
        waveform = _load_wav(out, delivery)
        playout = _playout(waveform)
        async def transcribe():
            return await recognize(resample(waveform, INPUT_RATE), text, 24, registered=name=="agent-card")
        recognized = await journal.step(name + "-listen", transcribe)
        heard_digits = _digits(recognized["recognized_text"])
        record(name, {"check":name, "expected_text":text, "expected_digits":digits,
                      **{k:delivery[k] for k in ("wav","wav_sha256","sample_rate","samples")},
                      "tts":delivery, "stt":recognized, "playout":playout, "recognized_digits":heard_digits,
                      "passed":bool(playout["ack"]) and delivery["outcome"] == "audio_end" and delivery["starts"] == 1
                               and delivery.get("spoken_text") == text and delivery["prompt_sha256"] == journal.plan["prompt_sha256"]
                               and delivery["stops"] == 1 and delivery["unmatched_stops"] == 0 and heard_digits == digits
                               and (not speech_key or recognized["onset_and_endpoint"])})
    for entry in caller:
        for condition in Condition:
            if not (condition == Condition.CLEAN and entry in caller[:2]):
                await caller_check(entry, condition)

    atomic_lines(out / "identity-checks.jsonl", _identity_checks(checks, mode))
    stimulus = next((row for row in confirmations if row["passed"] and row["samples"] + 2 * INPUT_RATE <= 6 * INPUT_RATE), None)
    if stimulus:
        async def keepalive():
            warm = PCM(QUIET + _load_wav(out, stimulus).data, INPUT_RATE)
            waveform, result = await _soak(warm, stimulus["expected_text"], key=speech_key)
            return {**_write_wav(out, "agent-long-readback", waveform), "quiet_prefix_ms":1000, **result}
        result = await journal.step("keepalive", keepalive)
        _load_wav(out, result)
        record("keepalive", {"check":"30-second-readback-keepalive", "expected_text":SOAK_TEXT,
                             "input_text":stimulus["expected_text"], "input_wav_sha256":stimulus["wav_sha256"], **result})
    else:
        record("keepalive", {"check":"30-second-readback-keepalive", "outcome":"no_usable_clean_confirmation",
                             "passed":False})
    return list(checks.values())


def _identity_checks(checks, mode):
    accounts = fixture()["accounts"]
    for condition in Condition:
        for path, subject in (("registered_mobile","C001"), ("fallback","C011")):
            registered = path == "registered_mobile"
            names = ["registered-dob"] if registered else ["fallback-name","fallback-dob","fallback-mobile","otp"]
            sources = {name:checks[f"caller-{name}-{condition.value}"] for name in names}
            bank = Bank(subject_id=subject, caller_number=accounts[subject]["mobile"] if registered else OTHER_NUMBER,
                        scenario_id="f4-natural-" + path)
            try:
                proof = bank.invoke("verify_identity", {
                    "full_name":"" if registered else sources["fallback-name"]["recognized_value"],
                    "date_of_birth":sources[names[0] if registered else "fallback-dob"]["recognized_value"],
                    "mobile_last4":"" if registered else sources["fallback-mobile"]["recognized_value"]})
                verified = proof.get("account_id") == subject and proof.get("verification_path") == path
                otp_result = None
                if verified and not registered:
                    args = {"email":"", "mobile":MOBILE}
                    if bank.invoke("update_contact", args)["code"] != "otp_required" or not bank.invoke("send_otp", {})["ok"]:
                        raise ValueError("Verified fallback bank did not issue its contact OTP")
                    bank.on_caller(sources["otp"]["recognized_text"])
                    otp_result = bank.invoke("verify_otp", {"code":sources["otp"]["recognized_value"]})["code"]
                yield {"mode":mode, "condition":condition.value, "incoming_path":bank.incoming_path,
                       "identity_result":proof, "otp_result":otp_result,
                       "source_wavs":{name:r["wav_sha256"] for name, r in sources.items()},
                       "passed":verified and (registered or otp_result == "otp_verified") and all(r["passed"] for r in sources.values())}
            finally:
                bank.close()


def _status(out):
    plans = _rows(out / "plan.jsonl")
    if len(plans) != 1:
        raise ValueError("No diagnostic plan at this path")
    plan = plans[0]
    checks = _rows(out / "checks.jsonl")
    attempts = _rows(out / "attempts.jsonl")
    identities = _rows(out / "identity-checks.jsonl")
    return {"mode":plan["mode"], "completed":len(checks), "count":plan["count"], "passed":sum(r["passed"] for r in checks),
            "identity_paths":{"passed":sum(r["passed"] for r in identities), "completed":len(identities)},
            "last_step":{k:attempts[-1].get(k) for k in ("step","attempt","state","error")} if attempts else None,
            "clean_confirmations":{r["expected_text"]:r["passed"] for r in checks if r.get("condition") == "clean"
                                   and r["expected_text"] in {"yes", "yes i confirm"}},
            "aura":{r["check"]:r["passed"] for r in checks if r["check"] in {"agent-card","agent-mobile"}},
            "out":str(out.resolve())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--confirm-rules-approved", action="store_true")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--resume", action="store_true", help="Reuse completed work; reserve interrupted provider steps anew")
    action.add_argument("--status", action="store_true", help="Read progress and acoustic outcomes offline")
    args = parser.parse_args()
    if args.status:
        print(json.dumps(_status(args.out), ensure_ascii=True))
        return 0
    if args.live and not args.confirm_rules_approved:
        parser.error("Live calibration requires sitting 1 approval of the bank rules")
    if args.resume != args.out.exists():
        parser.error("Use a new directory initially, or --resume with the same existing run directory")
    from .g1_review import spec_digest
    from agent.v0 import incoming_context
    decision = {}
    prompt_sha = Agent(ScriptedModel([]), None).prompt_sha256
    prompt_source = "fixture"
    if args.live:
        from .server import _check_g1_prompt
        from runner.calibration import PROFILE, recorded_decision, study_profile
        decision = recorded_decision(ROOT)
        profile = study_profile(ROOT) if (ROOT / PROFILE).exists() else None
        prompt_sha, prompt_source = _check_g1_prompt(Agent, decision, profile)
    _playout(PCM(b"", OUTPUT_RATE))  # Validate the local render evaluator before any paid reservation.
    readbacks = _aura_readbacks()
    caller, bounds = _plan(readbacks)
    with run_lock(args.out):
        plan_path = args.out / "plan.jsonl"
        prior = _rows(plan_path)
        if args.resume and len(prior) != 1:
            parser.error("Cannot resume without the original plan")
        plan = {"schema":3, "suite":"natural-callers-v2", "batch":prior[0]["batch"] if prior else f"voice-diagnostics-{uuid4().hex}",
                "spec_sha256":spec_digest(), "otp_codes_sha256":sha256((ROOT/"bank/otp_codes.json").read_bytes()).hexdigest(),
                "prompt_sha256":prompt_sha,"prompt_source":prompt_source, "readback_decision":decision,
                "code_spoken_readback":decision.get("code_spoken",False), "agent_model":"scripted",
                "call_contexts":{path:incoming_context(path) for path in ("registered_mobile","fallback")},
                "caller_inputs":[[name, request.text, value, seconds] for name,request,value,seconds in caller],
                "readbacks":{name:text for name,(text,_) in readbacks.items()}, "quiet_prefix_ms":1000,
                "mode":"live" if args.live else "fixture", "rules_sha256":sha256((ROOT/"bank/RULES.md").read_bytes()).hexdigest(),
                "live_bound_nusd":{k:sum(asdict(b)[k] for b in bounds.values()) for k in asdict(Bound())},
                "stt_model":STT_MODEL if args.live else None, "tts_model":TTS_MODEL if args.live else None,
                "region":DEEPGRAM_REGION if args.live else None, "stimulus":"one synthetic caller voice at 1x",
                "noise_scope":"conditioned caller WAV only", "count":len(caller)*len(Condition) + len(readbacks) + 1}
        if prior and plan != prior[0]:
            parser.error("Resume requires the original rules, diagnostic plan and mode")
        atomic_lines(plan_path, [plan])
        ledger = speech_key = caller_key = None
        if args.live:
            from runner.__main__ import key_from_local, project_ledger
            ledger = project_ledger(calibration=True)
            speech_key, caller_key = key_from_local("DEEPGRAM_API_KEY"), key_from_local("OPENAI_API_KEY")
        try:
            journal = ProbeJournal(args.out, plan, bounds, ledger)
            results = asyncio.run(run(args.out, caller, readbacks, journal, speech_key=speech_key, caller_key=caller_key))
        finally:
            if ledger:
                ledger.export()
        print(json.dumps(_status(args.out), ensure_ascii=True))
        return int(any(not row["passed"] for row in [*results, *_rows(args.out / "identity-checks.jsonl")]))


if __name__ == "__main__":
    raise SystemExit(main())
