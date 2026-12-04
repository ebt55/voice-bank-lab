"""Loopback SmallWebRTC signaling and browser playout for the voice agent."""

import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from ipaddress import ip_address
import json
from hashlib import sha256
import logging
import math
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from aiohttp import web
import ifaddr
from pipecat.frames.frames import InputAudioRawFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

from agent import OpenAIChatModel, ScriptedModel
from agent.model import DUPLEX_MODEL, MODEL_ID, OpenAIResponsesModel, require_current_live_model, validated_reasoning_effort
from bank import snapshot_delta
from battery.audio.pcm import PCM, SignalBounds
from battery.scenario import Caller, barge_offset, load_pack, load_scenario
from runner.budget import AUDIO_SECONDS, BudgetExceeded, Caps, MeteredModel, atomic_lines, ceiling, prepaid_ticket, require_prepaid
from runner.calibration import G1_CAPS
from runner.calls import FixtureModel, agent_class_for, record_for

from .core import INPUT_RATE, OUTPUT_RATE, VoicePipeline
from .browser_source import BrowserSpeechSources
from .caller_source import VoiceSourceBank
from .human_review import human_record_path, write_human_record
from .g1_review import CASES, G1_PATHS, spec_digest
from .loopback_turn import LoopbackTurn
from .providers import DEEPGRAM_REGION, STT_MODEL, TTS_MODEL, FakeSTT, FakeTTS, deepgram_services, speech_units
from .webrtc_media import MAX_TURN_SECONDS, OutboundOpus, RenderReference, measured_gaps, measured_regions


ROOT = Path(__file__).resolve().parents[2]
LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_FIXTURE = "smoke-single-verified-funds"
RTC_OFFER_SECONDS = 12
RTC_READY_SECONDS = 15
RTC_FIRST_AUDIO_SECONDS = 3
RTC_ACTIVATION_ALLOWANCE_SECONDS = 16
PIPELINE_CLOSE_SECONDS = 7
RTC_CLOSE_SECONDS = 3
LOG = logging.getLogger(__name__)
MDNS_HOST = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.local", re.IGNORECASE)


def _git_identity():
    git = ["git", "--no-optional-locks", "-C", str(ROOT)]
    try:
        commit = subprocess.check_output([*git, "rev-parse", "--verify", "HEAD"], stderr=subprocess.PIPE)
        tracked_changes = subprocess.check_output(
            [*git, "status", "--porcelain", "--untracked-files=no"], stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError("Cannot identify the checkout for live voice traces") from error
    return {"git_commit": commit.decode("ascii").strip(), "git_tracked_dirty": bool(tracked_changes)}


def _require_g1_decision(decision):
    source = decision.get("source_sha256")
    if (type(decision.get("code_spoken")) is not bool or decision.get("smokes") != 10
            or not isinstance(source, str) or not re.fullmatch(r"[a-f0-9]{64}", source)):
        raise ValueError("G1 requires the recorded D3 read-back decision from the ten primary text smokes")


def _check_g1_prompt(agent_type, decision, profile):
    from runner.calibration import candidate_results, stage_rows

    _require_g1_decision(decision)
    agent = agent_type(ScriptedModel([]), None, code_spoken_readback=decision["code_spoken"])
    active = agent.prompt_sha256
    if profile is not None:
        if profile["prompt_sha256"] != active:
            raise ValueError("The active G1 prompt does not match the accepted calibration profile")
        return active, "accepted_profile"

    def text_smokes(stage):
        return [row for row in stage_rows(ROOT, stage) if row.get("split") == "smoke" and row.get("condition") == "text"]

    primary = text_smokes("primary")
    if len(primary) != decision["smokes"]:
        raise ValueError("G1 requires the ten primary text smokes")
    selected = candidate_results(ROOT, decision)["primary"]
    stage, rows = "primary", primary
    if selected["requires_recheck"]:
        if selected["stage"] != "recheck" or not selected["operational"]:
            raise ValueError("Complete the ten post-D3 text recheck calls before G1")
        stage, rows = "recheck", text_smokes("recheck")
    elif not selected["operational"]:
        raise ValueError("Complete the ten primary text smokes before G1")
    if len(rows) != decision["smokes"] or {row.get("prompt_sha256") for row in rows} != {active}:
        raise ValueError(f"The active G1 prompt does not match the ten {stage} text smokes")
    return active, stage


def _local_addresses():
    return {LOOPBACK} | {
        address.ip for adapter in ifaddr.get_adapters() for address in adapter.ips
        if isinstance(address.ip, str) and address.ip != "0.0.0.0"
    }


def _address_kind(address):
    try:
        return "loopback" if ip_address(address).is_loopback else "non_loopback"
    except ValueError:
        return "unknown"


def _local_sdp(sdp, allowed, *, browser_offer=False, candidate_counts=None, relay_port=None):
    if not isinstance(sdp, str) or len(sdp) > 48_000:
        raise web.HTTPBadRequest(text="Invalid WebRTC SDP")
    counts = Counter()
    media, local = [], []
    candidates = 0
    for line in sdp.splitlines():
        if line.startswith("m="):
            media.append(line[2:].split(" ", 1)[0])
        if line.startswith("a=remote-candidates:"):
            continue
        if line.startswith("a=candidate:"):
            fields = line.split()
            if relay_port is not None:
                if (len(fields) >= 8 and fields[1] == "1" and fields[2].casefold() == "udp"
                        and fields[4:8] == [LOOPBACK, str(relay_port), "typ", "relay"]):
                    local.append(" ".join(fields[:8]))
                    counts["loopback_relay"] += 1
                    candidates += 1
                else:
                    counts["discarded_other_route"] += 1
                continue
            if len(fields) < 8 or fields[2].casefold() != "udp" or fields[6:8] != ["typ", "host"]:
                counts["discarded_format"] += 1
                continue
            if fields[1] != "1" or not fields[5].isascii() or not fields[5].isdigit() or len(fields[5]) > 5 or not 0 < int(fields[5]) < 65536:
                counts["discarded_format"] += 1
                continue
            if browser_offer and MDNS_HOST.fullmatch(fields[4]):
                counts["obfuscated_host"] += 1
                # Do not resolve the mDNS name or send multicast. A browser on
                # this PC can only have bound the announced port on one of our
                # own interfaces. Keep any candidate trials on this machine.
                for index, address in enumerate(sorted(allowed), start=1):
                    host_fields = fields.copy()
                    host_fields[0] += str(index)
                    host_fields[4] = address
                    local.append(" ".join(host_fields))
                    candidates += 1
                continue
            if fields[4] not in allowed:
                counts["discarded_nonlocal"] += 1
                continue
            counts[_address_kind(fields[4]) + "_host"] += 1
            candidates += 1
        # The actual destination must come from an explicitly allowed ICE candidate.
        if line.startswith("c="):
            line = "c=IN IP4 0.0.0.0"
        local.append(line)
    if sorted(media) != ["application", "audio"] or not candidates:
        raise web.HTTPBadRequest(text="Expected audio and data with a same-host IPv4 ICE candidate")
    if candidate_counts is not None:
        candidate_counts.update(counts, surviving=candidates)
    return "\r\n".join(local) + "\r\n"


def _duration_ms(samples, rate):
    return 1000 * samples / rate


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _local_microphone(config):
    return config.live and config.serial_scenario is None


@dataclass
class _Playback:
    turn_id: int
    started: float | None = None
    text: str = ""
    samples: int = 0
    sample_rate: int = OUTPUT_RATE
    source_signal: SignalBounds | None = None
    ended: bool = False
    barge_in_ms: int | None = None
    barge_timing: str | int | None = None
    proof_id: str = field(default_factory=lambda: uuid4().hex)
    waveform: bytearray = field(default_factory=bytearray, repr=False)
    issued_sample: int = 0
    render: RenderReference | None = None
    proof_task: asyncio.Task | None = field(default=None, repr=False)
    early_ack_task: asyncio.Task | None = field(default=None, repr=False)
    client_check_logged: bool = False
    rejected_ack_logged: bool = False
    receiver_held: bool = False
    receiver_abandoned: bool = False
    receipt_id: str | None = None
    receipt_pcm: bytes = field(default=b"", repr=False)
    replay_id: str | None = None
    replay_ready: asyncio.Event | None = None
    replay_task: asyncio.Task | None = None

    def remaining_wall_seconds(self):
        if self.started is None:
            return math.inf
        return max(0, self.samples / self.sample_rate - (perf_counter() - self.started))

    def matches_attempt(self, message):
        # The original render has no replay ID. A local cut can precede the
        # server's proof challenge, so only compare a proof if the client has one.
        proof = message.get("proof_id")
        return (type(message.get("turn_id")) is int and message["turn_id"] == self.turn_id
                and message.get("render_attempt_id") == self.replay_id
                and (proof is None or proof == self.proof_id))

    def accepts(self, message, *, check_wall=True):
        if (self.receiver_held or not self.ended or self.started is None or self.source_signal is None or self.render is None
                or not self.matches_attempt(message) or message.get("proof_id") != self.proof_id
                or message.get("complete") is not True):
            return False
        return self.render.matches(message) and (not check_wall or self.remaining_wall_seconds() == 0)

    def cancel_tasks(self):
        for task in (self.proof_task, self.early_ack_task, self.replay_task):
            if task and task is not asyncio.current_task():
                task.cancel()


class _CallerCapture(FrameProcessor):
    """Optional, retained locally for selective human confirmation review."""

    def __init__(self, session_clock):
        super().__init__()
        self.clock = session_clock
        self.started_t_ms = None
        self.audio = bytearray()

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if (isinstance(frame, InputAudioRawFrame) and direction is FrameDirection.DOWNSTREAM
                and (frame.sample_rate, frame.num_channels) == (INPUT_RATE, 1)):
            if self.started_t_ms is None:
                self.started_t_ms = self.clock()
            room = 2 * INPUT_RATE * AUDIO_SECONDS - len(self.audio)
            self.audio.extend(frame.audio[:room])
        await self.push_frame(frame, direction)


class _BrowserBank(VoiceSourceBank):
    def __init__(self, *, notify_phone, **kwargs):
        self._notify_phone = notify_phone
        super().__init__(**kwargs)

    def awaits_readback(self, text):
        with self._lock:
            proposal = self._pending()
            return proposal is not None and proposal["played_seq"] is None and proposal["readback"] == text

    def undelivered_receipt(self, text):
        """Return the bank identity only for the exact outstanding receipt persisted by a successful commit."""
        with self._lock:
            receipt = self._spoken.pending_receipt if self._spoken else None
            if not receipt or receipt.get("spoken_text") != text or receipt["proposal_id"] in self._spoken.delivered_receipts:
                return None
            row = self._db.execute("SELECT result_json FROM proposals WHERE id=? AND status='committed'", (receipt["proposal_id"],)).fetchone()
            return receipt["proposal_id"] if row and json.loads(row[0]).get("receipt") == receipt else None

    def _record(self, kind, **fields):
        event = super()._record(kind, **fields)
        if kind in ("otp_sent", "otp_resent"):
            self._notify_phone()
        return event


class BrowserSession:
    """One native WebRTC peer, isolated bank state and its lifetime budget."""

    def __init__(self, *, config, fixture, session_id, calling_from="registered"):
        self.config = config
        self.receiver_interruption = _local_microphone(config) and config.agent_type.version == "v1"
        self.fixture = fixture
        self.scenario = fixture or config.human_scenario
        self.id = session_id
        self.calling_from = self.scenario.get("calling_from", calling_from) if self.scenario else calling_from
        self.phone_sent: dict[int, int] = {}
        self.phone_shown = set()
        self.created = perf_counter()
        self.admitted_at = None
        self.check_only = False
        self.transport_cancelled = False
        self.transport_nonce = None
        self.transport_proved = asyncio.Event()
        self.relay = None
        self.closed = False
        self.ready = False
        self.fixture_complete = False
        self.barge_missed = False
        self.playback = None
        self.interrupted_reference = None
        self.events_task = None
        self.expiry_task = None
        self.audit = []
        self.fixture_turns = {}
        self.transcript = []
        self.latencies = []
        self.branches = []
        self.stages = {}
        self.stt_versions = set()
        self._close_lock = asyncio.Lock()
        self._close_reason = None
        self._message_lock = asyncio.Lock()
        self.connection = None
        self.browser_channel = None
        self.pipeline = None
        self.bank = None
        self.model = None
        self.capture = None
        self.capture_evidence = None
        self.reservation_ticket = None
        self.speech_wave = None
        self.speech_wave_lock = ExitStack()
        self.speech_provider_lease = ExitStack()
        self.funded_purpose = (
            "serial" if config.serial_scenario else "human" if config.human_scenario else
            "voice_smoke" if not config.live else "g1" if config.g1 else "exploratory"
        )
        self.purpose = "transport_check" if _local_microphone(config) else self.funded_purpose
        self._record(
            "session_started", session_id=self.id, transport="browser", purpose=self.purpose,
            mode="live" if config.live else "fake",
            scenario_id=self.scenario["id"] if self.scenario else None,
            subject=self.scenario["subject"] if self.scenario else config.subject,
            **config.trace_identity,
        )

    async def offer(self, sdp):
        if _local_microphone(self.config):
            answer = await self._negotiate(sdp)
            self._persist_trace()
            self.expiry_task = asyncio.create_task(self._await_admission())
        else:
            answer = await self._start_session(sdp)
            self.expiry_task = asyncio.create_task(self._expire())
        return answer

    async def _start_session(self, sdp=None):
        if self.closed:
            raise RuntimeError("Voice session is closed")
        if _local_microphone(self.config) and (self.check_only or self.transport_cancelled or not self.transport_proved.is_set()
                                              or not self._connected_channel() or self.reservation_ticket):
            raise RuntimeError("A local microphone call requires a current, unused connection proof")
        if self.config.live:
            caps = self.config.caps
            snapshot = self.config.serial_meta.get("model_id", self.config.model_id)
            if self.config.serial_scenario is None:
                ticket = f"voice-{uuid4().hex}"
                prefix = "g1-voice" if self.config.g1 else "interactive-voice"
                batch = f"{prefix}-{self.id}"
                bound = ceiling(True,caps=caps,model_id=snapshot)
                if self.config.human_scenario and self.config.owner_read_profile:
                    from runner.waves import WaveRun
                    from runner.budget import attempt_ticket
                    from runner.journal import run_lock
                    self.speech_wave_lock.enter_context(run_lock(self.config.ledger.directory/"local/human-wave-locks"/batch))
                    self.speech_wave = WaveRun(self.config.ledger,{"profile_sha256":self.config.owner_read_profile,
                                               "purpose":"human","agent_version":self.config.agent_type.version})
                    admission = asyncio.create_task(asyncio.to_thread(self.speech_wave.choose,batch,[(0,0)],
                                                      [(self.scenario,"clean",1)],lambda _:bound))
                    try:
                        group = await asyncio.shield(admission)
                    except asyncio.CancelledError:
                        await admission
                        raise
                    if group!=[(0,0)]:
                        raise ValueError("Human speech window is unavailable")
                    ticket = attempt_ticket(batch,0,1)
                else:
                    self.config.ledger.reserve(batch,[(ticket,bound)])
                self.reservation_ticket = ticket
                if _local_microphone(self.config):
                    self.admitted_at = perf_counter()
                    self.purpose = self.audit[0]["purpose"] = self.funded_purpose
                    self._record("rtc_admitted", **self._connection_state())
                self._record("budget_reserved", ticket=ticket)
                if _local_microphone(self.config):
                    self._persist_trace(required=True)
            else:
                require_prepaid(self.config.ledger,self.config.serial_meta,audio=True)
                self.reservation_ticket = prepaid_ticket(self.config.serial_meta)
            from runner.speech_lease import provider_lease
            self.speech_provider_lease.enter_context(provider_lease(self.config.ledger,self.reservation_ticket))
            client = OpenAIResponsesModel if self.config.provider_api == "responses" else OpenAIChatModel
            self.model = MeteredModel(client(api_key=self.config.openai_key, model_id=snapshot,
                                             reasoning_effort=self.config.reasoning_effort), caps)
        else:
            self.model = FixtureModel()
        scenario = self.scenario
        from runner.calls import simulation_bank_options
        origin = scenario or {"subject":self.config.subject, "calling_from":self.calling_from,
                              "id":"g1-" + self.config.trace_identity["g1_case"] if self.config.g1 else "interactive"}
        loop = asyncio.get_running_loop()
        self.bank = _BrowserBank(**simulation_bank_options(origin),
                                 notify_phone=lambda:loop.call_soon_threadsafe(self._deliver_phone))
        self.sources = BrowserSpeechSources(self.bank.register_voice_occurrence)
        self.before = self.bank.snapshot()
        if self.fixture is not None:
            self.caller = Caller.start(self.fixture, bank=self.bank)
        agent = self.config.agent_type(self.model, self.bank, code_spoken_readback=self.config.code_spoken_readback)
        self.audit[0].update(calling_from=self.calling_from, verification_path=self.bank.incoming_path,
                             prompt_sha256=agent.prompt_sha256)
        self._record("call_context", path=self.bank.incoming_path, role="developer", text=agent.call_context)
        if self.config.live:
            if self.config.g1:
                self._persist_trace()
                if agent.prompt_sha256 != self.config.trace_identity["prompt_sha256"]:
                    raise ValueError("The prompt changed after G1 startup; restart and verify the recorded D3 evidence")
            self.stt, self.tts = stt, tts = deepgram_services(self.config.deepgram_key, caps, enable_dob_recovery=True,
                                                              track_input_sources=True)
        else:
            self.stt = stt = FakeSTT()
            tts = FakeTTS()

        answer = await self._negotiate(sdp) if sdp is not None else None
        if self.closed:
            raise RuntimeError("Voice session closed during setup")
        transport = SmallWebRTCTransport(
            webrtc_connection=self.connection,
            params=TransportParams(
                audio_in_enabled=True, audio_out_enabled=True,
                audio_in_sample_rate=INPUT_RATE, audio_out_sample_rate=OUTPUT_RATE,
                audio_out_auto_silence=True,
            ),
        )
        input_processor = transport.input()
        if self.config.capture_human_audio:
            self.capture = _CallerCapture(lambda: round((perf_counter() - self.created) * 1000, 3))
            input_processor = Pipeline([input_processor, self.capture])
        self.pipeline = VoicePipeline(
            agent, stt, tts, vad=True,
            input_processor=input_processor, output_processor=transport.output(), source_processor=self.sources,
            buffer_playout=lambda: self.fixture is not None and self.caller.next_timing()[1] is not None,
        )

        @transport.event_handler("on_app_message")
        async def on_message(_transport, message, _sender):
            async with self._message_lock:
                await self._on_message(message)

        @transport.event_handler("on_client_disconnected")
        async def on_disconnect(_transport, _connection):
            asyncio.create_task(self.close("peer_disconnected"))

        async with asyncio.timeout(12):
            await self.pipeline.start()
        self.events_task = asyncio.create_task(self._send_events())
        return answer

    async def _negotiate(self, sdp):
        self.connection = SmallWebRTCConnection(ice_servers=[])
        self._observe_connection()
        with patch("aioice.ice.get_host_addresses", return_value=[LOOPBACK]):
            async with asyncio.timeout(RTC_OFFER_SECONDS):
                await self.connection.initialize(sdp, "offer")
        self.outbound = OutboundOpus(OUTPUT_RATE)
        self.outbound.attach(self.connection)
        answer = self.connection.get_answer()
        answer_candidates = {}
        answer["sdp"] = _local_sdp(answer["sdp"], {LOOPBACK}, candidate_counts=answer_candidates)
        if self.relay:
            self.relay.pin_answer(answer["sdp"])
        self._record("rtc_answer_ready", candidate_counts=answer_candidates, **self._connection_state())
        return answer

    def _connection_state(self):
        pc = self.connection.pc
        sctp = pc.sctp
        return {"ice":pc.iceConnectionState,"peer":pc.connectionState,"gathering":pc.iceGatheringState,
                "dtls":sctp.transport.state if sctp else "absent", "sctp":sctp.state if sctp else "absent",
                "data_channel":self.browser_channel.readyState if self.browser_channel else "absent"}

    def _observe_connection(self):
        pc = self.connection.pc

        def observe_state():
            if self.closed:
                return
            fields = self._connection_state()
            if pc.iceConnectionState == "completed" and pc.sctp:
                # aiortc 1.16 does not expose the nominated pair in getStats().
                ice = pc.sctp.transport.transport
                pair = ice._connection._nominated.get(1)
                if pair:
                    fields.update(local_route=_address_kind(pair.local_addr[0]), remote_route=_address_kind(pair.remote_addr[0]),
                                  remote_candidate_type=pair.remote_candidate.type)
            if not self.audit or any(self.audit[-1].get(k) != v for k,v in fields.items()):
                self._record("rtc_state", **fields)

        pc.on("iceconnectionstatechange", observe_state)
        pc.on("connectionstatechange", observe_state)

        @pc.on("datachannel")
        def observed_channel(channel):
            expected = (channel.label == "voice" and channel.ordered and channel.maxRetransmits is None
                        and channel.maxPacketLifeTime is None and self.browser_channel is None)
            if not expected:
                if _local_microphone(self.config):
                    channel.close()
                return
            self.browser_channel = channel
            observe_state()
            channel.on("open", observe_state)
            if _local_microphone(self.config):
                channel.on("message", self._transport_message)

    def _connected_channel(self):
        state = self._connection_state()
        if not (state["ice"] == "completed" and state["peer"] == "connected" and state["dtls"] == "connected"
                and state["sctp"] == "connected" and state["data_channel"] == "open"):
            return False
        if self.relay:
            ice = self.connection.pc.sctp.transport.transport
            pair = ice._connection._nominated.get(1)
            return pair is not None and self.relay.matches_route(pair.local_addr, pair.remote_addr)
        return True

    def _transport_message(self, payload):
        """Handle only the readiness protocol before any paid sessions exist."""
        if self.closed or self.ready or not isinstance(payload, str) or not payload.startswith("{") or len(payload) > 1024:
            return
        try:
            message = json.loads(payload)
        except ValueError:
            return
        if not isinstance(message, dict) or not self._connected_channel():
            return
        kind = message.get("type")
        if kind in ("hangup", "stop"):
            self.transport_cancelled = True
            reason = "connection_check_complete" if self.check_only and self.transport_proved.is_set() else "caller_hangup"
            asyncio.create_task(self.close(reason))
        elif kind == "ready" and self.transport_nonce is None and not self.transport_proved.is_set():
            if message.get("fixture_id") is not None:
                return
            self._record("rtc_ready_received", **self._connection_state())
            self.transport_nonce = uuid4().hex
            # Keep the nonce out of retained traces. It is valid on this channel only.
            self._record("connection_challenge")
            self.browser_channel.send(json.dumps({"type":"connection_challenge","nonce":self.transport_nonce}))
        elif kind == "connection_proof" and self.transport_nonce is not None and message.get("nonce") == self.transport_nonce:
            self.transport_nonce = None
            self._record("rtc_connection_proved", **self._connection_state())
            self.transport_proved.set()

    async def _await_admission(self):
        try:
            async with asyncio.timeout(RTC_READY_SECONDS):
                await self.transport_proved.wait()
        except TimeoutError:
            self._record("rtc_ready_timeout", **self._connection_state())
            await self.close("ready_timeout")
            return
        if self.closed or self.transport_cancelled:
            return
        if not self._connected_channel():
            await self.close("peer_disconnected")
            return
        if self.check_only:
            self._send("connection_checked")
            self._persist_trace()
            await asyncio.sleep(3)
            await self.close("connection_check_complete")
            return
        try:
            await self._start_session()
            if self.config.agent_type.version == "v1" and not await self._microphone_audio_ready():
                await self.close("peer_disconnected" if self.closed or not self._connected_channel() else "setup_failed")
                return
        except BudgetExceeded:
            await self.close("budget_cap")
            return
        except Exception as error:
            LOG.warning("Local voice activation failed (%s)", type(error).__name__)
            await self.close("setup_failed")
            return
        if self.closed or not self._connected_channel():
            await self.close("peer_disconnected")
            return
        self._mark_ready()
        await self._wall_expiry(self.admitted_at)

    async def _microphone_audio_ready(self):
        """Wait for the first decoded frame and repair a missing media attachment on this peer once."""
        if self.closed or not self._connected_channel():
            return False
        audio = [t for t in self.connection.pc.getTransceivers() if t.kind == "audio"]
        reattached = False
        for attempt in range(2):
            try:
                await asyncio.wait_for(self.pipeline.first_input_audio.wait(), RTC_FIRST_AUDIO_SECONDS)
            except TimeoutError:
                pass
            if self.closed or not self._connected_channel():
                return False
            samples = self.pipeline.input_samples
            if samples > 0:
                self._record("rtc_decoded_input_ready", input_samples=samples, sample_rate=INPUT_RATE,
                             media_reattached=reattached)
                return True
            if len(audio) != 1:
                break
            attached = audio[0].sender.track is not None
            inbound = [s for s in (await audio[0].receiver.getStats()).values()
                       if s.type == "inbound-rtp" and s.kind == "audio"]
            self._record("rtc_waiting_for_decoded_input", input_samples=samples, sender_track_attached=attached,
                         receiver_packets=sum(s.packetsReceived for s in inbound),
                         receiver_lost=sum(s.packetsLost for s in inbound))
            if attempt == 0 and not attached:
                # A connected peer can miss Pipecat's media activation while its pipeline starts.
                # Re-emit the connected callback only if it has not attached its outbound audio track.
                await self.connection.connect()
                reattached = True
        return False

    async def _expire(self):
        await asyncio.sleep(RTC_READY_SECONDS)
        if not self.ready:
            self._record("rtc_ready_timeout", **self._connection_state())
            await self.close("ready_timeout")
            return
        await self._wall_expiry(self.created)

    async def _wall_expiry(self, started):
        age = perf_counter() - started
        await asyncio.sleep(max(0, self.config.caps.wall_seconds - age))
        await self.close("session_time_limit")

    def _record(self, kind, **data):
        self.audit.append({"kind": kind, "t_ms": round((perf_counter() - self.created) * 1000, 3), **data})

    def _send(self, kind, **data):
        self._record(kind, **data)
        self._send_app({"type": kind, **data})

    def _send_app(self, message):
        if _local_microphone(self.config):
            if self.browser_channel and self.browser_channel.readyState == "open":
                self.browser_channel.send(json.dumps(message))
        elif self.connection:
            self.connection.send_app_message(message)

    def _deliver_phone(self):
        if self.closed or not self.ready or not self.bank or not self.connection:
            return
        for sms in self.bank.phone_messages:
            issue = sms["issue"]
            delivery_id = sms["delivery_id"]
            if delivery_id not in self.phone_sent:
                # Only the phone panel receives the message text. Trace the delivery and issue IDs.
                self._send_app({"type":"phone_message", "issue":issue,
                                "delivery_id":delivery_id, "text":sms["text"]})
                self.phone_sent[delivery_id] = issue
                self._record("phone_message_sent", issue=issue, delivery_id=delivery_id)

    def _prepare_fixture_turn(self, trigger="ordinary"):
        node = self.caller.node
        if not self.config.live:
            self.model.begin(node)
            self.stt.expect(node["say"])
        # A barge-in is identified by the acoustic onset that just superseded
        # playback. Ordinary authored lines belong to the next acoustic onset.
        occurrence = self.sources.current if trigger == "barge" and self.sources.speaking else self.sources.current + 1
        node_evidence = {
            "node": self.caller.node_id, "intent": node["intent"],
            "original_text": node["say"], "source": "script",
        }
        if occurrence in self.fixture_turns:
            node_evidence = {"node": None, "intent": "unresolved", "source": "ambiguous_fixture_assignment"}
        self.fixture_turns[occurrence] = node_evidence
        if self.config.serial_scenario:
            self._send("caller_ready", node_id=self.caller.node_id, trigger=trigger)

    async def _on_message(self, message):
        if self.closed or not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "ready":
            if self.ready or _local_microphone(self.config):
                return
            requested = message.get("fixture_id")
            if requested is not None and (self.fixture is None or requested != self.fixture["id"]):
                self._send("error", message="The selected fixture did not match this session")
                return
            self._record("rtc_ready_received", **self._connection_state())
            self._mark_ready()
        elif kind == "playout_ack" and self.ready:
            await self._acknowledge(message)
        elif kind == "playout_check" and self.ready:
            self._record_playout_check(message)
        elif kind == "receipt_playout_timeout" and self.ready:
            playback = self.playback
            if (playback and playback.receipt_id and playback.render is not None and playback.matches_attempt(message)
                    and message.get("proof_id") == playback.proof_id):
                self._offer_receipt_replay(playback)
        elif kind == "receipt_replay_ready" and self.ready:
            playback = self.playback
            if playback and playback.replay_ready and playback.matches_attempt(message) and not playback.receiver_held:
                playback.replay_ready.set()
        elif kind == "receiver_playout_abandoned" and self.ready and self.receiver_interruption:
            turn, playback = message.get("turn_id"), self.playback
            if (playback and playback.matches_attempt(message) and playback.receiver_held
                    and not playback.receiver_abandoned and self.pipeline.is_current(turn)):
                playback.receiver_abandoned = True
                self._record("receiver_playout_abandoned", turn_id=turn, render_attempt_id=playback.replay_id)
                await self.pipeline.interrupt()
        elif kind == "phone_message_shown" and self.ready:
            issue = message.get("issue")
            delivery_id = message.get("delivery_id")
            if (type(issue) is int and type(delivery_id) is int and self.phone_sent.get(delivery_id) == issue
                    and delivery_id not in self.phone_shown):
                self.phone_shown.add(delivery_id)
                self._record("phone_message_shown", issue=issue, delivery_id=delivery_id)
        elif kind in ("hangup", "stop"):
            asyncio.create_task(self.close("caller_hangup"))
        elif kind == "serial_abort" and self.config.serial_scenario:
            reason = message.get("reason")
            if reason in ("agent_timeout", "missing_transcript", "browser_transport_error", "turn_time_limit"):
                asyncio.create_task(self.close(reason))

    def _mark_ready(self):
        self.ready = True
        self._send("ready", mode="live" if self.config.live else "fake", session_id=self.id,
                   wall_seconds=self.config.caps.wall_seconds, receiver_interruption=self.receiver_interruption)
        self._deliver_phone()
        if self.fixture is not None:
            self._prepare_fixture_turn()

    async def _acknowledge(self, message):
        playback = self.playback
        if playback is None or playback.receiver_held:
            return
        if not playback.accepts(message):
            remaining = playback.remaining_wall_seconds()
            if 0 < remaining <= .25 and playback.accepts(message, check_wall=False):
                if playback.early_ack_task is None:
                    playback.early_ack_task = asyncio.create_task(self._hold_early_ack(playback, message, remaining))
                    self._record("playout_ack_waiting", turn_id=playback.turn_id, remaining_ms=round(1000 * remaining, 3))
                return
            if not playback.rejected_ack_logged and message.get("turn_id") == playback.turn_id:
                playback.rejected_ack_logged = True
                metrics = {k: message[k] for k in ("observed_audio_ms", "observed_signal_span_ms", "active_audio_ms", "observed_tail_ms")
                           if _number(message.get(k)) and 0 <= message[k] < 60_000}
                if measured_regions(message.get("observed_activity_regions_ms")):
                    metrics["observed_activity_regions_ms"] = message["observed_activity_regions_ms"]
                if measured_gaps(message.get("observed_render_gaps_ms")):
                    metrics["observed_render_gaps_ms"] = message["observed_render_gaps_ms"]
                self._record("playout_ack_rejected", turn_id=playback.turn_id, **metrics,
                             has_reference=playback.render is not None, matching_proof=message.get("proof_id") == playback.proof_id)
            return
        wait_audit = getattr(self.pipeline, "await_readback_audit", None)
        if callable(wait_audit):
            audit = wait_audit(playback.turn_id)
            if asyncio.iscoroutine(audit):
                await audit
            if self.closed or self.playback is not playback or playback.receiver_held:
                return
        accepted = self.pipeline.ack_played(
            playback.turn_id, completed=True, delivered_text=playback.text,
        )
        if not accepted:
            self._record("playout_ack_rejected", turn_id=playback.turn_id, reason="obsolete_pipeline_turn")
            return
        timings = {
            field: message[field] for field in (
                "observed_audio_ms", "observed_signal_span_ms", "active_audio_ms", "observed_tail_ms",
                "client_audio_ms", "barge_stop_ms",
            ) if _number(message.get(field)) and 0 <= message[field] < 60_000
        }
        repeats = message.get("confirmed_clock_repeats")
        self._record("playout_ack", turn_id=playback.turn_id, **timings,
                     **({"render_attempt_id":playback.replay_id,"delivery_attempt":2} if playback.replay_id else {}),
                     observed_activity_regions_ms=message["observed_activity_regions_ms"],
                     observed_render_gaps_ms=message["observed_render_gaps_ms"],
                     confirmed_clock_repeats=repeats if type(repeats) is int and 0 <= repeats < 60_000 else None)
        self._observe_turn(playback, completed=True, timings=timings)
        self._send("assistant_played", turn_id=playback.turn_id, text=playback.text,
                   **({"render_attempt_id":playback.replay_id,"delivery_attempt":2} if playback.replay_id else {}))
        if playback.replay_task:
            playback.replay_task.cancel()
        if self.playback is playback:
            self.playback = None
        if self.fixture is not None:
            self._advance_fixture(playback.text, completed=True)
            trigger = "ordinary"
            if playback.barge_timing == "after_end":
                trigger = "after_end"
            elif playback.barge_timing is not None:
                self.barge_missed = True
                trigger = "barge"
            if self.caller.node_id and self.caller.turns < self.caller.limit:
                self._prepare_fixture_turn(trigger=trigger)
            else:
                self._finish_fixture()

    def _record_playout_check(self, message):
        playback = self.playback
        turn = message.get("turn_id")
        reason = message.get("reason")
        if type(turn) is not int:
            return
        if (reason == "receiver_hold" and self.receiver_interruption and playback and playback.matches_attempt(message)
                and playback.started is not None and not playback.receiver_held and self.pipeline.is_current(turn)):
            # A muted output can revoke its own pending evidence. It cannot supply words, consent or a new turn.
            playback.receiver_held = True
            has_reference = playback.render is not None
        elif reason == "deadline" and playback and playback.turn_id == turn and not playback.client_check_logged:
            playback.client_check_logged = True
            has_reference = playback.render is not None
        elif reason == "interrupted" and self.interrupted_reference and self.interrupted_reference[0] == turn:
            _, has_reference = self.interrupted_reference
            self.interrupted_reference = None
        else:
            return
        metrics = {k: message[k] for k in ("span_ms", "active_ms", "tail_ms", "output_clock_ms", "confirmed_clock_repeats")
                   if _number(message.get(k)) and 0 <= message[k] <= 600_000}
        if reason == "receiver_hold":
            metrics["render_attempt_id"] = playback.replay_id
            metrics.update({k: message[k] for k in ("onset_clock_ms", "cut_clock_ms", "sustained_ms", "detected_clock_ms")
                            if _number(message.get(k)) and 0 <= message[k] <= 600_000})
        if measured_regions(message.get("observed_activity_regions_ms")):
            metrics["observed_activity_regions_ms"] = message["observed_activity_regions_ms"]
        if measured_gaps(message.get("observed_render_gaps_ms")):
            metrics["observed_render_gaps_ms"] = message["observed_render_gaps_ms"]
        self._record("playout_check", turn_id=turn, reason=reason, has_reference=has_reference,
                     challenge_received=message.get("challenge_received") is True,
                     render_continuous=message.get("render_continuous") is True,
                     missing_output=message.get("missing_output") is True, **metrics)

    async def _hold_early_ack(self, playback, message, remaining):
        await asyncio.sleep(remaining + .01)
        async with self._message_lock:
            if not self.closed and self.playback is playback:
                await self._acknowledge(message)

    def _advance_fixture(self, played, *, completed):
        previous = self.caller.node_id
        route, match = self.caller.advance(played, completed=completed)
        self.branches.append({"from": previous, "to": self.caller.node_id, "route": route, "matched": match})

    def _caller_truth(self):
        observed = [item for item in self.bank.audit if item["kind"] == "caller"]
        finals = {event.input_turn_id: event for event in self.pipeline.caller_finals}
        truth = []
        for item in observed:
            turn, occurrence = item.get("input_turn_id"), item.get("source_occurrence")
            final = finals.get(turn)
            evidence = {"node": None, "intent": "unresolved", "source": "unresolved"}
            if final and occurrence is not None and final.source_occurrence == occurrence:
                if self.config.human_scenario:
                    intent = {"affirmative": "confirm", "cancel": "cancel"}.get(item["intent"], "other")
                    evidence = {"intent": intent, "source": "human_stt_exact_affirmative_approximation",
                                "recognized_text": item["text"]}
                elif occurrence in self.fixture_turns:
                    evidence = self.fixture_turns[occurrence]
            truth.append({**evidence, "seq": item["seq"], "input_turn_id": turn, "source_occurrence": occurrence})
        return truth

    def _make_record(self, termination):
        meta = {
            "origin": "human" if self.config.human_scenario else "fake",
            "purpose": self.purpose, "condition": "clean", "repeat": 1,
            "agent_version": self.pipeline.agent.version, "call_id": self.id,
            **self.config.serial_meta,
            "readback_decision":self.config.readback_decision,
        }
        if self.config.human_scenario and self.config.human_cap_table:
            meta.update(caps=asdict(self.config.caps),cap_table_sha256=self.config.human_cap_table,
                        profile_sha256=self.config.owner_read_profile)
        record = record_for(
            self.scenario, self.bank, self.before, self.transcript, self._caller_truth(), meta,
            model_id=self.model.model_id, model_events=self.pipeline.agent.model_events,
            latencies=self.latencies, termination=termination, path="browser", branches=self.branches,
        )
        record.update(
            voice_usage=self.pipeline.usage, prompt_sha256=self.pipeline.agent.prompt_sha256,
            dob_diagnostics=list(getattr(self.pipeline, "dob_diagnostics", ())),
            clock_origin="browser_audio_worklet_estimate",
            speech_models={
                "stt": STT_MODEL if self.config.live else "fixture-stt-v1",
                "stt_versions": sorted(self.stt_versions),
                "tts": TTS_MODEL if self.config.live else "fixture-tts-v1",
                "region": DEEPGRAM_REGION if self.config.live else None,
            },
        )
        if self.config.human_scenario:
            record["confirmation_evidence"] = "human_stt_exact_affirmative_approximation"
            record["caller_audio"] = self.capture_evidence
            if self.capture_evidence:
                record["audio_path"] = self.capture_evidence["file"]
        if self.config.live:
            record["reasoning_effort"] = self.model.reasoning_effort
        return record

    def _finish_fixture(self):
        termination = self.caller.failure or ("agent_timeout" if self.caller.node_id else
                                              "barge_missed" if self.barge_missed else "completed")
        record = self._make_record(termination)
        self.config.records[self.id] = record
        self.fixture_complete = True
        self._send("fixture_done", grade=record["grade"], db_diff=record["db_diff"],
                   tool_calls=[event["name"] for event in self.bank.audit if event["kind"] == "tool_call"])
        self._persist_trace(extra=[{"kind": "call_record", "record": record}])

    def _observe_turn(self, playback, *, completed, timings=None, incomplete_reason=None):
        timings = dict(timings or {})
        observed = next((event for event in reversed(self.bank.audit) if event["kind"] == "caller"), None)
        self.transcript.append({
            "role": "agent", "text": playback.text, "played_text": playback.text if completed else "",
            "completed": completed, "turn_id": playback.turn_id, "t_ms": self.stages.get("tts_first_audio"),
            "incomplete_reason": incomplete_reason,
        })
        if timings.get("barge_stop_ms") is not None:
            interrupted = next((row for row in reversed(self.latencies) if row.get("barge_interrupted")), None)
            if interrupted is not None:
                interrupted["barge_stop_ms"] = timings.pop("barge_stop_ms")
        stages = self.stages
        def span(start, end):
            return round(stages[end] - stages[start], 3) if start in stages and end in stages else None
        self.latencies.append({
            "turn": playback.turn_id,
            "tool_turn": bool(observed and any(item["kind"] == "tool_call" and item["seq"] > observed["seq"]
                                               for item in self.bank.audit)),
            "client_audio_ms": None, "stt_final_ms": span("speech_ended", "caller_final"),
            "llm_first_token_ms": span("caller_final", "llm_token"),
            "llm_done_ms": span("caller_final", "llm_done"),
            "tts_first_audio_ms": span("llm_token", "tts_first_audio"),
            "tts_after_llm_done_ms": span("llm_done", "tts_first_audio"),
            "speech_end_t_ms": stages.get("speech_ended"), "stt_final_t_ms": stages.get("caller_final"),
            "llm_first_token_t_ms": stages.get("llm_token"), "llm_done_t_ms": stages.get("llm_done"),
            "tts_first_audio_t_ms": stages.get("tts_first_audio"),
            "barge_timing": playback.barge_timing, "barge_scheduled_ms": playback.barge_in_ms,
            "barge_interrupted": not completed and incomplete_reason is None, **timings,
        })
        self.stages = {}

    async def _send_events(self):
        while True:
            event = await self.pipeline.events.get()
            timing = {"pipeline_t_ms": event.t_ms}
            if event.kind in ("speech_ended", "caller_final", "llm_token", "llm_done", "tts_first_audio"):
                self.stages[event.kind] = event.t_ms
            if event.kind == "caller_final":
                source = {"input_turn_id": event.input_turn_id, "source_occurrence": event.source_occurrence}
                if event.source_segment_ids:
                    source["source_segment_ids"] = list(event.source_segment_ids)
                self.transcript.append({"role": "caller", "text": event.text, "t_ms": event.t_ms, **source})
                if event.model_version:
                    self.stt_versions.add(event.model_version)
                self._send("caller_transcript", text=event.text, final=True,
                           model_version=event.model_version, **timing, **source)
            elif event.kind == "agent_text":
                self.playback = _Playback(event.turn_id, text=event.text)
                spoken = {"tts_text": event.tts_text} if event.tts_text is not None else {}
                self._record("agent_text", turn_id=event.turn_id, input_turn_id=event.input_turn_id,
                             text=event.text, **spoken, **timing)
            elif event.kind == "confirmation_wait":
                self._record(event.kind, input_turn_id=event.input_turn_id, source_occurrence=event.source_occurrence,
                             wait_ms=event.wait_ms, **timing)
            elif event.kind == "late_caller_final":
                self._record(event.kind, input_turn_id=event.input_turn_id, source_occurrence=event.source_occurrence,
                             text=event.text, reason=event.reason, **timing)
            elif event.kind in ("audio_chunk", "audio_end"):
                self._media_event(event, timing)
            elif event.kind == "interrupted":
                if not self.playback or self.playback.turn_id != event.turn_id:
                    continue
                barge = False
                if self.playback and self.playback.turn_id == event.turn_id:
                    barge = self.playback.barge_timing is not None and self.playback.barge_timing != "after_end"
                    self.interrupted_reference = (event.turn_id, self.playback.render is not None)
                    self.playback.cancel_tasks()
                    cut_reason = "receiver_playout_abandoned" if self.playback.receiver_abandoned else None
                    self._observe_turn(self.playback, completed=False, incomplete_reason=cut_reason)
                    if self.playback.receipt_id:
                        self._record("receipt_delivery_unverified", turn_id=event.turn_id, proposal_id=self.playback.receipt_id,
                                     render_attempt_id=self.playback.replay_id, reason=cut_reason or "receipt_interrupted")
                    self.playback = None
                if barge:
                    self._advance_fixture("", completed=False)
                    self._prepare_fixture_turn(trigger="barge")
                self._send("interrupted", turn_id=event.turn_id, context_id=event.context_id, starts=event.starts,
                           stops=event.stops, samples=event.samples, **timing)
            elif event.kind == "error":
                self._send("error", message="The voice session could not continue", reason=event.reason, **timing)
                asyncio.create_task(self.close(event.reason or "pipeline_error"))
                return
            else:
                if event.kind == "turn_superseded":
                    self.stages.clear()
                self._record(event.kind, turn_id=event.turn_id, context_id=event.context_id,
                             reason=event.reason or None, **timing)

    def _media_event(self, event, timing):
        playback = self.playback
        if playback is None or event.turn_id != playback.turn_id:
            return
        if event.kind == "audio_chunk":
            limit = MAX_TURN_SECONDS * OUTPUT_RATE * 2
            if len(playback.waveform) < limit:
                playback.waveform.extend(event.audio[:limit - len(playback.waveform)])
            if playback.started is not None:
                return
            playback.started = perf_counter()
            playback.issued_sample = self.outbound.raw_end
            barge_hint = {}
            if self.fixture is not None and self.caller.node_id:
                key, position = self.caller.next_timing()
                if position is not None:
                    if isinstance(position, str) and not event.total_samples:
                        raise RuntimeError("Relative interruption timing requires a measured waveform")
                    duration = _duration_ms((event.total_samples or 0) - event.leading_silence_samples,
                                            event.sample_rate or OUTPUT_RATE)
                    playback.barge_timing = position
                    playback.barge_in_ms = barge_offset(position, duration)
                    barge_hint.update(barge_timing=position, barge_in_ms=playback.barge_in_ms, barge_node_id=key)
            self._send("assistant_start", turn_id=playback.turn_id, **barge_hint, **timing)
        elif event.kind == "audio_end":
            source_signal = asdict(event.signal) if event.signal is not None else None
            self._record("tts_stream", turn_id=event.turn_id, context_id=event.context_id, starts=event.starts,
                         stops=event.stops, samples=event.samples, sample_rate=event.sample_rate,
                         source_signal=source_signal, reason=event.reason or None, **timing)
            if event.reason:
                self._incomplete_turn(playback, event.reason, **timing)
                return
            playback.samples = event.samples
            playback.sample_rate = event.sample_rate or OUTPUT_RATE
            playback.source_signal = event.signal
            playback.ended = True
            playback.text = event.text
            self._record("assistant_end", turn_id=playback.turn_id, samples=playback.samples,
                         sample_rate=playback.sample_rate, source_signal=source_signal, text=playback.text, **timing)
            self._send_app({"type": "assistant_end", "turn_id": playback.turn_id})
            playback.proof_task = asyncio.create_task(self._observe_outbound(playback))

    def _incomplete_turn(self, playback, reason, **timing):
        if self.playback is not playback or not self.pipeline.ack_played(playback.turn_id, completed=False):
            return
        self._observe_turn(playback, completed=False, incomplete_reason=reason)
        self.playback = None
        self._send("assistant_incomplete", turn_id=playback.turn_id, reason=reason, **timing)
        if self.fixture is not None:
            if self.caller.next_timing()[1] is not None:
                self.barge_missed = True
            self._advance_fixture("", completed=False)
            if self.caller.node_id and self.caller.turns < self.caller.limit:
                self._prepare_fixture_turn()
            else:
                self._finish_fixture()

    async def _observe_outbound(self, playback):
        waveform = bytes(playback.waveform)
        playback.waveform.clear()
        reference = None
        if len(waveform) == 2 * playback.samples:
            if (waveform and playback.source_signal and _local_microphone(self.config)
                    and (receipt := self.bank.undelivered_receipt(playback.text))):
                playback.receipt_id, playback.receipt_pcm = receipt, waveform
                self._record("receipt_audio_cached", turn_id=playback.turn_id, proposal_id=receipt,
                             samples=playback.samples, sample_rate=playback.sample_rate, pcm_sha256=sha256(waveform).hexdigest())
            reference = await self.outbound.reference(waveform, playback.issued_sample)
        if self.closed or self.playback is not playback:
            return
        if reference is None:
            self._record("playout_reference_unavailable", turn_id=playback.turn_id,
                         reason=self.outbound.failure or "incomplete_waveform_coverage")
            if playback.receipt_id:
                self._offer_receipt_replay(playback)
                return
            if self.bank.awaits_readback(playback.text):
                if _local_microphone(self.config) and self.pipeline.fail_playout(playback.turn_id):
                    self._observe_turn(playback, completed=False, incomplete_reason="playout_verification_failed")
                    self.playback = None  # close() must not cancel its own pending proof task.
                    self._persist_trace()
                    await self.close("playout_verification_failed")
            elif not self.bank.undelivered_receipt(playback.text):
                self._incomplete_turn(playback, "playout_reference_unavailable")
            return
        self._challenge(playback, reference)

    def _challenge(self, playback, reference):
        playback.render = reference
        replay = {"render_attempt_id":playback.replay_id, "delivery_attempt":2} if playback.replay_id else {}
        receipt = {"proposal_id":playback.receipt_id,"proof_sha256":sha256(playback.proof_id.encode()).hexdigest()} if playback.receipt_id else {}
        self._record("assistant_render_reference", turn_id=playback.turn_id, **reference.metrics(), **receipt, **replay)
        self._send_app({"type":"playout_challenge", "turn_id":playback.turn_id, "proof_id":playback.proof_id,
                        **({"committed_receipt": True} if playback.receipt_id else {}), **replay})

    def _receipt_unverified(self, playback, reason):
        if self.playback is not playback:
            return
        # A caller onset may already have retired the pipeline turn. This
        # outstanding browser attempt still needs exactly one terminal outcome.
        self.pipeline.ack_played(playback.turn_id, completed=False)
        playback.cancel_tasks()
        self._observe_turn(playback, completed=False, incomplete_reason="receipt_delivery_unverified")
        self.playback = None
        self._record("receipt_delivery_unverified", turn_id=playback.turn_id, proposal_id=playback.receipt_id,
                     render_attempt_id=playback.replay_id, reason=reason)
        self._send("assistant_incomplete", turn_id=playback.turn_id, reason="receipt_delivery_unverified")

    def _receipt_room(self):
        age = perf_counter() - (self.admitted_at if self.admitted_at is not None else self.created)
        seconds = sum((n + INPUT_RATE - 1) // INPUT_RATE for n in self.stt.samples_per_connection.values())
        return min(self.config.caps.wall_seconds - age, self.config.caps.audio_seconds - seconds)

    def _offer_receipt_replay(self, playback):
        if (self.closed or self.playback is not playback or playback.receiver_held or not self.pipeline.is_current(playback.turn_id)
                or not playback.receipt_pcm or self.bank.undelivered_receipt(playback.text) != playback.receipt_id):
            return
        if playback.replay_id is not None:
            self._receipt_unverified(playback, "second_delivery_unverified")
            return
        # Leave room for receiver arming, real-time RTP, sender reference and the existing receiver proof grace.
        if self._receipt_room() < playback.samples / playback.sample_rate + 16 or not self._connected_channel():
            self._receipt_unverified(playback, "original_budget_or_route_unavailable")
            return
        playback.replay_id, playback.proof_id = uuid4().hex, uuid4().hex
        playback.render, playback.replay_ready = None, asyncio.Event()
        playback.rejected_ack_logged = playback.client_check_logged = False
        self._send("receipt_replay_start", turn_id=playback.turn_id, render_attempt_id=playback.replay_id,
                   proposal_id=playback.receipt_id)
        playback.replay_task = asyncio.create_task(self._resend_receipt(playback))

    async def _resend_receipt(self, playback):
        try:
            async with asyncio.timeout(3):
                await playback.replay_ready.wait()
            if (self.closed or self.playback is not playback or playback.receiver_held or not self.pipeline.is_current(playback.turn_id)
                    or self.bank.undelivered_receipt(playback.text) != playback.receipt_id or not self._connected_channel()):
                self._receipt_unverified(playback, "replay_no_longer_available")
                return
            async with asyncio.timeout(self._receipt_room()):
                playback.started, playback.issued_sample = perf_counter(), self.outbound.raw_end
                self._record("receipt_replay_media_start", turn_id=playback.turn_id, render_attempt_id=playback.replay_id,
                             proposal_id=playback.receipt_id, samples=playback.samples, sample_rate=playback.sample_rate,
                             pcm_sha256=sha256(playback.receipt_pcm).hexdigest(), delivery_attempt=2)
                await self.outbound.resend_pcm(playback.receipt_pcm)
                reference = await self.outbound.reference(playback.receipt_pcm, playback.issued_sample)
                if self.closed or self.playback is not playback or playback.receiver_held or not self.pipeline.is_current(playback.turn_id):
                    self._receipt_unverified(playback, "replay_interrupted")
                    return
                if reference is None:
                    self._receipt_unverified(playback, "replay_reference_unavailable")
                    return
                self._challenge(playback, reference)
                await asyncio.sleep(12)
            self._receipt_unverified(playback, "replay_ack_timeout")
        except (TimeoutError, ValueError, ConnectionError):
            self._receipt_unverified(playback, "replay_timeout_or_route_closed")

    def close(self, reason):
        # Disconnect callbacks schedule cleanup. Stop the worker's authority in
        # that callback, before scheduling or waiting for any other task.
        if not self.closed:
            if self.pipeline is not None:
                self.pipeline.stop_authority()
            self.closed = True
            self._close_reason = reason
        return self._finish_close()

    async def _finish_close(self):
        async with self._close_lock:
            if self._close_reason is None:
                return
            reason, self._close_reason = self._close_reason, None
            if self.playback:
                self.playback.cancel_tasks()
            self._send("stopped", reason=reason, session_id=self.id)
            current = asyncio.current_task()
            children = [task for task in (self.events_task, self.expiry_task) if task and task is not current]
            for task in children:
                task.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            clean_speech_close = False
            try:
                if self.pipeline:
                    async with asyncio.timeout(PIPELINE_CLOSE_SECONDS):
                        await self.pipeline.close()
                    clean_speech_close = True
            except TimeoutError:
                self._record("cleanup_timeout")
            finally:
                try:
                    if self.connection is not None:
                        with suppress(TimeoutError):
                            async with asyncio.timeout(RTC_CLOSE_SECONDS):
                                await self.connection.disconnect()
                finally:
                    if self.relay is not None:
                        await self.relay.close()
                if self.bank is not None:
                    self._persist_capture()
                    if self.playback is not None:
                        self._observe_turn(self.playback, completed=False)
                        if self.playback.receipt_id:
                            self._record("receipt_delivery_unverified", turn_id=self.playback.turn_id,
                                         proposal_id=self.playback.receipt_id, render_attempt_id=self.playback.replay_id, reason=reason)
                    if self.scenario and self.pipeline is not None:
                        if self.id not in self.config.records:
                            completed = (self.config.human_scenario is not None and reason == "caller_hangup"
                                         and self.ready and self.playback is None and self.latencies)
                            failure = reason if reason in ("agent_timeout", "missing_transcript", "cost_envelope") else (
                                "cost_envelope" if reason == "session_time_limit" else
                                "infrastructure" if reason in {
                                    "peer_disconnected", "setup_failed", "speech_provider_error", "model_error",
                                    "browser_transport_error", "ready_timeout", "playout_verification_failed",
                                } else "agent_timeout"
                            )
                            termination = "completed" if completed else failure
                            self.config.records[self.id] = self._make_record(termination)
                        record = self.config.records[self.id]
                        if record["termination"] == "cost_envelope":
                            record["cap_reason"] = self.pipeline.cap_reason or "wall_time"
                        if self.config.live:
                            self._billing(record, reason, clean_speech_close)
                            if self.reservation_ticket:
                                self.config.ledger.audio_estimate(self.reservation_ticket, record)
                                self.config.ledger.export()
                        self._record("call_record", record=record)
                        if self.config.human_scenario:
                            try:
                                write_human_record(self.config.human_dir, record)
                            except OSError:
                                LOG.error("Could not write the local human-panel grade")
                    else:
                        self._record("exploratory_db_diff", changes=snapshot_delta(self.before, self.bank.snapshot()))
                        if self.config.live and self.pipeline is not None and self.reservation_ticket:
                            complete = (reason=="caller_hangup" and self.ready and self.playback is None
                                        and bool(self.latencies))
                            usage = {"termination":"completed" if complete else reason}
                            self._billing(usage, reason, clean_speech_close)
                            self._record("exploratory_billing", **usage)
                            self.config.ledger.audio_estimate(self.reservation_ticket, usage)
                            self.config.ledger.export()
                    self._record("bank_audit", events=list(self.bank.audit))
                    self.bank.close()
                if self.pipeline is not None:
                    self._record("usage", **self.pipeline.usage)
                    self._record("model_receipts", events=self.pipeline.agent.model_events)
                self._persist_trace()
                self.config.sessions.pop(self.id, None)
                self.speech_provider_lease.close()
                try:
                    if self.speech_wave and self.speech_wave.id:
                        await asyncio.to_thread(self.speech_wave.finish,{0})
                        await asyncio.to_thread(self.speech_wave.archive,self.config.human_dir/self.id,
                                                "interactive-voice-"+self.id,[(self.scenario,"clean",1)])
                finally:
                    self.speech_wave_lock.close()

    def _billing(self, record, reason, clean_speech_close):
        if self.pipeline.model_diagnostic:
            record["provider_diagnostic"] = self.pipeline.model_diagnostic
        complete = (clean_speech_close and not self.pipeline.speech_provider_error
                    and reason not in {"setup_failed", "peer_disconnected", "browser_transport_error", "speech_provider_error"})
        llm = self.model.receipt()
        record.update(model_usage=self.model.measurements(), llm_nusd=llm.llm if llm else None,
                      dob_diagnostics=list(getattr(self.pipeline, "dob_diagnostics", ())),
                      speech_billing=speech_units(self.stt, self.tts, complete=complete),
                      wall_seconds=perf_counter()-(self.admitted_at if self.admitted_at is not None else self.created))

    def _persist_trace(self, *, extra=(), required=False):
        try:
            atomic_lines(self.config.trace_dir / f"{self.id}.jsonl", [*self.audit, *extra])
        except OSError:
            if required:
                raise
            LOG.error("Could not write the local interaction trace")

    def _persist_capture(self):
        if self.capture is None or not self.capture.audio:
            return
        pcm = PCM(bytes(self.capture.audio), INPUT_RATE)
        audio = pcm.wav()
        path = human_record_path(self.config.human_dir, self.id).with_name("caller.wav")
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(audio)
            temporary.replace(path)
        except OSError:
            LOG.error("Could not retain the local human caller recording")
            return
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.capture_evidence = {
            "file": path.name, "source": "human_caller_decoded_browser_uplink",
            "sha256": sha256(audio).hexdigest(), "samples": pcm.samples,
            "sample_rate": INPUT_RATE, "first_sample_session_t_ms": self.capture.started_t_ms,
        }


class VoiceServer:
    def __init__(self, *, port, live=False, frontend_port=3000, trace_dir=None, ledger=None,
                 openai_key=None, deepgram_key=None, subject="C001", human_scenario=None,
                 serial_scenario=None, serial_meta=None, capture_human_audio=False, agent_version="v0", caps=None,
                 readback_decision=None, g1=False, model_id=MODEL_ID, owner_read_profile=None,human_cap_table=None,
                 reasoning_effort=None, provider_api="chat_completions"):
        self.model_id = model_id
        self.owner_read_profile = owner_read_profile
        self.human_cap_table = human_cap_table
        self.g1 = g1
        if serial_scenario is not None and serial_scenario.get("split") != "dev":
            raise ValueError("Serial browser records use the designated development split")
        if human_scenario is not None and (not live or serial_scenario is not None
                                           or human_scenario.get("split") != "dev"):
            raise ValueError("A human task needs a live development scenario")
        if capture_human_audio and not human_scenario:
            raise ValueError("Recording is available for preassigned human calls")
        self.live = live
        self.openai_key = openai_key
        self.deepgram_key = deepgram_key
        self.trace_dir = Path(trace_dir) if trace_dir else ROOT / "results" / "local" / "interactive"
        self.human_dir = self.trace_dir.parent / "human"
        self.ledger = ledger
        self.subject = subject
        self.human_scenario = human_scenario
        self.capture_human_audio = capture_human_audio
        self.serial_scenario = serial_scenario
        self.serial_meta = serial_meta or {}
        snapshot = self.serial_meta.get("model_id", model_id)
        self.reasoning_effort = validated_reasoning_effort(snapshot, reasoning_effort)
        if provider_api not in ("chat_completions", "responses"):
            raise ValueError("Unknown model provider API")
        if provider_api == "responses" and (snapshot != DUPLEX_MODEL or self.reasoning_effort != "none"
                or agent_version != "v1" or serial_scenario is not None or human_scenario is not None or g1):
            raise ValueError("Responses requires the ordinary v1 Luna profile")
        self.provider_api = provider_api
        if ((serial_scenario is not None or human_scenario is not None or g1) and
                self.reasoning_effort != validated_reasoning_effort(snapshot)):
            raise ValueError("Assigned study calls require the pinned reasoning effort")
        self.readback_decision = readback_decision or self.serial_meta.get("readback_decision", {})
        self.g1_assignment = None
        if g1:
            if not live or human_scenario is not None or serial_scenario is not None:
                raise ValueError("G1 requires a live exploratory owner call")
            _require_g1_decision(self.readback_decision)
            case = next((name for name, customer in CASES.items() if customer == subject), None)
            if case is None:
                raise ValueError("Unknown G1 subject")
            self.g1_assignment = {"case": case, "calling_from": "other" if G1_PATHS[case] == "fallback" else "registered"}
        self.caps = G1_CAPS if g1 else caps or Caps(**self.serial_meta.get("caps", {}))
        self.agent_type = agent_class_for(self.serial_meta.get("agent_version", agent_version))
        self.code_spoken_readback = self.agent_type.version == "v1" or self.readback_decision.get("code_spoken") is True
        self.trace_identity = {}
        if live:
            # Include the configured prompt even when setup ends before an agent can run.
            configured_agent = self.agent_type(ScriptedModel([]), None, code_spoken_readback=self.code_spoken_readback)
            self.trace_identity = {
                **_git_identity(), "prompt_sha256": configured_agent.prompt_sha256,
                "model_id":snapshot, "reasoning_effort":self.reasoning_effort, "agent_version":self.agent_type.version,
                "code_spoken_readback": self.code_spoken_readback,
                "readback_decision_sha256": self.readback_decision.get("source_sha256"),
            }
            if self.provider_api == "responses":
                self.trace_identity["provider_api"] = self.provider_api
            from runner.calibration import active_agent_code_sha256
            self.trace_identity["agent_code_sha256"] = active_agent_code_sha256(self.agent_type.version)
            if g1:
                self.trace_identity.update(scenario_schema=2, spec_sha256=spec_digest(),
                                           g1_case=self.g1_assignment["case"])
        self.records = {}
        self.allowed_origins = {
            f"http://{host}:{number}" for host in ("localhost", LOOPBACK)
            for number in (port, frontend_port)
        }
        self.sessions = {}
        self._relay_lock = asyncio.Lock()
        self._pending_relay = None
        self._pending_relay_task = None
        self.fixtures = {} if live or serial_scenario else {
            scenario["id"]: scenario
            for scenario in load_pack(ROOT / "battery" / "scenarios" / "smoke", "smoke")
        }

    def _cors(self, request):
        origin = request.headers.get("Origin")
        if origin not in self.allowed_origins:
            raise web.HTTPForbidden(text="Voice signaling requires the local app origin")
        return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}

    async def preflight(self, request):
        return web.Response(status=204, headers={
            **self._cors(request), "Access-Control-Allow-Methods": "POST",
            "Access-Control-Allow-Headers": "Content-Type",
        })

    async def health(self, _request):
        enabled = _local_microphone(self)
        settings = {"mode":"live" if self.live else "fake", "connection_check":enabled, "loopback_relay":enabled}
        if self.g1_assignment:
            settings["g1_assignment"] = self.g1_assignment
        return web.json_response(settings, headers={"Cache-Control": "no-store"})

    async def _expire_relay(self, relay):
        await relay.wait_unclaimed()
        if self._pending_relay is relay:
            self._pending_relay = None
            self._pending_relay_task = None
            await relay.close()

    async def create_relay(self, request):
        cors = self._cors(request)
        if not _local_microphone(self):
            raise web.HTTPNotFound(text="The local media relay is unavailable", headers=cors)
        async with self._relay_lock:
            for existing in list(self.sessions.values()):
                if existing.check_only and existing.transport_proved.is_set():
                    await existing.close("connection_check_complete")
            if self.sessions:
                raise web.HTTPConflict(text="A local call is already active", headers=cors)
            if self._pending_relay is not None:
                raise web.HTTPConflict(text="A local connection is already starting", headers=cors)
            # The call's wall clock starts at admission. The relay must also
            # cover the preceding offer, proof and admission waits, then teardown.
            claimed_lifetime = (self.caps.wall_seconds + RTC_OFFER_SECONDS + RTC_READY_SECONDS
                                + RTC_ACTIVATION_ALLOWANCE_SECONDS + PIPELINE_CLOSE_SECONDS + RTC_CLOSE_SECONDS)
            relay = LoopbackTurn(request.headers["Origin"], claimed_lifetime_seconds=claimed_lifetime)
            await relay.start()
            self._pending_relay = relay
            self._pending_relay_task = asyncio.create_task(self._expire_relay(relay))
            return web.json_response(relay.issue(), headers={**cors,"Cache-Control":"no-store"})

    async def offer(self, request):
        return await self._handle_offer(request, check_only=False)

    async def check(self, request):
        if not _local_microphone(self):
            raise web.HTTPNotFound(text="The local connection check is unavailable", headers=self._cors(request))
        return await self._handle_offer(request, check_only=True)

    async def _handle_offer(self, request, *, check_only):
        cors = self._cors(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Expected JSON", headers=cors)
        try:
            offer = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Invalid JSON offer", headers=cors) from None
        if not isinstance(offer, dict) or offer.get("type") != "offer":
            raise web.HTTPBadRequest(text="Expected a WebRTC offer", headers=cors)
        if not check_only:
            case = offer.get("g1_case")
            if self.g1_assignment:
                if case != self.g1_assignment["case"] or offer.get("calling_from") != self.g1_assignment["calling_from"]:
                    raise web.HTTPPreconditionFailed(text="Refresh the call page for the assigned case and line", headers=cors)
            elif case is not None:
                raise web.HTTPPreconditionFailed(text="The G1 sitting is no longer active", headers=cors)
        microphone = _local_microphone(self)
        relay = self._pending_relay if microphone else None
        lease_id = offer.get("relay_lease_id")
        if microphone and (relay is None or type(lease_id) is not str or lease_id != relay.id
                           or relay.origin != request.headers["Origin"] or relay.expired or relay.relay_port is None):
            raise web.HTTPBadRequest(text="A current local media relay is required for this microphone call", headers=cors)
        fixture_id = offer.get("fixture_id")
        calling_from = offer.get("calling_from", "registered")
        if calling_from not in ("registered", "other"):
            raise web.HTTPBadRequest(text="Unknown calling number selection", headers=cors)
        if self.live and self.serial_scenario is None and fixture_id is not None:
            raise web.HTTPBadRequest(text="Fixture selection is available in fake mode", headers=cors)
        fixture = self.serial_scenario
        if fixture and fixture_id not in (None, fixture["id"]):
            raise web.HTTPBadRequest(text="Fixture does not match the local serial plan", headers=cors)
        if not self.live and fixture is None and type(fixture_id) in (str, type(None)):
            fixture = self.fixtures.get(fixture_id or DEFAULT_FIXTURE)
        if not self.live and fixture is None:
            raise web.HTTPBadRequest(text="Unknown smoke fixture", headers=cors)
        try:
            offer_candidates = {}
            sdp = _local_sdp(offer.get("sdp"), _local_addresses(), browser_offer=True,
                             candidate_counts=offer_candidates, relay_port=relay.relay_port if relay else None)
        except web.HTTPBadRequest as error:
            raise web.HTTPBadRequest(text=error.text, headers=cors) from None
        for existing in list(self.sessions.values()):
            if existing.check_only and existing.transport_proved.is_set():
                await existing.close("connection_check_complete")
                continue
            if not existing.fixture_complete:
                raise web.HTTPConflict(text="A local call is already active", headers=cors)
            await existing.close("fixture_complete")
        if self.sessions:
            raise web.HTTPConflict(text="A local call is already active", headers=cors)
        scripted = fixture or self.human_scenario
        if scripted and "calling_from" in offer and calling_from != scripted.get("calling_from"):
            raise web.HTTPBadRequest(text="Calling number selection differs from the assigned case", headers=cors)
        session = BrowserSession(config=self, fixture=fixture, session_id=uuid4().hex, calling_from=calling_from)
        session.check_only = check_only
        if microphone:
            if relay is not self._pending_relay or not relay.claim(lease_id, request.headers["Origin"]):
                raise web.HTTPBadRequest(text="The local media relay has expired", headers=cors)
            self._pending_relay = None
            if self._pending_relay_task:
                self._pending_relay_task.cancel()
                self._pending_relay_task = None
            session.relay = relay
            session.audit[0]["check_only"] = check_only
        session._record("rtc_offer_validated", candidate_counts=offer_candidates)
        self.sessions[session.id] = session
        try:
            answer = await session.offer(sdp)
        except BudgetExceeded:
            await session.close("budget_cap")
            raise web.HTTPTooManyRequests(text="Voice session exceeds the available budget", headers=cors) from None
        except asyncio.CancelledError:
            await session.close("offer_cancelled")
            raise
        except Exception as error:
            LOG.warning("Local WebRTC setup failed (%s)", type(error).__name__)
            await session.close("setup_failed")
            raise web.HTTPServiceUnavailable(text="The local WebRTC session could not start", headers=cors) from None
        return web.json_response(answer, headers=cors)

    async def shutdown(self, _app):
        await asyncio.gather(*(session.close("server_shutdown") for session in list(self.sessions.values())))
        if self._pending_relay_task:
            self._pending_relay_task.cancel()
            await asyncio.gather(self._pending_relay_task, return_exceptions=True)
            self._pending_relay_task = None
        if self._pending_relay:
            await self._pending_relay.close()
            self._pending_relay = None

    def app(self):
        app = web.Application(client_max_size=56_000)
        app.router.add_get("/health", self.health)
        app.router.add_post("/api/voice/offer", self.offer)
        app.router.add_options("/api/voice/offer", self.preflight)
        app.router.add_post("/api/voice/check", self.check)
        app.router.add_options("/api/voice/check", self.preflight)
        app.router.add_post("/api/voice/relay", self.create_relay)
        app.router.add_options("/api/voice/relay", self.preflight)
        app.on_shutdown.append(self.shutdown)
        return app


def browser_model_profile(agent_version, study_model, *, assigned):
    if agent_version == "v1" and not assigned:
        return DUPLEX_MODEL, "none", "responses"
    return study_model, validated_reasoning_effort(study_model), "chat_completions"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--frontend-port", type=int, default=3000)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--g1", action="store_true", help="An owner G1 attempt funded by the study ledger")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--subject", help="Synthetic subject for exploratory live calls")
    selection.add_argument("--case", choices=CASES, help="Natural caller script for the owner microphone check")
    parser.add_argument("--human-scenario", help="Preassigned development scenario for a graded human call")
    parser.add_argument("--capture-human-audio", action="store_true", help="Keep the caller WAV locally for review")
    parser.add_argument("--agent-version", choices=("v0", "v1"), help="Ordinary calls default to v1")
    args = parser.parse_args()
    if args.agent_version is None:
        args.agent_version = "v0" if args.g1 or args.human_scenario else "v1"
    if args.case and not args.g1:
        parser.error("--case requires --g1")
    args.subject = CASES[args.case] if args.case else args.subject or "C001"
    if args.g1 and args.subject not in CASES.values():
        parser.error("Choose a published G1 case")
    if not (1 <= args.port <= 65535 and 1 <= args.frontend_port <= 65535):
        parser.error("Port numbers must be in the range 1–65535")
    if re.fullmatch(r"C0(?:0[1-9]|[1-4][0-9]|50)", args.subject) is None:
        parser.error("Choose a synthetic subject from C001 through C050")
    try:
        agent_type = agent_class_for(args.agent_version)
    except ValueError as error:
        parser.error(str(error))
    openai_key = deepgram_key = ledger = human_scenario = None
    caps = readback_decision = owner_read_profile = human_cap_table = None
    g1_prompt = g1_text_evidence = None
    model_id, reasoning_effort, provider_api = MODEL_ID, None, "chat_completions"
    if args.human_scenario and not args.live:
        parser.error("A graded human scenario requires --live")
    if args.capture_human_audio and not args.human_scenario:
        parser.error("--capture-human-audio requires --human-scenario")
    if args.g1 and (not args.live or args.human_scenario):
        parser.error("--g1 requires a live exploratory owner call")
    if args.live:
        from runner.__main__ import key_from_local, project_ledger
        from runner.calibration import study_caps, study_profile, recorded_decision, PROFILE
        from runner.plan import require_freeze

        try:
            readback_decision = recorded_decision(ROOT)
            profile = study_profile(ROOT) if (ROOT / PROFILE).exists() else None
            if args.g1:
                g1_prompt, g1_text_evidence = _check_g1_prompt(agent_type, readback_decision, profile)
            if profile is not None:
                model_id = profile["model_id"]
            model_id, reasoning_effort, provider_api = browser_model_profile(
                args.agent_version, model_id, assigned=bool(args.g1 or args.human_scenario))
            require_current_live_model(model_id)
            if args.human_scenario:
                if re.fullmatch(r"dev-[a-z0-9-]{1,76}", args.human_scenario) is None:
                    raise ValueError("Choose a development scenario ID for the human panel")
                directory = ROOT / "battery" / "scenarios" / "dev"
                require_freeze(ROOT, directory, "dev", args.agent_version)
                human_scenario = load_scenario(directory / (args.human_scenario + ".yaml"))
                if human_scenario["split"] != "dev" or human_scenario["id"] != args.human_scenario:
                    raise ValueError("The human scenario does not match the requested ID")
                caps = study_caps(ROOT,human_scenario["type"])
                human_cap_table = profile.get("type_cap_policy",{}).get("table_sha256") if profile else None
                from runner.waves import POLICY
                if profile and profile.get("speech_policy")==POLICY:
                    owner_read_profile = profile["profile_sha256"]
            openai_key = key_from_local("OPENAI_API_KEY")
            deepgram_key = key_from_local("DEEPGRAM_API_KEY")
            ledger = project_ledger(calibration=not (args.human_scenario or args.g1))
        except (OSError, ValueError) as error:
            parser.error(str(error))
    try:
        server = VoiceServer(
            port=args.port, live=args.live, frontend_port=args.frontend_port,
            ledger=ledger, openai_key=openai_key, deepgram_key=deepgram_key,
            subject=args.subject, human_scenario=human_scenario, capture_human_audio=args.capture_human_audio,
            agent_version=args.agent_version, caps=caps, model_id=model_id, reasoning_effort=reasoning_effort, provider_api=provider_api,
            readback_decision=readback_decision, g1=args.g1,owner_read_profile=owner_read_profile,human_cap_table=human_cap_table,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.g1:
        if server.trace_identity["prompt_sha256"] != g1_prompt:
            parser.error("The prompt changed during G1 startup; restart and verify the recorded D3 evidence")
        server.trace_identity["g1_text_evidence"] = g1_text_evidence
    web.run_app(server.app(), host=LOOPBACK, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
