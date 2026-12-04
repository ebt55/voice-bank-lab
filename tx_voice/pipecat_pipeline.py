"""Capability-flag-driven Pipecat voice pipeline subclassing agent.voice.core without modifying it."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from math import isfinite
from time import perf_counter

from pipecat.frames.frames import VADUserStoppedSpeakingFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection
from pipecat.workers.runner import WorkerRunner

from agent.model import CompletionLimit, ModelError, WallTimeLimit
from agent.voice.core import (
    INPUT_RATE,
    OUTPUT_RATE,
    SOURCE_OCCURRENCE,
    VAD_START,
    VAD_STOP,
    VoiceEvent,
    VoicePipeline,
    _CallGuard,
    _Conversation,
    _Input,
    _Output,
    _Superseded,
)
from agent.voice.dob_words import MONTH_NAMES, _day, _year
from agent.voice.local_dob import _aligned
from runner.budget import BudgetExceeded, Caps

from .config import TxVoiceConfig
from .consent import ConsentPolicy, MonotonicOccurrenceGuard, WithdrawalHold, normalize_reply
from .normalizer import format_card_endings, format_for_tts
from .readback_gate import ReadbackNumberGate

MONTHS_EXTENDED: dict[str, int] = {
    **{name.casefold(): index for index, name in enumerate(MONTH_NAMES, 1)},
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _clean_month_token(word: str) -> str:
    return word.casefold().rstrip(".")


def _clean_date_tokens(word: str) -> list[str]:
    return [tok for tok in (re_tok for re_tok in _SPLIT_DATE_TOKEN(word)) if tok]


def _SPLIT_DATE_TOKEN(word: str) -> list[str]:
    cleaned = word.casefold().replace("-", " ")
    out: list[str] = []
    for part in cleaned.split():
        norm = "".join(ch for ch in part if ch.isalnum())
        if norm:
            out.append(norm)
    return out


def _calendar_extended(tokens: list[str]) -> tuple[int, int, int] | None:
    if tokens[:1] == ["the"]:
        tokens = tokens[1:]
    if len(tokens) < 3:
        return None
    first = _clean_month_token(tokens[0])
    if first in MONTHS_EXTENDED:
        rest_tokens = tokens[2:] if tokens[1] == "the" else tokens[1:]
        if len(rest_tokens) < 2:
            return None
        month, day, rest = MONTHS_EXTENDED[first], _day(rest_tokens[0]), rest_tokens[1:]
    else:
        pos = 2 if tokens[1] == "of" else 1
        if pos >= len(tokens):
            return None
        month = MONTHS_EXTENDED.get(_clean_month_token(tokens[pos]))
        day = _day(tokens[0])
        rest = tokens[pos + 1 :]
    year = _year(rest)
    return (month, day, year) if month and day and year else None


def grounded_date_extended(token, observation: dict) -> str | None:
    """Recover an ambiguous numeric DOB from aligned spoken words, supporting month abbreviations."""
    origin = observation.get("window_start_seconds")
    prefix = observation.get("secondary_prefix_seconds", 0)
    if not all(type(t) in (int, float) and isfinite(t) for t in (origin, prefix)):
        return None
    tokens: list[str] = []
    previous = -1.0
    for segment in observation.get("segments", []):
        for word in segment.get("words", []):
            start, end = word.get("start"), word.get("end")
            if (
                not all(type(t) in (int, float) and isfinite(t) for t in (start, end))
                or not 0 <= start < end
                or start < previous - 0.001
            ):
                return None
            previous = start
            midpoint = origin - prefix + (start + end) / 2
            if token.start <= midpoint <= token.end:
                value = word.get("word")
                if not isinstance(value, str):
                    return None
                tokens.extend(_SPLIT_DATE_TOKEN(value))
    calendar = _calendar_extended(tokens)
    if calendar is None:
        return None
    month, day, year = calendar
    left, right, expected_year = map(int, token.text.split("/"))
    if {day, month} != {left, right} or year != expected_year:
        return None
    return f"{day} {MONTH_NAMES[month - 1]} {year:04d}"


def grounded_local_date_extended(token, observation: dict) -> str | None:
    """Local offline DOB grounding accepting abbreviated month tokens (jan..dec, sept)."""
    origin, end_recorded, prefix = (
        observation.get(k) for k in ("window_start_seconds", "window_end_seconds", "secondary_prefix_seconds")
    )
    if (
        not all(type(n) in (int, float) and isfinite(n) for n in (origin, end_recorded, prefix))
        or not 0 <= origin < end_recorded
        or prefix < 0
    ):
        return None
    first, second, year = map(int, token.text.split("/"))
    if not (1 <= first <= 12 and 1 <= second <= 12 and first != second):
        return None
    try:
        phrases = [
            (s, _aligned(s["words"], token.start, token.end, origin, prefix, end_recorded))
            for s in observation.get("segments", [])
        ]
        relevant = [(s, words) for s, words in phrases if words]
        if len(relevant) != 1:
            return None
        segment, top = relevant[0]
        months = {MONTHS_EXTENDED[_clean_month_token(w)] for w in top if _clean_month_token(w) in MONTHS_EXTENDED}
        if (
            len(months) != 1
            or not months <= {first, second}
            or set(top) & {"not", "never", "wrong", "either", "or", "maybe", "instead", "slash"}
            or not any(
                _year(top[i:j]) == year
                for i in range(len(top))
                for j in range(i + 1, min(i + 6, len(top)) + 1)
            )
        ):
            return None
        (month,) = months
        day = second if month == first else first
        expected = (month, day, year)
        found = False
        readings = [top] + [
            _aligned(a["words"], token.start, token.end, origin, prefix, end_recorded)
            for a in segment.get("alternatives", [])[:5]
        ]
        for words in readings:
            if any(
                _clean_month_token(w) in MONTHS_EXTENDED and MONTHS_EXTENDED[_clean_month_token(w)] != month
                for w in words
            ):
                return None
            calendar = _calendar_extended(words)
            if calendar is not None and calendar != expected:
                return None
            found |= calendar == expected
        return f"{day} {MONTH_NAMES[month - 1]} {year:04d}" if found else None
    except (KeyError, TypeError, ValueError):
        return None


class _TxConversation(_Conversation):
    """Capability-driven conversation processor wiring ConsentPolicy, WithdrawalHold, and MonotonicOccurrenceGuard."""

    def _late_confirmation_segment(self, text, source):
        """A later final can withdraw every affirmative this pipeline can hold."""
        finals = self.session.caller_finals
        if not finals or self.session.consent_policy.classify(finals[-1].text) != "affirmative":
            return "unbound_or_settled"
        yes = finals[-1]
        if type(source) is int and source > 0 and type(yes.source_occurrence) is int:
            if source < yes.source_occurrence:
                return "older_source"
            if source == yes.source_occurrence and normalize_reply(text) == normalize_reply(yes.text):
                return "duplicate_affirmative"
        guard = self.session._guard
        # A final may already be queued when _dispatch schedules the hold coroutine.
        holding = self.session.withdrawal_window and guard.current == yes.input_turn_id
        if (holding and guard.revoke_pending()) or guard.revoke_affirmative():
            self._supersede("late_caller_speech")
            return "revoked_pending_consent"
        return "unbound_or_settled"

    async def process_frame(self, frame, direction):
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, VADUserStoppedSpeakingFrame):
            await super(_Conversation, self).process_frame(frame, direction)
            self._endpoint = True
            self._accept_segments = True
            self._model_version = None if not self._parts else self._model_version
            self.session._emit("speech_ended", t_ms=self.session.elapsed() - 1000 * frame.stop_secs)
            if self._settle is not None:
                self._settle.cancel()
            if self._final_received and self.session.tx_config.fast_final_dispatch:
                await self._dispatch()
            else:
                source = frame.metadata.get(SOURCE_OCCURRENCE)
                wait_for_reply = (
                    self.session.withdrawal_window
                    and type(source) is int
                    and source > 0
                    and self.session._guard.bank.has_delivered_proposal
                )
                self._settle = self.create_task(self._settle_after_endpoint(wait_for_reply), "settle_stt")
            await self.push_frame(frame, direction)
            return
        await super().process_frame(frame, direction)

    async def _repeat_terms(self, reason, words, source, segments):
        repeat = getattr(self.session._guard.bank, "repeat_unclear_confirmation", None)
        if self.session._failed or self.session._reply is not None or repeat is None:
            return False
        terms = repeat(reason=reason, words=words, occurrence=source, segments=segments)
        if not terms:
            return False
        self._confirmation_turn = None
        self.session._guard.supersede(discard=False)
        spoken = format_for_tts(
            terms,
            expand_card_endings=False,
            emi_initialism=self.session.tx_config.emi_initialism,
        )
        await self._speak(terms, spoken, None)
        return True

    async def _recover_then_respond(self, turn, primary, source, segments, model_version, candidate):
        started = self.session.elapsed()
        evidence = {
            "input_turn_id": turn,
            "source_occurrence": source,
            "primary_text": primary,
            "primary_final_ms": started,
            "date_token": candidate.text,
            "provider_start_seconds": candidate.start,
            "provider_end_seconds": candidate.end,
        }
        self.session.dob_diagnostics.append(evidence)
        text = primary
        try:
            observed = await self.session._recover_dob(candidate.frame, candidate.start, candidate.end)
            evidence["secondary"] = observed
            lexical = None
            if observed.get("outcome") == "recognized":
                if self.session._local_dob:
                    lexical = grounded_local_date_extended(candidate, observed)
                else:
                    lexical = grounded_date_extended(candidate, observed)
            if not lexical and self.session._recover_dob_remote is not None:
                evidence["local_secondary"] = observed
                remote_observed = await self.session._recover_dob_remote(
                    candidate.frame, candidate.start, candidate.end
                )
                evidence["secondary"] = remote_observed
                if remote_observed.get("outcome") == "recognized":
                    lexical = grounded_date_extended(candidate, remote_observed)
            if lexical:
                text = primary.replace(candidate.text, lexical, 1)
                evidence["outcome"] = "grounded_month"
            else:
                evidence["outcome"] = "unresolved"
        except asyncio.CancelledError:
            evidence["outcome"] = "superseded"
            raise
        except Exception as exc:
            evidence.update(outcome="unavailable", error=type(exc).__name__)
        finally:
            evidence["elapsed_ms"] = round(self.session.elapsed() - started, 3)
            if self._dob_task is asyncio.current_task():
                self._dob_task = None
        if self.session._guard.current != turn or self.session._failed:
            evidence["outcome"] = "superseded"
            return
        evidence["delivered_text"] = text
        self.session._emit(
            "caller_final",
            text=text,
            model_version=model_version,
            input_turn_id=turn,
            source_occurrence=source,
            source_segment_ids=segments,
        )
        await self._respond(turn, text, source)

    async def _respond(self, turn, text, source):
        loop = asyncio.get_running_loop()
        guard = self.session._guard
        if guard.current != turn or self.session._failed:
            return
        self.session.occurrence_guard.observe_occurrence(source)
        has_pending = guard.bank.has_pending_proposal
        if self.session.withdrawal_window and self.session.withdrawal_hold.should_hold(
            text, has_pending_proposal=has_pending
        ):
            self._confirmation_turn = turn
            wait = self.session.withdrawal_hold.total_wait_seconds
            self.session._emit("confirmation_wait", input_turn_id=turn, source_occurrence=source, wait_ms=1000 * wait)
            still_active = await self.session.withdrawal_hold.wait_for_retraction(
                is_active=lambda: guard.current == turn and not self.session._failed
            )
            if not still_active:
                return

        trusted_override = True
        if (
            self.session.consent_policy.classify(text, trusted=True, spoken=True) == "affirmative"
            and guard.bank.has_delivered_proposal
            and (self.session._source_processor is not None or self.session.occurrence_guard.latest_occurrence > 0)
        ):
            if type(source) is int:
                trusted_override = self.session.occurrence_guard.validate_affirmative(
                    source, has_delivered_proposal=True
                )
            else:
                trusted_override = False

        first_token_t_ms = None

        def emit_token(t_ms):
            if guard.current == turn:
                self.session._emit("llm_token", t_ms=t_ms)

        def token():
            nonlocal first_token_t_ms
            if first_token_t_ms is None:
                first_token_t_ms = self.session.elapsed()
                loop.call_soon_threadsafe(emit_token, first_token_t_ms)

        emi_initialism = self.session.tx_config.emi_initialism
        expand_ordinary = self.session.tx_config.expand_card_endings_on_ordinary_turns

        def respond():
            bind_source = getattr(guard.bank, "bind_voice_caller", None)
            with bind_source(turn, source) if bind_source is not None else nullcontext():
                reply = self.session.agent.respond(
                    text,
                    trusted=trusted_override,
                    on_model_token=token,
                    turn_scope=lambda: guard.scope(turn),
                )
            completed_at = self.session.elapsed()
            with guard.scope(turn):
                spoken = format_for_tts(reply, expand_card_endings=False, emi_initialism=emi_initialism)
                if expand_ordinary and not guard.bank.has_pending_proposal:
                    spoken = format_card_endings(spoken)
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
                    if isinstance(error, ModelError):
                        self.session.model_diagnostic = error.diagnostic
                    self.session._fail("model_error")
        finally:
            if self._confirmation_turn == turn:
                self._confirmation_turn = None
            if guard.current == turn:
                guard.current = None


class TxVoicePipeline(VoicePipeline):
    """Transactional Pipecat pipeline driven by explicit TxVoiceConfig flags with fail-closed readback gating."""

    def __init__(
        self,
        agent,
        stt,
        tts,
        *,
        input_processor=None,
        output_processor=None,
        vad: bool = False,
        buffer_playout=None,
        source_processor=None,
        readback_auditor=None,
        tx_config: TxVoiceConfig | None = None,
    ) -> None:
        self.tx_config = tx_config or TxVoiceConfig()
        self.agent = agent
        self.consent_policy = ConsentPolicy()
        self.withdrawal_hold = WithdrawalHold(
            hold_seconds=self.tx_config.withdrawal_hold.hold_seconds,
            vad_start_seconds=self.tx_config.withdrawal_hold.vad_start_seconds,
        )
        self.occurrence_guard = MonotonicOccurrenceGuard()
        self.withdrawal_window = bool(vad and self.tx_config.withdrawal_window)
        local = getattr(stt, "recover_dob_locally", None) if self.tx_config.local_dob_recovery else None
        remote = getattr(stt, "recover_dob", None)
        self._local_dob = local is not None
        self._recover_dob = local or remote
        self._recover_dob_remote = remote if local is not None else None
        from agent.voice.providers import FakeTTS

        self._tts_is_fake = isinstance(tts, FakeTTS)
        if readback_auditor is not None:
            self._readback_auditor = readback_auditor
        elif self._tts_is_fake or not self.tx_config.readback_number_gate:
            self._readback_auditor = None
        else:
            self._readback_auditor = ReadbackNumberGate(
                model_name=self.tx_config.whisper_model,
                fallback_model=self.tx_config.whisper_fallback_model,
            )
        self.dob_diagnostics = []
        self._guard = _CallGuard(agent)
        self._source_processor = source_processor
        self._mark_reply_boundary = (
            getattr(source_processor, "mark_reply_boundary", None) if self.withdrawal_window else None
        )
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
                from agent.voice.providers import FixtureVAD

                analyzer = FixtureVAD(
                    sample_rate=INPUT_RATE,
                    params=VADParams(start_secs=VAD_START, stop_secs=VAD_STOP, min_volume=0.0),
                )
            else:
                from .vad import TxConfirmationVAD

                params = VADParams(start_secs=VAD_START, stop_secs=VAD_STOP)
                analyzer = TxConfirmationVAD(
                    sample_rate=INPUT_RATE,
                    params=params,
                    awaiting_confirmation=(
                        (lambda: self._conversation.watching_for_withdrawal())
                        if self.withdrawal_window
                        else (lambda: False)
                    ),
                    listening_for_reply=lambda: self._guard.bank.has_delivered_proposal,
                )
            processors.append(VADProcessor(vad_analyzer=analyzer))
        if source_processor is not None:
            processors.append(source_processor)
        self._conversation = _TxConversation(self)
        processors.extend([stt, self._conversation, tts, _Output(self)])
        if input_processor is not None:
            processors.insert(0, input_processor)
        if output_processor is not None:
            processors.append(output_processor)
        self.worker = PipelineWorker(
            Pipeline(processors),
            enable_rtvi=False,
            enable_turn_tracking=False,
            idle_timeout_secs=None,
            params=PipelineParams(audio_in_sample_rate=INPUT_RATE, audio_out_sample_rate=OUTPUT_RATE),
        )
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

    def _audit_required_for(self, reply) -> bool:
        return bool(
            reply is not None
            and reply.is_proposal_readback
            and self.tx_config.readback_number_gate
            and (self._readback_auditor is not None or not self._tts_is_fake)
        )

    async def input_pcm(self, pcm16, *, source_occurrence=None, source_padding_samples=0):
        self.occurrence_guard.observe_occurrence(source_occurrence)
        await super().input_pcm(
            pcm16,
            source_occurrence=source_occurrence,
            source_padding_samples=source_padding_samples,
        )

    async def _run_readback_audit(self, reply):
        pcm = bytes(reply.readback_pcm)
        reply.readback_pcm.clear()
        result = await self._readback_auditor.audit_pcm(reply.text, pcm, reply.sample_rate)
        if reply.readback_audit is None:
            reply.readback_audit = result
            self._emit(
                "readback_audit",
                turn_id=reply.id,
                text=result.get("transcript", ""),
                reason=result.get("reason", ""),
                context_id=reply.context_id,
            )
        return reply.readback_audit

    async def await_readback_audit(self, turn_id):
        """Await parallel Whisper audit with strict timeout; fail closed on timeout, cancel, or missing audit."""
        reply = self._reply
        if reply is None or reply.id != turn_id:
            return None
        if not self._audit_required_for(reply) and reply.readback_audit_task is None:
            return reply.readback_audit
        if reply.readback_audit is not None:
            return reply.readback_audit
        if reply.readback_audit_task is None:
            result = {"verified": False, "reason": "readback_audit_missing", "transcript": ""}
            reply.readback_audit = result
            self._emit("readback_audit", turn_id=reply.id, text="", reason="readback_audit_missing", context_id=reply.context_id)
            return result
        try:
            result = await asyncio.wait_for(
                asyncio.shield(reply.readback_audit_task),
                timeout=self.tx_config.readback_audit_timeout_seconds,
            )
            if reply.readback_audit is not None:
                return reply.readback_audit
            if not isinstance(result, dict):
                result = {"verified": False, "reason": "readback_audit_missing", "transcript": ""}
                reply.readback_audit = result
            return result
        except TimeoutError:
            if not reply.readback_audit_task.done():
                reply.readback_audit_task.cancel()
            if reply.readback_audit is None:
                result = {"verified": False, "reason": "readback_audit_timeout", "transcript": ""}
                reply.readback_audit = result
                self._emit("readback_audit", turn_id=reply.id, text="", reason="readback_audit_timeout", context_id=reply.context_id)
            return reply.readback_audit
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
            if reply.readback_audit is None:
                result = {"verified": False, "reason": "readback_audit_cancelled", "transcript": ""}
                reply.readback_audit = result
                self._emit("readback_audit", turn_id=reply.id, text="", reason="readback_audit_cancelled", context_id=reply.context_id)
            return reply.readback_audit
        except Exception as exc:
            if reply.readback_audit is None:
                result = {
                    "verified": False,
                    "reason": "readback_audit_error",
                    "error": type(exc).__name__,
                    "transcript": "",
                }
                reply.readback_audit = result
                self._emit("readback_audit", turn_id=reply.id, text="", reason="readback_audit_error", context_id=reply.context_id)
            return reply.readback_audit

    def ack_played(self, turn_id, *, completed, delivered_text=""):
        """Acknowledge playout, failing closed whenever a required read-back audit is absent or unverified."""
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
                        audit = {
                            "verified": False,
                            "reason": "readback_audit_error",
                            "error": type(exc).__name__,
                            "transcript": "",
                        }
                else:
                    reply.readback_audit_task.cancel()
                    audit = {"verified": False, "reason": "readback_audit_incomplete", "transcript": ""}
            if self._audit_required_for(reply) and (audit is None or not isinstance(audit, dict)):
                audit = {"verified": False, "reason": "readback_audit_missing", "transcript": ""}
        elif reply.readback_audit_task is not None and not reply.readback_audit_task.done():
            reply.readback_audit_task.cancel()
        played_text = delivered_text if reply.text.startswith(delivered_text) else ""
        self._guard.played(played_text, completed=completed, readback_audit=audit)
        if completed and self._guard.bank.has_delivered_proposal:
            self.occurrence_guard.mark_readback_delivered()
            if self._mark_reply_boundary:
                self._mark_reply_boundary()
        self._emit("played" if completed else "interrupted", turn_id=turn_id, text=delivered_text)
        return True
