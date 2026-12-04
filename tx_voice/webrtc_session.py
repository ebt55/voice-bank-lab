"""WebRTC browser session and server wrappers enabling TxVoicePipeline for v2.2 without touching server.py."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from aiohttp import web
from pipecat.pipeline.pipeline import Pipeline
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

from agent import OpenAIChatModel, ScriptedModel
from agent.model import DUPLEX_MODEL, OpenAIResponsesModel, validated_reasoning_effort
from agent.voice.core import INPUT_RATE, OUTPUT_RATE
from agent.voice.providers import FakeSTT, FakeTTS, deepgram_services
from agent.voice.server import (
    CASES,
    DEFAULT_FIXTURE,
    DEFAULT_PORT,
    G1_CAPS,
    G1_PATHS,
    LOG,
    LOOPBACK,
    ROOT,
    RTC_READY_SECONDS,
    BrowserSession,
    VoiceServer,
    _BrowserBank,
    _CallerCapture,
    _check_g1_prompt,
    _git_identity,
    _local_addresses,
    _local_microphone,
    _local_sdp,
    _number,
    _require_g1_decision,
    spec_digest,
)
from battery.scenario import Caller, load_pack
from runner.budget import BudgetExceeded, Caps, MeteredModel, ceiling, prepaid_ticket, require_prepaid
from runner.calls import FixtureModel

from .adapters.bank_v2 import AgentV2
from .bank_guard import _TxBankGuardMixin
from .config import TxVoiceConfig
from .pipecat_pipeline import TxVoicePipeline
from .playout_ack import BargeStopProof, PlayoutAckVerdict, RenderAckVerifier, measured_gaps, measured_regions
from .vad import TxBrowserSpeechSources


class _TxBrowserBank(_TxBankGuardMixin, _BrowserBank):
    """Browser Bank enforcing v2.2 read-back audits and canonical consent directly in Bank."""


def _v2_code_sha256() -> str:
    """Hash every Python module in tx_voice/ in sorted POSIX order (LF-normalized)."""
    pkg_root = Path(__file__).resolve().parent
    digest = sha256()
    paths = sorted(
        (p for p in pkg_root.rglob("*.py") if "__pycache__" not in p.parts),
        key=lambda p: p.relative_to(pkg_root).as_posix(),
    )
    for path in paths:
        rel = path.relative_to(pkg_root).as_posix().encode("utf-8")
        digest.update(rel)
        digest.update(b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
        digest.update(b"\0")
    return digest.hexdigest()


class TxVoiceBrowserSession(BrowserSession):
    """BrowserSession subclass wiring TxVoicePipeline, TxBrowserSpeechSources, RenderAckVerifier, and lock-free audit waits."""

    def __init__(
        self,
        *,
        config,
        fixture,
        session_id: str,
        calling_from: str = "registered",
        tx_config: TxVoiceConfig | None = None,
    ) -> None:
        self.tx_config = tx_config or getattr(config, "tx_config", None) or TxVoiceConfig()
        self._ack_verifier = RenderAckVerifier()
        super().__init__(config=config, fixture=fixture, session_id=session_id, calling_from=calling_from)
        self.receiver_interruption = bool(_local_microphone(config) and self.tx_config.receiver_interruption)

    def _build_pipeline(self, agent, stt, tts, *, input_processor, output_processor):
        return TxVoicePipeline(
            agent,
            stt,
            tts,
            vad=True,
            input_processor=input_processor,
            output_processor=output_processor,
            source_processor=self.sources,
            buffer_playout=lambda: self.fixture is not None and self.caller.next_timing()[1] is not None,
            tx_config=self.tx_config,
        )

    def _verify_playout_ack(self, playback, message: dict, *, check_wall: bool = True) -> PlayoutAckVerdict:
        if playback.started is None or playback.source_signal is None:
            return PlayoutAckVerdict(False, "playback_not_started")
        return self._ack_verifier.verify(
            turn_id=playback.turn_id,
            proof_id=playback.proof_id,
            render_reference=playback.render,
            message=message,
            ended=playback.ended,
            receiver_held=playback.receiver_held,
            receiver_abandoned=playback.receiver_abandoned,
            remaining_wall_seconds=playback.remaining_wall_seconds(),
            replay_id=playback.replay_id,
            check_wall=check_wall,
        )

    async def _dispatch_message(self, message) -> None:
        """Dispatch incoming app messages without holding _message_lock across read-back Whisper audits."""
        if not isinstance(message, dict):
            return
        if message.get("type") == "playout_ack":
            await self._handle_playout_ack(message)
            return
        async with self._message_lock:
            await self._on_message(message)

    async def _handle_playout_ack(self, message: dict) -> None:
        # Phase 1: validate ack metrics under _message_lock, then RELEASE lock before awaiting Whisper!
        async with self._message_lock:
            if self.closed or not self.ready:
                return
            playback = self.playback
            if playback is None or playback.receiver_held or playback.receiver_abandoned:
                return
            verdict = self._verify_playout_ack(playback, message, check_wall=True)
            if not verdict.accepted:
                remaining = playback.remaining_wall_seconds()
                if (
                    verdict.reason == "wall_time_remaining"
                    and 0 < remaining <= 0.25
                    and self._verify_playout_ack(playback, message, check_wall=False).accepted
                ):
                    if playback.early_ack_task is None:
                        playback.early_ack_task = asyncio.create_task(
                            self._hold_early_ack(playback, message, remaining)
                        )
                        self._record(
                            "playout_ack_waiting",
                            turn_id=playback.turn_id,
                            remaining_ms=round(1000 * remaining, 3),
                        )
                    return
                if not playback.rejected_ack_logged and message.get("turn_id") == playback.turn_id:
                    playback.rejected_ack_logged = True
                    metrics = {
                        k: message[k]
                        for k in (
                            "observed_audio_ms",
                            "observed_signal_span_ms",
                            "active_audio_ms",
                            "observed_tail_ms",
                        )
                        if _number(message.get(k)) and 0 <= message[k] < 60_000
                    }
                    if measured_regions(message.get("observed_activity_regions_ms")):
                        metrics["observed_activity_regions_ms"] = message["observed_activity_regions_ms"]
                    if measured_gaps(message.get("observed_render_gaps_ms")):
                        metrics["observed_render_gaps_ms"] = message["observed_render_gaps_ms"]
                    self._record(
                        "playout_ack_rejected",
                        turn_id=playback.turn_id,
                        reason=verdict.reason,
                        **metrics,
                        has_reference=playback.render is not None,
                        matching_proof=message.get("proof_id") == playback.proof_id,
                    )
                return
            turn_id = playback.turn_id
            pipeline = self.pipeline
            wait_audit = getattr(pipeline, "await_readback_audit", None)

        # Phase 2: await Whisper readback audit OUTSIDE _message_lock so hangup/receiver_hold never block!
        if callable(wait_audit):
            audit = wait_audit(turn_id)
            if asyncio.iscoroutine(audit):
                await audit

        # Phase 3: re-acquire _message_lock and re-verify session & playback state before ack_played!
        async with self._message_lock:
            if (
                self.closed
                or not self.ready
                or self.playback is not playback
                or playback.receiver_held
                or playback.receiver_abandoned
                or self.pipeline is not pipeline
                or not self.pipeline.is_current(playback.turn_id)
            ):
                return
            recheck = self._verify_playout_ack(playback, message, check_wall=True)
            if not recheck.accepted:
                return
            accepted = self.pipeline.ack_played(
                playback.turn_id,
                completed=True,
                delivered_text=playback.text,
            )
            if not accepted:
                self._record("playout_ack_rejected", turn_id=playback.turn_id, reason="obsolete_pipeline_turn")
                return
            timings = {
                field: message[field]
                for field in (
                    "observed_audio_ms",
                    "observed_signal_span_ms",
                    "active_audio_ms",
                    "observed_tail_ms",
                    "client_audio_ms",
                    "barge_stop_ms",
                )
                if _number(message.get(field)) and 0 <= message[field] < 60_000
            }
            repeats = message.get("confirmed_clock_repeats")
            self._record(
                "playout_ack",
                turn_id=playback.turn_id,
                **timings,
                **({"render_attempt_id": playback.replay_id, "delivery_attempt": 2} if playback.replay_id else {}),
                observed_activity_regions_ms=message["observed_activity_regions_ms"],
                observed_render_gaps_ms=message["observed_render_gaps_ms"],
                confirmed_clock_repeats=repeats if type(repeats) is int and 0 <= repeats < 60_000 else None,
            )
            self._observe_turn(playback, completed=True, timings=timings)
            self._send(
                "assistant_played",
                turn_id=playback.turn_id,
                text=playback.text,
                **({"render_attempt_id": playback.replay_id, "delivery_attempt": 2} if playback.replay_id else {}),
            )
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

    async def _hold_early_ack(self, playback, message, remaining):
        try:
            wait_s = remaining
            while wait_s > 0:
                await asyncio.sleep(wait_s + 0.01)
                if self.closed or self.playback is not playback:
                    return
                wait_s = playback.remaining_wall_seconds()
        finally:
            if playback.early_ack_task is asyncio.current_task():
                playback.early_ack_task = None
        if not self.closed and self.playback is playback:
            await self._handle_playout_ack(message)

    def _record_playout_check(self, message):
        before_len = len(self.audit)
        super()._record_playout_check(message)
        if len(self.audit) > before_len and message.get("reason") == "receiver_hold":
            onset = message.get("onset_clock_ms")
            cut = message.get("cut_clock_ms")
            if onset is not None and cut is not None:
                proof = BargeStopProof(onset_clock_ms=onset, cut_clock_ms=cut)
                self.audit[-1]["barge_stop_passed"] = proof.passed
                if proof.passed:
                    self.audit[-1]["barge_stop_cutoff_ms"] = proof.cutoff_ms

    async def _start_session(self, sdp=None):
        if self.closed:
            raise RuntimeError("Voice session is closed")
        if _local_microphone(self.config) and (
            self.check_only
            or self.transport_cancelled
            or not self.transport_proved.is_set()
            or not self._connected_channel()
            or self.reservation_ticket
        ):
            raise RuntimeError("A local microphone call requires a current, unused connection proof")
        if self.config.live:
            caps = self.config.caps
            snapshot = self.config.serial_meta.get("model_id", self.config.model_id)
            if self.config.serial_scenario is None:
                ticket = f"voice-{uuid4().hex}"
                prefix = "g1-voice" if self.config.g1 else "interactive-voice"
                batch = f"{prefix}-{self.id}"
                bound = ceiling(True, caps=caps, model_id=snapshot)
                if self.config.human_scenario and self.config.owner_read_profile:
                    from runner.budget import attempt_ticket
                    from runner.journal import run_lock
                    from runner.waves import WaveRun

                    self.speech_wave_lock.enter_context(
                        run_lock(self.config.ledger.directory / "local/human-wave-locks" / batch)
                    )
                    self.speech_wave = WaveRun(
                        self.config.ledger,
                        {
                            "profile_sha256": self.config.owner_read_profile,
                            "purpose": "human",
                            "agent_version": self.config.agent_type.version,
                        },
                    )
                    admission = asyncio.create_task(
                        asyncio.to_thread(
                            self.speech_wave.choose, batch, [(0, 0)], [(self.scenario, "clean", 1)], lambda _: bound
                        )
                    )
                    try:
                        group = await asyncio.shield(admission)
                    except asyncio.CancelledError:
                        await admission
                        raise
                    if group != [(0, 0)]:
                        raise ValueError("Human speech window is unavailable")
                    ticket = attempt_ticket(batch, 0, 1)
                else:
                    self.config.ledger.reserve(batch, [(ticket, bound)])
                self.reservation_ticket = ticket
                if _local_microphone(self.config):
                    self.admitted_at = perf_counter()
                    self.purpose = self.audit[0]["purpose"] = self.funded_purpose
                    self._record("rtc_admitted", **self._connection_state())
                self._record("budget_reserved", ticket=ticket)
                if _local_microphone(self.config):
                    self._persist_trace(required=True)
            else:
                require_prepaid(self.config.ledger, self.config.serial_meta, audio=True)
                self.reservation_ticket = prepaid_ticket(self.config.serial_meta)
            from runner.speech_lease import provider_lease

            self.speech_provider_lease.enter_context(provider_lease(self.config.ledger, self.reservation_ticket))
            client = OpenAIResponsesModel if self.config.provider_api == "responses" else OpenAIChatModel
            self.model = MeteredModel(
                client(
                    api_key=self.config.openai_key,
                    model_id=snapshot,
                    reasoning_effort=self.config.reasoning_effort,
                ),
                caps,
            )
        else:
            self.model = FixtureModel()
        scenario = self.scenario
        from runner.calls import simulation_bank_options

        origin = scenario or {
            "subject": self.config.subject,
            "calling_from": self.calling_from,
            "id": "g1-" + self.config.trace_identity["g1_case"] if self.config.g1 else "interactive",
        }
        loop = asyncio.get_running_loop()
        self.bank = _TxBrowserBank(
            **simulation_bank_options(origin),
            notify_phone=lambda: loop.call_soon_threadsafe(self._deliver_phone),
            require_readback_audit=True,
        )
        def register_voice_occurrence(occurrence: int) -> None:
            self.bank.register_voice_occurrence(occurrence)
            if self.pipeline is not None:
                self.pipeline.occurrence_guard.register_occurrence(occurrence)

        self.sources = TxBrowserSpeechSources(register_voice_occurrence)
        self.before = self.bank.snapshot()
        if self.fixture is not None:
            self.caller = Caller.start(self.fixture, bank=self.bank)
        agent = self.config.agent_type(
            self.model,
            self.bank,
            code_spoken_readback=self.config.code_spoken_readback,
        )
        self.audit[0].update(
            calling_from=self.calling_from,
            verification_path=self.bank.incoming_path,
            prompt_sha256=agent.prompt_sha256,
        )
        self._record("call_context", path=self.bank.incoming_path, role="developer", text=agent.call_context)
        if self.config.live:
            self.stt, self.tts = stt, tts = deepgram_services(
                self.config.deepgram_key, caps, enable_dob_recovery=True, track_input_sources=True
            )
        else:
            self.stt = stt = FakeSTT()
            tts = FakeTTS()

        answer = await self._negotiate(sdp) if sdp is not None else None
        if self.closed:
            raise RuntimeError("Voice session closed during setup")
        transport = SmallWebRTCTransport(
            webrtc_connection=self.connection,
            params=TransportParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                audio_in_sample_rate=INPUT_RATE,
                audio_out_sample_rate=OUTPUT_RATE,
                audio_out_auto_silence=True,
            ),
        )
        input_processor = transport.input()
        if self.config.capture_human_audio:
            self.capture = _CallerCapture(lambda: round((perf_counter() - self.created) * 1000, 3))
            input_processor = Pipeline([input_processor, self.capture])
        self.pipeline = self._build_pipeline(
            agent, stt, tts, input_processor=input_processor, output_processor=transport.output()
        )

        @transport.event_handler("on_app_message")
        async def on_message(_transport, message, _sender):
            await self._dispatch_message(message)

        @transport.event_handler("on_client_disconnected")
        async def on_disconnect(_transport, _connection):
            asyncio.create_task(self.close("peer_disconnected"))

        async with asyncio.timeout(12):
            await self.pipeline.start()
        self.events_task = asyncio.create_task(self._send_events())
        return answer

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
            if self.tx_config.require_mic_ready and not await self._microphone_audio_ready():
                await self.close("peer_disconnected" if self.closed or not self._connected_channel() else "setup_failed")
                return
        except BudgetExceeded:
            await self.close("budget_cap")
            return
        except Exception as error:
            if isinstance(error, ValueError):
                LOG.warning("Local voice activation failed (ValueError: %s)", error)
            else:
                LOG.warning("Local voice activation failed (%s)", type(error).__name__)
            await self.close("setup_failed")
            return
        if self.closed or not self._connected_channel():
            await self.close("peer_disconnected")
            return
        self._mark_ready()
        await self._wall_expiry(self.admitted_at)


class TxVoiceServer(VoiceServer):
    """VoiceServer subclass accepting AgentV2 (v2.2) + Luna Responses and spawning TxVoiceBrowserSession."""

    def __init__(
        self,
        *,
        port: int = DEFAULT_PORT,
        frontend_port: int = 3000,
        live: bool = False,
        openai_key: str | None = None,
        deepgram_key: str | None = None,
        model_id: str = DUPLEX_MODEL,
        reasoning_effort: str | None = "none",
        provider_api: str = "responses",
        trace_dir: Path | None = None,
        ledger=None,
        subject: str = "C001",
        caps: Caps | None = None,
        agent_type=AgentV2,
        readback_decision: dict | None = None,
        serial_scenario=None,
        serial_meta: dict | None = None,
        human_scenario=None,
        capture_human_audio: bool = False,
        owner_read_profile=None,
        human_cap_table=None,
        tx_config: TxVoiceConfig | None = None,
        g1: bool = False,
    ) -> None:
        self.tx_config = tx_config or TxVoiceConfig()
        self.model_id = model_id
        self.owner_read_profile = owner_read_profile
        self.human_cap_table = human_cap_table
        self.g1 = bool(g1)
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
        self.provider_api = provider_api
        self.readback_decision = readback_decision or self.serial_meta.get("readback_decision", {})
        self.g1_assignment = None
        if self.g1:
            if not live or human_scenario is not None or serial_scenario is not None:
                raise ValueError("G1 requires a live exploratory owner call")
            _require_g1_decision(self.readback_decision)
            case = next((name for name, customer in CASES.items() if customer == subject), None)
            if case is None:
                raise ValueError("Unknown G1 subject")
            self.g1_assignment = {
                "case": case,
                "calling_from": "other" if G1_PATHS[case] == "fallback" else "registered",
            }
        self.caps = G1_CAPS if self.g1 else caps or Caps(**self.serial_meta.get("caps", {}))
        self.agent_type = agent_type
        self.code_spoken_readback = bool(
            self.tx_config.code_spoken_readback or self.readback_decision.get("code_spoken") is True
        )
        self.trace_identity = {}
        if live:
            configured_agent = self.agent_type(
                ScriptedModel([]), None, code_spoken_readback=self.code_spoken_readback
            )
            prompt_hash = (
                _check_g1_prompt(self.agent_type, self.readback_decision, owner_read_profile)[0]
                if self.g1
                else configured_agent.prompt_sha256
            )
            self.trace_identity = {
                **_git_identity(),
                "prompt_sha256": prompt_hash,
                "model_id": snapshot,
                "reasoning_effort": self.reasoning_effort,
                "agent_version": self.agent_type.version,
                "code_spoken_readback": self.code_spoken_readback,
                "readback_decision_sha256": self.readback_decision.get("source_sha256"),
                "agent_code_sha256": _v2_code_sha256(),
            }
            if self.provider_api == "responses":
                self.trace_identity["provider_api"] = self.provider_api
            if self.g1:
                self.trace_identity.update(
                    scenario_schema=2,
                    spec_sha256=spec_digest(),
                    g1_case=self.g1_assignment["case"],
                )
        self.records = {}
        self.allowed_origins = {
            f"http://{host}:{number}" for host in ("localhost", LOOPBACK) for number in (port, frontend_port)
        }
        self.sessions = {}
        self._relay_lock = asyncio.Lock()
        self._pending_relay = None
        self._pending_relay_task = None
        self.fixtures = (
            {}
            if live or serial_scenario
            else {
                scenario["id"]: scenario
                for scenario in load_pack(ROOT / "battery" / "scenarios" / "smoke", "smoke")
            }
        )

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
        if microphone and (
            relay is None
            or type(lease_id) is not str
            or lease_id != relay.id
            or relay.origin != request.headers["Origin"]
            or relay.expired
            or relay.relay_port is None
        ):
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
            sdp = _local_sdp(
                offer.get("sdp"),
                _local_addresses(),
                browser_offer=True,
                candidate_counts=offer_candidates,
                relay_port=relay.relay_port if relay else None,
            )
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
        session = TxVoiceBrowserSession(
            config=self,
            fixture=fixture,
            session_id=uuid4().hex,
            calling_from=calling_from,
            tx_config=self.tx_config,
        )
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
