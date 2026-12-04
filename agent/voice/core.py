"""Shared Pipecat speech cascade with explicit transport-owned playout evidence."""

import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import re
from threading import RLock
from time import perf_counter

from pipecat.frames.frames import (
    DataFrame, InputAudioRawFrame, InterruptionFrame, TranscriptionFrame, TTSAudioRawFrame, TTSSpeakFrame,
    TTSStartedFrame, TTSStoppedFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from battery.audio.pcm import SignalBounds, SignalMeter, leading_silence_samples
from bank.bank import _AFFIRMATIVES, _CANCELLATIONS, _normal_reply
from agent.model import CompletionLimit, ModelError, WallTimeLimit
from runner.budget import Caps, BudgetExceeded
from .dob_words import grounded_date, locate
from .readback_fidelity import LocalWhisperReadbackAuditor
from .tts_normalize import _CARD_ENDING, format_card_endings as _format_card_endings, format_for_tts


INPUT_RATE = 16_000
OUTPUT_RATE = 24_000
VAD_START = 0.30
VAD_STOP = 0.70
WITHDRAWAL_SECONDS = 1.0
STT_SETTLE_SECONDS = 0.9
EMPTY_REPLY_STT_LIMIT = 2.5
SOURCE_OCCURRENCE = "source_occurrence"
SOURCE_PADDING_SAMPLES = "source_padding_samples"
SOURCE_SEGMENT_ID = "source_segment_id"
MAX_READBACK_CHARS_PER_SECOND = 35
MIN_READBACK_SECONDS = 0.12


@dataclass(frozen=True)
class VoiceEvent:
    kind: str
    t_ms: float
    turn_id: int | None = None
    text: str = ""
    audio: bytes = b""
    sample_rate: int | None = None
    samples: int = 0
    total_samples: int | None = None
    leading_silence_samples: int = 0
    signal: SignalBounds | None = None
    reason: str = ""
    model_version: str | None = None
    context_id: str | None = None
    starts: int = 0
    stops: int = 0
    input_turn_id: int | None = None
    source_occurrence: int | None = None
    source_segment_ids: tuple[int, ...] = ()
    tts_text: str | None = None
    wait_ms: float | None = None


@dataclass
class KnownCallerEnd(DataFrame):
    """A direct WAV fixture supplied an exact sample boundary."""


@dataclass
class ReplySpeakFrame(TTSSpeakFrame):
    reply_context_id: str = ""


@dataclass
class TTSStreamClosedFrame(DataFrame):
    context_id: str


class ReplyContextTTS:
    """Bind a standalone Pipecat speak frame to its originating voice reply."""

    _reply_context_id = None

    async def _handle_tts_speak(self, frame):
        self._reply_context_id = getattr(frame, "reply_context_id", None)
        try:
            await super()._handle_tts_speak(frame)
        finally:
            self._reply_context_id = None

    def create_context_id(self):
        context_id = self._reply_context_id
        self._reply_context_id = None
        return context_id or super().create_context_id()

    async def on_audio_context_completed(self, context_id):
        await super().on_audio_context_completed(context_id)
        await self.push_frame(TTSStreamClosedFrame(context_id))


@dataclass
class _Reply:
    id: int
    text: str
    context_id: str
    buffered: bool
    tts_text: str | None = None
    leading_silence_samples: int = 0
    samples: int = 0
    sample_rate: int = OUTPUT_RATE
    starts: int = 0
    stops: int = 0
    closed: bool = False
    buffered_stop: TTSStoppedFrame | None = None
    frames: list[TTSAudioRawFrame] = field(default_factory=list)
    meter: SignalMeter = field(default_factory=lambda: SignalMeter(OUTPUT_RATE))
    signal: SignalBounds | None = None
    is_proposal_readback: bool = False
    readback_pcm: bytearray = field(default_factory=bytearray)
    readback_audit_task: asyncio.Task | None = None
    readback_audit: dict | None = None

    @property
    def incomplete_reason(self):
        if self.starts != 1 or self.stops != 1:
            return "invalid_tts_frame_count"
        if self.samples and self.signal is None:
            return "no_active_output"
        chars = sum(symbol.isalnum() for symbol in (self.tts_text or self.text))
        floor = max(MIN_READBACK_SECONDS, chars / MAX_READBACK_CHARS_PER_SECOND)
        active_span = self.signal.last_sample - self.signal.first_sample if self.signal else 0
        if active_span < floor * self.sample_rate:
            return "implausibly_short_tts"
        return ""


class _Superseded(Exception):
    pass


class _CallGuard:
    """Serialize bank and history changes with supersession and teardown."""

    def __init__(self, agent):
        self.bank = agent.bank
        self.agent = agent
        self.stopped = False
        self.current = None
        self.lock = RLock()

    @contextmanager
    def scope(self, turn):
        with self.lock:
            if self.stopped or self.current != turn:
                raise _Superseded
            yield

    def stop(self, *, discard):
        with self.lock:
            if self.stopped:
                return
            self.stopped = True
            self.bank.end_call_authority()
            self.supersede(discard=discard)

    def supersede(self, *, discard=True):
        with self.lock:
            turn = self.current
            if turn is not None:
                self.current = None
                if discard:
                    self.played("", completed=False)
            return turn

    def played(self, text, *, completed, readback_audit=None):
        with self.lock:
            if readback_audit is not None:
                self.bank.on_played(text, completed=completed, readback_audit=readback_audit)
            else:
                self.bank.on_played(text, completed=completed)
            self.agent.record_delivery(text, completed=completed)

    def revoke_affirmative(self):
        # Serialize the new acoustic onset with any in-flight commit from the model thread.
        with self.lock:
            events = self.bank.audit
            last_caller = next((item for item in reversed(events) if item["kind"] == "caller"), None)
            if last_caller is None or last_caller["intent"] != "affirmative" or not last_caller["proposal_id"]:
                return False
            proposal = last_caller["proposal_id"]
            if any(item["kind"] == "proposal_closed" and item.get("proposal_id") == proposal
                   for item in events[last_caller["seq"]:]):
                return False
            self.bank.on_played("", completed=False)
            return True

    def revoke_pending(self):
        with self.lock:
            if not self.bank.has_pending_proposal:
                return False
            self.bank.on_played("", completed=False)
            return True


class _Input(FrameProcessor):
    def __init__(self, session):
        super().__init__()
        self.session = session

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame) and direction is FrameDirection.DOWNSTREAM:
            if (frame.sample_rate, frame.num_channels) != (INPUT_RATE, 1) or len(frame.audio) % 2:
                self.session._fail("input_format")
                return
            if self.session._failed:
                return
            samples = len(frame.audio) // 2
            if self.session.input_samples + samples > self.session.caps.audio_seconds * INPUT_RATE:
                self.session._cap("audio_seconds")
                return
            self.session.input_samples += samples
            if samples and not self.session.first_input_audio.is_set():
                self.session.first_input_audio.set()
        await self.push_frame(frame, direction)


class _Conversation(FrameProcessor):
    def __init__(self, session):
        super().__init__()
        self.session = session
        self._parts: list[str] = []
        self._continued_parts: list[str] = []
        self._part_sources: set[int | None] = set()
        self._continued_sources: set[int | None] = set()
        self._part_segments: list[int] = []
        self._continued_segments: list[int] = []
        self._dob_tokens = []
        self._dob_task = None
        self._accept_segments = True
        self._endpoint = False
        self._final_received = False
        self._confirmation_turn = None
        self._input_serial = 0
        self._turn_tasks: set[asyncio.Task] = set()
        self._settle = None
        self._model_version = None

    async def cleanup(self):
        tasks = set(self._turn_tasks)
        if self._settle is not None:
            tasks.add(self._settle)
        await asyncio.gather(*(self.cancel_task(task) for task in tasks))
        await super().cleanup()

    def watching_for_withdrawal(self):
        # Another short utterance can start while the preceding endpoint still
        # awaits its transcript, or while the model is deciding whether to commit.
        return ((self._endpoint or self._confirmation_turn is not None)
                and self.session._guard.bank.has_pending_proposal)

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is not FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, VADUserStartedSpeakingFrame):
            self._final_received = False
            self.session._emit("speech_started")
            self._supersede("new_speech_onset")
            if self._endpoint:
                # A pause can split an uninterrupted caller request while STT is settling.
                # Keep recognized content, but a superseded affirmative cannot authorize action.
                self._endpoint = False
                pending = " ".join(self._parts)
                if pending and _normal_reply(pending) not in _AFFIRMATIVES:
                    self._continued_parts.append(pending)
                    self._continued_sources.update(self._part_sources)
                    self._continued_segments.extend(self._part_segments)
                self._parts.clear()
                self._part_sources.clear()
                self._part_segments.clear()
                if self._settle is not None:
                    self._settle.cancel()
                    self._settle = None
                if self.session._guard.revoke_pending():
                    self.session._emit("confirmation_revoked", reason="speech_before_transcript_final")
            elif self.session._guard.revoke_affirmative():
                self.session._emit("confirmation_revoked", reason="new_speech_onset")
            self._accept_segments = True
            if self.session._break_playback():
                await self.broadcast_interruption()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._endpoint = True
            self._accept_segments = True
            self._model_version = None if not self._parts else self._model_version
            self.session._emit("speech_ended", t_ms=self.session.elapsed() - 1000 * frame.stop_secs)
            if self._settle is not None:
                self._settle.cancel()
            # v0 collected trailing segments after an early provider final.
            if self._final_received and self.session.agent.version == "v1":
                await self._dispatch()
            else:
                source = frame.metadata.get(SOURCE_OCCURRENCE)
                wait_for_reply = (self.session.withdrawal_window and type(source) is int and source > 0
                                  and self.session._guard.bank.has_delivered_proposal)
                self._settle = self.create_task(self._settle_after_endpoint(wait_for_reply), "settle_stt")
        elif isinstance(frame, TranscriptionFrame) and self._accept_segments:
            if frame.text.strip():
                self._parts.append(frame.text.strip())
                self._part_sources.add(frame.metadata.get(SOURCE_OCCURRENCE))
                if (segment := frame.metadata.get(SOURCE_SEGMENT_ID)) is not None:
                    self._part_segments.append(segment)
                if self.session._recover_dob is not None and "/" in frame.text:
                    audit = self.session.agent.bank.audit
                    if not any(e["kind"]=="tool_result" and e["name"]=="verify_identity" and e["ok"] for e in audit):
                        played = next((e["text"].casefold() for e in reversed(audit)
                                       if e["kind"]=="played" and e["completed"]), "")
                        asked_dob = any(cue in played for cue in ("date of birth","birthday","when were you born"))
                        token = locate(frame, date_only=asked_dob)
                        if token:
                            self._dob_tokens.append(token)
                metadata = getattr(frame.result, "metadata", None)
                model_info = getattr(metadata, "model_info", None)
                self._model_version = getattr(model_info, "version", None)
            self._final_received = bool(frame.finalized or getattr(frame.result, "from_finalize", False))
            if self._endpoint and self._final_received:
                await self._dispatch()
        elif isinstance(frame, TranscriptionFrame) and frame.text.strip():
            # A late segment can veto an outstanding yes, including a correction
            # with no resolvable source. It can never supply a fresh affirmative.
            source = frame.metadata.get(SOURCE_OCCURRENCE)
            prior = self.session.caller_finals[-1] if self.session.caller_finals else None
            continuation = (prior and self._confirmation_turn == prior.input_turn_id and source == prior.source_occurrence
                            and _normal_reply(frame.text) in _AFFIRMATIVES and _normal_reply(frame.text) != _normal_reply(prior.text))
            segment = frame.metadata.get(SOURCE_SEGMENT_ID)
            if continuation and await self._repeat_terms("late_confirmation_fragment", frame.text, source,
                                                          () if segment is None else (segment,)):
                reason = "requested_fresh_confirmation"
            else:
                reason = self._late_confirmation_segment(frame.text, source)
            self.session._emit("late_caller_final", text=frame.text, input_turn_id=self._input_serial,
                               source_occurrence=source, reason=reason)
        await self.push_frame(frame, direction)

    def _late_confirmation_segment(self, text, source):
        finals = self.session.caller_finals
        if not finals or _normal_reply(finals[-1].text) not in _AFFIRMATIVES:
            return "unbound_or_settled"
        yes = finals[-1]
        if type(source) is int and source > 0 and type(yes.source_occurrence) is int:
            if source < yes.source_occurrence:
                return "older_source"
            if source == yes.source_occurrence and _normal_reply(text) == _normal_reply(yes.text):
                return "duplicate_affirmative"
        guard = self.session._guard
        if ((self._confirmation_turn == yes.input_turn_id and guard.revoke_pending())
                or guard.revoke_affirmative()):
            self._supersede("late_caller_speech")
            return "revoked_pending_consent"
        return "unbound_or_settled"

    def _needs_split_reply_wait(self):
        if not self._parts:
            return True
        if self._final_received:
            return False
        normalized = _normal_reply(" ".join(self._parts))
        return bool(normalized) and (
            normalized in _AFFIRMATIVES
            or any(phrase.startswith(normalized + " ") for phrase in _AFFIRMATIVES)
        )

    async def _settle_after_endpoint(self, wait_for_reply):
        # Deepgram can send finalized segments before an empty finalize response.
        await asyncio.sleep(STT_SETTLE_SECONDS)
        # Extend a delivered-proposal reply only while it is still empty or an unfinalized
        # affirmative/prefix fragment that could split across ordinary is_final messages.
        # A provider finalization dispatches immediately and a new onset revokes the proposal.
        if wait_for_reply and self._needs_split_reply_wait() and self.session._guard.bank.has_delivered_proposal:
            await asyncio.sleep(EMPTY_REPLY_STT_LIMIT - STT_SETTLE_SECONDS)
        self._settle = None
        await self._dispatch(reply_timeout=wait_for_reply)

    def _supersede(self, reason):
        self._confirmation_turn = None
        thinking = self.session._reply is None
        turn = self.session._guard.supersede(discard=thinking)
        if self._dob_task is not None:
            self._dob_task.cancel()
            self._dob_task = None
        if turn is not None and thinking:
            self.session._emit("turn_superseded", turn_id=turn, reason=reason)

    async def _dispatch(self, *, reply_timeout=False):
        if not self._endpoint or self.session._failed:
            return
        self._endpoint = False
        self._accept_segments = False
        self._final_received = False
        if self._settle is not None:
            self._settle.cancel()
            self._settle = None
        text = " ".join(self._parts)
        self._parts.clear()
        sources, self._part_sources = self._part_sources, set()
        segments, self._part_segments = self._part_segments, []
        if self._continued_parts:
            # A fresh final is necessary. A fresh cancellation stands on its own,
            # and joining segments must never construct a new bank affirmative.
            combined = " ".join([*self._continued_parts, text])
            if text and _normal_reply(text) not in _CANCELLATIONS and _normal_reply(combined) not in _AFFIRMATIVES:
                text = combined
                sources.update(self._continued_sources)
                segments = self._continued_segments + segments
            self._continued_parts.clear()
            self._continued_sources.clear()
            self._continued_segments.clear()
        tokens, self._dob_tokens = self._dob_tokens, []
        if not text:
            self.session._emit("caller_empty")
            if reply_timeout:
                await self._repeat_terms("no_final_at_reply_deadline", "", None, ())
            return
        source = next(iter(sources)) if len(sources) == 1 else None
        normalized = _normal_reply(text)
        if self.session.withdrawal_window and self.session._guard.bank.has_delivered_proposal:
            incomplete = normalized and normalized not in _AFFIRMATIVES and any(
                phrase.startswith(normalized + " ") for phrase in _AFFIRMATIVES)
            if (normalized in _AFFIRMATIVES and source is None) or incomplete:
                if await self._repeat_terms("unbound_or_incomplete_confirmation", text, source, segments):
                    return
        self._supersede("new_caller_final")
        if self.session._break_playback():
            await self.broadcast_interruption()
        self._input_serial += 1
        turn = self._input_serial
        self.session._guard.current = turn
        if _normal_reply(text) in _AFFIRMATIVES and self.session._guard.bank.has_pending_proposal:
            self._confirmation_turn = turn
        candidates = [t for t in tokens if t.frame.text.strip() in text and text.count(t.text)==1]
        if self.session._local_dob:
            candidates = [token for token in candidates if type(source) is int and source > 0
                          and token.frame.metadata.get(SOURCE_OCCURRENCE) == source]
        if len(candidates)==1:
            task = self.create_task(self._recover_then_respond(turn,text,source,tuple(segments),self._model_version,candidates[0]),
                                    f"voice_dob_turn_{turn}")
            self._dob_task = task
        else:
            self.session._emit("caller_final", text=text, model_version=self._model_version,
                               input_turn_id=turn, source_occurrence=source, source_segment_ids=tuple(segments))
            task = self.create_task(self._respond(turn, text, source), f"voice_agent_turn_{turn}")
        self._turn_tasks.add(task)
        task.add_done_callback(self._turn_tasks.discard)

    async def _repeat_terms(self, reason, words, source, segments):
        repeat = getattr(self.session._guard.bank, "repeat_unclear_confirmation", None)
        if self.session._failed or self.session._reply is not None or repeat is None:
            return False
        terms = repeat(reason=reason, words=words, occurrence=source, segments=segments)
        if not terms:
            return False
        self._confirmation_turn = None
        self.session._guard.supersede(discard=False)
        await self._speak(terms, format_for_tts(terms, expand_card_endings=False), None)
        return True

    async def _recover_then_respond(self, turn, primary, source, segments, model_version, candidate):
        started = self.session.elapsed()
        evidence = {"input_turn_id":turn, "source_occurrence":source, "primary_text":primary,
                    "primary_final_ms":started, "date_token":candidate.text,
                    "provider_start_seconds":candidate.start, "provider_end_seconds":candidate.end}
        self.session.dob_diagnostics.append(evidence)
        text = primary
        try:
            observed = await self.session._recover_dob(candidate.frame,candidate.start,candidate.end)
            evidence["secondary"] = observed
            lexical = None
            if observed.get("outcome") == "recognized":
                if self.session._local_dob:
                    from .local_dob import grounded_local_date
                    lexical = grounded_local_date(candidate, observed)
                else:
                    lexical = grounded_date(candidate, observed)
            if not lexical and self.session._recover_dob_remote is not None:
                evidence["local_secondary"] = observed
                remote_observed = await self.session._recover_dob_remote(candidate.frame, candidate.start, candidate.end)
                evidence["secondary"] = remote_observed
                if remote_observed.get("outcome") == "recognized":
                    lexical = grounded_date(candidate, remote_observed)
            if lexical:
                text = primary.replace(candidate.text,lexical,1)
                evidence["outcome"] = "grounded_month"
            else:
                evidence["outcome"] = "unresolved"
        except asyncio.CancelledError:
            evidence["outcome"] = "superseded"
            raise
        except Exception as exc:
            evidence.update(outcome="unavailable", error=type(exc).__name__)
        finally:
            evidence["elapsed_ms"] = round(self.session.elapsed()-started,3)
            if self._dob_task is asyncio.current_task():
                self._dob_task = None
        if self.session._guard.current != turn or self.session._failed:
            evidence["outcome"] = "superseded"
            return
        evidence["delivered_text"] = text
        self.session._emit("caller_final",text=text,model_version=model_version,
                           input_turn_id=turn,source_occurrence=source,source_segment_ids=segments)
        await self._respond(turn,text,source)

    async def _respond(self, turn, text, source):
        loop = asyncio.get_running_loop()
        guard = self.session._guard
        if guard.current != turn or self.session._failed:
            return
        if self.session.withdrawal_window and _normal_reply(text) in _AFFIRMATIVES and guard.bank.has_pending_proposal:
            # Recognition latency cannot consume the caller's withdrawal window.
            # Allow onset detection to finish for speech started at its far edge.
            self._confirmation_turn = turn
            wait = WITHDRAWAL_SECONDS + VAD_START
            self.session._emit("confirmation_wait", input_turn_id=turn, source_occurrence=source, wait_ms=1000 * wait)
            await asyncio.sleep(wait)
            if guard.current != turn or self.session._failed:
                return
        first_token_t_ms = None

        def emit_token(t_ms):
            if guard.current == turn:
                self.session._emit("llm_token", t_ms=t_ms)

        def token():
            nonlocal first_token_t_ms
            if first_token_t_ms is None:
                first_token_t_ms = self.session.elapsed()
                loop.call_soon_threadsafe(emit_token, first_token_t_ms)

        def respond():
            bind_source = getattr(guard.bank, "bind_voice_caller", None)
            with bind_source(turn, source) if bind_source is not None else nullcontext():
                reply = self.session.agent.respond(text, on_model_token=token, turn_scope=lambda: guard.scope(turn))
            completed_at = self.session.elapsed()
            # Normalize bank INR amounts and standalone EMI acronyms for speech synthesis
            # without expanding a non-verbatim model card ending on a pending proposal.
            with guard.scope(turn):
                spoken = format_for_tts(reply, expand_card_endings=False)
                if not guard.bank.has_pending_proposal:
                    spoken = _format_card_endings(spoken)
            return reply, spoken, completed_at

        try:
            reply, spoken, completed_at = await asyncio.to_thread(respond)
            if self.session._failed or guard.current != turn:
                return
            self.session._emit("llm_done", t_ms=completed_at)
            await self._speak(reply, spoken, turn)
        except _Superseded:
            pass
        except Exception as error:
            if guard.current == turn:
                if isinstance(error, (BudgetExceeded, CompletionLimit, WallTimeLimit)):
                    self.session._cap(error.reason)
                else:
                    if isinstance(error,ModelError):
                        self.session.model_diagnostic = error.diagnostic
                    self.session._fail("model_error")
        finally:
            if self._confirmation_turn == turn:
                self._confirmation_turn = None
            if guard.current == turn:
                guard.current = None

    async def _speak(self, reply, spoken, turn):
        # Pipecat Deepgram may add a trailing space before sending Speak.
        chars = len(spoken) + 1
        if self.session.tts_chars + chars > self.session.caps.agent_chars:
            self.session._cap("tts_characters")
            return
        self.session.tts_chars += chars
        self.session._serial += 1
        reply_id = self.session._serial
        context_id = f"voice-reply-{reply_id}"
        tts_text = spoken if spoken != reply else None
        is_proposal = bool(self.session._guard.bank.has_pending_proposal
                           and not self.session._guard.bank.has_delivered_proposal)
        self.session._reply = _Reply(reply_id, reply, context_id, self.session.buffer_playout(),
                                     tts_text=tts_text, is_proposal_readback=is_proposal)
        self.session._emit("agent_text", turn_id=reply_id, text=reply, tts_text=tts_text, input_turn_id=turn)
        await self.push_frame(ReplySpeakFrame(spoken, append_to_context=False, reply_context_id=context_id))


class _Output(FrameProcessor):
    def __init__(self, session):
        super().__init__()
        self.session = session

    async def _forward_audio(self, reply, frame, direction):
        self.session._emit("audio_chunk", turn_id=reply.id, audio=frame.audio, sample_rate=frame.sample_rate,
                           samples=len(frame.audio) // 2, total_samples=reply.samples if reply.buffered else None,
                           leading_silence_samples=reply.leading_silence_samples)
        await self.push_frame(frame, direction)

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        reply = self.session._reply
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, (TTSStartedFrame, TTSAudioRawFrame,
                                                                         TTSStoppedFrame, TTSStreamClosedFrame)):
            if not reply or reply.closed or frame.context_id != reply.context_id:
                if not isinstance(frame, TTSStreamClosedFrame):
                    self.session._emit("tts_unmatched_frame", context_id=frame.context_id, reason=type(frame).__name__)
                return
            if isinstance(frame, TTSStartedFrame):
                reply.starts += 1
            elif isinstance(frame, TTSStoppedFrame):
                reply.stops += 1
                if reply.buffered:
                    reply.buffered_stop = frame
                    return
            elif isinstance(frame, TTSAudioRawFrame):
                if not reply.starts or reply.stops:
                    self.session._emit("tts_unmatched_frame", context_id=frame.context_id, reason="audio_outside_stream")
                    return
                if (frame.sample_rate, frame.num_channels) != (OUTPUT_RATE, 1) or len(frame.audio) % 2:
                    self.session._fail("output_format")
                    return
                if not reply.samples:
                    self.session._emit("tts_first_audio", turn_id=reply.id)
                reply.samples += len(frame.audio) // 2
                reply.meter.add(frame.audio)
                if reply.is_proposal_readback and self.session._readback_auditor is not None:
                    limit = 60 * OUTPUT_RATE * 2
                    if len(reply.readback_pcm) < limit:
                        reply.readback_pcm.extend(frame.audio[:limit - len(reply.readback_pcm)])
                if reply.buffered:
                    reply.frames.append(frame)
                else:
                    await self._forward_audio(reply, frame, direction)
                return
            else:
                reply.closed = True
                reply.signal = reply.meter.finish()
                if (reply.is_proposal_readback and self.session._readback_auditor is not None
                        and not reply.incomplete_reason and reply.readback_pcm):
                    reply.readback_audit_task = asyncio.create_task(self.session._run_readback_audit(reply))
                if reply.frames:
                    reply.leading_silence_samples = leading_silence_samples(
                        b"".join(chunk.audio for chunk in reply.frames), reply.sample_rate)
                for audio in reply.frames:
                    if self.session._reply is not reply:
                        return
                    await self._forward_audio(reply, audio, direction)
                reply.frames.clear()
                if reply.buffered_stop is not None:
                    await self.push_frame(reply.buffered_stop, direction)
                self.session._emit("audio_end", turn_id=reply.id, text=reply.text,
                                   sample_rate=reply.sample_rate, samples=reply.samples, context_id=reply.context_id,
                                   starts=reply.starts, stops=reply.stops, signal=reply.signal,
                                   reason=reply.incomplete_reason)
                return
        await self.push_frame(frame, direction)


class VoicePipeline:
    def __init__(self, agent, stt, tts, *, input_processor=None, output_processor=None, vad=False, buffer_playout=None,
                 source_processor=None, readback_auditor=None):
        self.agent = agent
        self.withdrawal_window = vad and getattr(agent, "version", None) == "v1"
        local = getattr(stt, "recover_dob_locally", None) if getattr(agent, "version", None) == "v1" else None
        remote = getattr(stt, "recover_dob", None)
        self._local_dob = local is not None
        self._recover_dob = local or remote
        self._recover_dob_remote = remote if local is not None else None
        if readback_auditor is not None:
            self._readback_auditor = readback_auditor
        else:
            from .providers import FakeTTS
            self._readback_auditor = None if isinstance(tts, FakeTTS) else LocalWhisperReadbackAuditor()
        self.dob_diagnostics = []
        self._guard = _CallGuard(agent)
        self._mark_reply_boundary = getattr(source_processor, "mark_reply_boundary", None) if self.withdrawal_window else None
        self.buffer_playout = buffer_playout or (lambda: False)
        self._fixture = bool(getattr(stt, "fake", False))
        self.caps = getattr(agent.model, "caps", Caps())
        self.cap_reason = None
        self.speech_provider_error = False
        self.model_diagnostic = {}
        self.events: asyncio.Queue[VoiceEvent] = asyncio.Queue()
        self.caller_finals: list[VoiceEvent] = []
        self.started_at = getattr(agent.bank, "started_at", perf_counter())
        self.input_samples = 0
        self.first_input_audio = asyncio.Event()
        self.tts_chars = 0
        self._serial = 0
        self._reply = None
        self._failed = False
        self._task = None
        self._ready = asyncio.Event()
        processors = [_Input(self)]
        if vad:
            from pipecat.audio.vad.vad_analyzer import VADParams
            from pipecat.processors.audio.vad_processor import VADProcessor
            if getattr(stt, "fake", False):
                from .providers import FixtureVAD
                analyzer = FixtureVAD(sample_rate=INPUT_RATE, params=VADParams(start_secs=VAD_START,
                                             stop_secs=VAD_STOP, min_volume=0.0))
            else:
                from .confirmation_vad import ConfirmationVAD
                params = VADParams(start_secs=VAD_START, stop_secs=VAD_STOP)
                analyzer = ConfirmationVAD(
                    sample_rate=INPUT_RATE, params=params,
                    awaiting_confirmation=(
                        (lambda: self._conversation.watching_for_withdrawal())
                        if self.withdrawal_window else (lambda: False)
                    ),
                    listening_for_reply=lambda: self._guard.bank.has_delivered_proposal,
                )
            processors.append(VADProcessor(vad_analyzer=analyzer))
        if source_processor is not None:
            processors.append(source_processor)
        self._conversation = _Conversation(self)
        processors.extend([stt, self._conversation, tts, _Output(self)])
        if input_processor is not None:
            processors.insert(0, input_processor)
        if output_processor is not None:
            processors.append(output_processor)
        self.worker = PipelineWorker(Pipeline(processors), enable_rtvi=False, enable_turn_tracking=False,
                                     idle_timeout_secs=None, params=PipelineParams(audio_in_sample_rate=INPUT_RATE,
                                                                                  audio_out_sample_rate=OUTPUT_RATE))
        self.runner = WorkerRunner(handle_sigint=False)

        @self.worker.event_handler("on_pipeline_started")
        async def on_start(_, _frame):
            self._ready.set()

        @self.worker.event_handler("on_pipeline_error")
        async def on_error(_, _frame):
            message = getattr(_frame, "error", "")
            if message in ("cap:audio_seconds", "cap:tts_characters"):
                self._cap(message.removeprefix("cap:"))
            else:
                self.speech_provider_error = True
                self._fail("speech_provider_error")

    def elapsed(self):
        return round((perf_counter() - self.started_at) * 1000, 3)

    @property
    def usage(self):
        return {"reserved_input_samples": self.input_samples, "reserved_tts_characters": self.tts_chars,
                "input_sample_rate": INPUT_RATE,
                "input_headroom_samples": self.caps.audio_seconds * INPUT_RATE - self.input_samples,
                "tts_headroom_characters": self.caps.agent_chars - self.tts_chars,
                "receipt": {"deepgram_nusd": 0} if self._fixture else None}

    def _emit(self, kind, *, t_ms=None, **fields):
        event = VoiceEvent(kind, self.elapsed() if t_ms is None else max(0, t_ms), **fields)
        if kind == "caller_final":
            self.caller_finals.append(event)
        self.events.put_nowait(event)

    def _cap(self, reason):
        self.cap_reason = reason
        self._fail("cost_envelope")

    def _fail(self, reason):
        if not self._failed:
            self._failed = True
            self._guard.stop(discard=self._reply is None)
            self._break_playback()
            self._emit("error", reason=reason)

    async def start(self):
        await self.runner.add_workers(self.worker)
        self._task = asyncio.create_task(self.runner.run())
        await asyncio.wait_for(self._ready.wait(), timeout=20)

    async def input_pcm(self, pcm16, *, source_occurrence=None, source_padding_samples=0):
        frame = InputAudioRawFrame(audio=pcm16, sample_rate=INPUT_RATE, num_channels=1)
        if source_occurrence is not None:
            frame.metadata[SOURCE_OCCURRENCE] = source_occurrence
            if source_padding_samples:
                frame.metadata[SOURCE_PADDING_SAMPLES] = source_padding_samples
        await self.worker.queue_frame(frame)

    async def caller_end(self, *, source_occurrence=None):
        frame = KnownCallerEnd()
        if source_occurrence is not None:
            frame.metadata[SOURCE_OCCURRENCE] = source_occurrence
        await self.worker.queue_frame(frame)

    async def _run_readback_audit(self, reply):
        pcm = bytes(reply.readback_pcm)
        reply.readback_pcm.clear()
        result = await self._readback_auditor.audit_pcm(reply.text, pcm, reply.sample_rate)
        reply.readback_audit = result
        self._emit("readback_audit", turn_id=reply.id, text=result.get("transcript", ""),
                   reason=result.get("reason", ""), context_id=reply.context_id)
        return result

    async def await_readback_audit(self, turn_id):
        reply = self._reply
        if reply is None or reply.id != turn_id or reply.readback_audit_task is None:
            return None
        try:
            return await asyncio.shield(reply.readback_audit_task)
        except asyncio.CancelledError:
            return None

    def _break_playback(self):
        reply = self._reply
        if reply is None:
            return False
        self._reply = None
        if reply.readback_audit_task is not None and not reply.readback_audit_task.done():
            reply.readback_audit_task.cancel()
        self._guard.played("", completed=False)
        self._emit("interrupted", turn_id=reply.id, context_id=reply.context_id, sample_rate=reply.sample_rate,
                   samples=reply.samples, starts=reply.starts, stops=reply.stops)
        return True

    async def interrupt(self):
        if self._break_playback():
            await self.worker.queue_frame(InterruptionFrame())

    def is_current(self, turn_id):
        return self._reply is not None and self._reply.id == turn_id

    def fail_playout(self, turn_id):
        if not self.is_current(turn_id):
            return False
        self._fail("playout_verification_failed")
        return True

    def ack_played(self, turn_id, *, completed, delivered_text=""):
        reply = self._reply
        if reply is None or turn_id != reply.id:
            return False
        if completed and (not reply.closed or reply.incomplete_reason or delivered_text != reply.text):
            return False
        self._reply = None
        audit = None
        if completed:
            if reply.readback_audit is not None:
                audit = reply.readback_audit
            elif reply.readback_audit_task is not None:
                if reply.readback_audit_task.done() and not reply.readback_audit_task.cancelled():
                    try:
                        audit = reply.readback_audit_task.result()
                    except Exception as exc:
                        audit = {"verified": False, "reason": "readback_audit_error", "error": type(exc).__name__, "transcript": ""}
                else:
                    reply.readback_audit_task.cancel()
                    audit = {"verified": False, "reason": "readback_audit_incomplete", "transcript": ""}
        elif reply.readback_audit_task is not None and not reply.readback_audit_task.done():
            reply.readback_audit_task.cancel()
        played_text = delivered_text if reply.text.startswith(delivered_text) else ""
        self._guard.played(played_text, completed=completed, readback_audit=audit)
        if completed and self._mark_reply_boundary and self._guard.bank.has_delivered_proposal:
            self._mark_reply_boundary()
        self._emit("played" if completed else "interrupted", turn_id=turn_id, text=delivered_text)
        return True

    def stop_authority(self):
        """Revoke model writes before transport or worker teardown can yield."""
        self._guard.stop(discard=self._reply is None)
        self._failed = True

    async def close(self):
        self.stop_authority()
        self._break_playback()
        if self._task is not None:
            await self.runner.cancel(reason="Voice session closed")
            await asyncio.wait_for(self._task, timeout=7)
