"""Synthetic fixtures and optional region-pinned Deepgram services."""

import asyncio
from collections import deque
from contextvars import ContextVar
from hashlib import sha256
import math
import struct
import numpy as np

from pipecat.audio.vad.vad_analyzer import VADAnalyzer
from pipecat.frames.frames import (
    ErrorFrame, InputAudioRawFrame, TranscriptionFrame, TTSAudioRawFrame, TTSSpeakFrame,
    TTSStartedFrame, TTSStoppedFrame, VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from runner.budget import Caps, SPEECH_METER, SPEECH_TARIFF, speech_cost_nusd

from .core import (
    INPUT_RATE, OUTPUT_RATE, MAX_READBACK_CHARS_PER_SECOND, SOURCE_OCCURRENCE, SOURCE_PADDING_SAMPLES, SOURCE_SEGMENT_ID,
    KnownCallerEnd, ReplyContextTTS, TTSStreamClosedFrame,
)
from .browser_source import BROWSER_PCM
from battery.audio.pcm import PLAYOUT_RMS


DEEPGRAM_REGION = "api.in.deepgram.com"
STT_MODEL = "nova-3"
TTS_MODEL = "aura-2-thalia-en"


class FixtureVAD(VADAnalyzer):
    """Energy-only onset detection for a synthetic browser tone fixture."""

    def num_frames_required(self):
        return self.sample_rate // 50

    def voice_confidence(self, buffer):
        samples = tuple(value for value, in struct.iter_unpack("<h", buffer))
        return float(sum(value * value for value in samples) > len(samples) * 280 ** 2)


class FakeSTT(FrameProcessor):
    """Release queued fixture text only after real PCM and an endpoint pass through."""

    fake = True

    def __init__(self):
        super().__init__()
        self._expected = deque()
        self._samples = 0

    def expect(self, text):
        self._expected.append(text)

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, InputAudioRawFrame):
                self._samples += len(frame.audio) // 2
                return
            if isinstance(frame, KnownCallerEnd):
                boundary = VADUserStoppedSpeakingFrame(stop_secs=0)
                boundary.metadata.update(frame.metadata)
                frame = boundary
            if isinstance(frame, VADUserStoppedSpeakingFrame):
                await self.push_frame(frame, direction)
                if self._samples and self._expected:
                    self._samples = 0
                    text = self._expected.popleft()
                    final = TranscriptionFrame(text, "fixture", "", finalized=True)
                    final.metadata.update(frame.metadata)
                    await self.push_frame(final, direction)
                return
        await self.push_frame(frame, direction)


class FakeTTS(FrameProcessor):
    """Generate a non-silent 24 kHz PCM fixture without a speech service."""

    def __init__(self):
        super().__init__()
        self._count = 0

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if not isinstance(frame, TTSSpeakFrame) or direction is not FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        self._count += 1
        context = getattr(frame, "reply_context_id", None) or f"fixture-audio-{self._count}"
        await self.push_frame(TTSStartedFrame(context_id=context), direction)
        frames = self.frame_count(frame.text)
        frequency = 350 + int.from_bytes(sha256(frame.text.encode()).digest()[:2], "big") % 280
        period = OUTPUT_RATE // 50
        block = struct.pack(f"<{period}h", *(int(3000 * math.sin(2 * math.pi * i * frequency / OUTPUT_RATE))
                                             for i in range(period)))
        for index in range(frames):
            await self.push_frame(TTSAudioRawFrame(block, OUTPUT_RATE, 1, context_id=context), direction)
            if index % 10 == 0:
                await asyncio.sleep(0)
        await self.push_frame(TTSStoppedFrame(context_id=context), direction)
        await self.push_frame(TTSStreamClosedFrame(context), direction)

    def frame_count(self, text):
        count = sum(symbol.isalnum() for symbol in text)
        return max(25 + min(250, len(text)), math.ceil(50 * count / MAX_READBACK_CHARS_PER_SECOND) + 2)


def speech_units(stt, tts, *, complete):
    samples = stt.samples_per_connection
    seconds = sum((n + INPUT_RATE - 1) // INPUT_RATE for n in samples.values())
    chars = tts.submitted_characters
    recovery = getattr(stt, "_dob_recovery", None)
    replays = {"dob_recovery_submissions": [attempt.copy() for attempt in recovery.attempts]} if recovery else {}
    if getattr(stt, "capture_source_evidence", False):
        primary = [{"fingerprint": _request_fingerprint(getattr(socket, "_websocket", None)), "samples": n}
                   for socket, n in samples.items() if hasattr(socket, "_websocket")]
        secondary = [{"fingerprint": _fingerprint(attempt.get("secondary_request_id")),
                      "samples": attempt["submitted_samples"]} for attempt in replays.get("dob_recovery_submissions", [])
                     if attempt.get("secondary_request_id") is not None]
        replays["request_meters"] = {"stt": primary + secondary,
                                    "tts": [{"fingerprint": _request_fingerprint(socket), "characters": n}
                                            for socket, n in tts.characters_per_connection.items()]}
    complete = complete and (recovery is None or recovery.meter_complete)
    return {**SPEECH_TARIFF, "meter":SPEECH_METER,
            "complete": bool(complete and not stt.uncertain and not tts.uncertain and samples and tts.connected_once),
            "stt_model":STT_MODEL, "tts_model":TTS_MODEL, "endpoint":DEEPGRAM_REGION,
            "samples_per_connection":list(samples.values()), "sample_rate":INPUT_RATE,
            "rounded_seconds":seconds, "submitted_tts_characters":chars,
            "regular_nusd":speech_cost_nusd(seconds, chars),
            "buffered_nusd":speech_cost_nusd(seconds, chars, margin=True), **replays}


def _fingerprint(request_id):
    return sha256(request_id.encode()).hexdigest() if isinstance(request_id, str) and request_id else None


def _request_fingerprint(socket):
    response = getattr(socket, "response", None)
    headers = getattr(response, "headers", None) or getattr(socket, "response_headers", None)
    return _fingerprint(headers.get("dg-request-id")) if headers is not None else None


class _SourceIntervals:
    """Map a provider socket's sample clock to injected caller occurrences."""

    PADDING = "synthetic_padding"

    def __init__(self):
        self.ranges = []

    def add(self, start, samples, occurrence, *, padding_samples=0):
        clip_end = start + samples - padding_samples
        if start < clip_end:
            self._add_range(start, clip_end, occurrence)
        if padding_samples:
            self._add_range(clip_end, start + samples, self.PADDING)

    def add_browser(self, start, audio, occurrence):
        # Word boundaries may include leading quiet, but every word must intersect
        # measured speech on its own occurrence. Quiet alone cannot ground a word.
        pcm = np.frombuffer(audio, dtype="<i2").astype(np.float64)
        width = INPUT_RATE // 100
        for offset in range(0, len(pcm), width):
            block = pcm[offset:offset+width]
            audible = np.dot(block, block) >= len(block) * (PLAYOUT_RMS * 32768) ** 2
            self._add_range(start + offset, start + offset + len(block), occurrence if audible else (BROWSER_PCM, occurrence))

    def _add_range(self, start, end, occurrence):
        if self.ranges and self.ranges[-1][1:] == (start, occurrence):
            self.ranges[-1] = (self.ranges[-1][0], end, occurrence)
        else:
            self.ranges.append((start, end, occurrence))

    def _source_for_span(self, start, end, *, allow_padding):
        if not self.ranges:
            return None
        last_sample_time = (self.ranges[-1][1] + 0.5) / INPUT_RATE
        if (not all(type(edge) in (float, int) and 0 <= edge <= last_sample_time for edge in (start, end))
                or not 0 <= start < end):
            return None
        first_sample, last_sample = round(start * INPUT_RATE), round(end * INPUT_RATE)
        if first_sample >= last_sample:
            return None
        cursor = first_sample
        owner = None
        received_source_audio = False
        for first, last, occurrence in self.ranges:
            if last <= cursor:
                continue
            if first > cursor:
                return None  # There are no submitted samples covering part of the span.
            if isinstance(occurrence, tuple) and occurrence[0] == BROWSER_PCM:
                quiet_owner = occurrence[1]
                if not allow_padding or type(quiet_owner) is not int or quiet_owner < 1 or owner not in (None, quiet_owner):
                    return None
                owner = quiet_owner
            elif occurrence != self.PADDING or not allow_padding:
                if type(occurrence) is not int or occurrence < 1 or owner not in (None, occurrence):
                    return None
                owner = occurrence
                received_source_audio = True
            cursor = last
            if cursor >= last_sample:
                return owner if received_source_audio else None
        return None

    def resolve(self, result):
        channel = getattr(result, "channel", None)
        alternatives = getattr(channel, "alternatives", None)
        words = getattr(alternatives[0], "words", None) if alternatives else None
        if words:
            boundaries = [(getattr(word, "start", None), getattr(word, "end", None)) for word in words]
            # Nova may put the start of a word in the preceding zero tail.
            # Require actual clip samples for every word, and reject any other
            # clip or unknown audio anywhere in the result's word span.
            sources = {self._source_for_span(start, end, allow_padding=True) for start, end in boundaries}
            if len(sources) != 1 or None in sources:
                return None
            left, right = min(start for start, _ in boundaries), max(end for _, end in boundaries)
            return self._source_for_span(left, right, allow_padding=True)
        start, duration = getattr(result, "start", None), getattr(result, "duration", None)
        if (not self.ranges or not all(type(value) in (float, int) and 0 <= value <= self.ranges[-1][1] / INPUT_RATE
                                      for value in (start, duration))):
            return None
        return self._source_for_span(start, start + duration, allow_padding=False)


def deepgram_services(api_key, caps=Caps(), *, smart_format=True, track_input_sources=False, enable_dob_recovery=False,
                      capture_source_evidence=False):
    """Return Pipecat SDK processors. Connections open when the worker starts."""
    from pipecat.services.deepgram.stt import DeepgramSTTService
    from pipecat.services.deepgram.tts import DeepgramTTSService
    from .dob_recovery import DOB_SOURCE, DOBRecovery

    class SpeechConnectionMeter:
        uncertain = False

        async def push_error_frame(self, error, **kwargs):
            if error.error not in ("cap:audio_seconds", "cap:tts_characters"):
                self.uncertain = True
            await super().push_error_frame(error, **kwargs)

    class MeteredSTT(SpeechConnectionMeter, DeepgramSTTService):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.samples_per_connection = {}
            self.uncertain = False
            self._source_intervals = {}
            self.capture_source_evidence = capture_source_evidence
            self.source_segments = []
            self._source_input = ContextVar("stt_input_source", default=(None, 0))
            self._result_connection = ContextVar("stt_result_connection", default=None)
            self._dob_recovery = None
            if enable_dob_recovery and smart_format:
                self._dob_recovery = DOBRecovery(self._client.listen.v1.connect, self.samples_per_connection,
                                                 caps.audio_seconds)
                self.recover_dob = self._dob_recovery.recover
                self.recover_dob_locally = self._dob_recovery.recover_local

        @property
        def source_ranges_samples(self):
            return [list(intervals.ranges) for intervals in self._source_intervals.values()]

        async def _connect(self):
            await super()._connect()
            if self._connection is not None:
                self.samples_per_connection.setdefault(self._connection, 0)

        def _build_connect_kwargs(self):
            kwargs = super()._build_connect_kwargs()
            expected = {"model":SPEECH_TARIFF["stt_model"], "language":SPEECH_TARIFF["stt_language"],
                        "encoding":"linear16", "channels":"1", "multichannel":"false", "sample_rate":str(INPUT_RATE)}
            if any(kwargs.get(name) != value for name,value in expected.items()):
                self.uncertain = True
            return kwargs

        async def process_audio_frame(self, frame, direction):
            if not track_input_sources:
                return await super().process_audio_frame(frame, direction)
            padding = BROWSER_PCM if frame.metadata.get(BROWSER_PCM) is True else frame.metadata.get(SOURCE_PADDING_SAMPLES, 0)
            token = self._source_input.set((frame.metadata.get(SOURCE_OCCURRENCE), padding))
            try:
                return await super().process_audio_frame(frame, direction)
            finally:
                self._source_input.reset(token)

        async def _on_message(self, message):
            if not track_input_sources and self._dob_recovery is None:
                return await super()._on_message(message)
            token = self._result_connection.set(self._connection)
            try:
                return await super()._on_message(message)
            finally:
                self._result_connection.reset(token)

        async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
            if isinstance(frame, TranscriptionFrame):
                connection = self._result_connection.get()
                intervals = self._source_intervals.get(connection) if track_input_sources else None
                if intervals is not None:
                    frame.metadata[SOURCE_OCCURRENCE] = intervals.resolve(frame.result)
                if capture_source_evidence:
                    result = frame.result
                    alternatives = getattr(getattr(result, "channel", None), "alternatives", None)
                    words = getattr(alternatives[0], "words", None) if alternatives else None
                    edge = lambda value: value if type(value) in (float, int) and math.isfinite(value) else None
                    index = len(self.source_segments) + 1
                    frame.metadata[SOURCE_SEGMENT_ID] = index
                    self.source_segments.append({"id": index, "source_occurrence": frame.metadata.get(SOURCE_OCCURRENCE),
                        "socket_index": list(self._source_intervals).index(connection) if intervals is not None else None,
                        "submitted_samples": self.samples_per_connection.get(connection),
                        "start": edge(getattr(result, "start", None)), "duration": edge(getattr(result, "duration", None)),
                        "words": [[edge(word.start), edge(word.end)] for word in words or ()]})
                if self._dob_recovery is not None and connection is not None:
                    frame.metadata[DOB_SOURCE] = connection
            await super().push_frame(frame, direction)

        async def run_stt(self, audio):
            samples = len(audio) // 2
            connection = self._connection
            if connection is None:
                self.uncertain = True
                yield ErrorFrame(error="No active STT socket", fatal=True)
                return
            # Hold socket objects to disambiguate reconnects. Round each connection separately.
            self.samples_per_connection.setdefault(connection, 0)
            seconds = sum((n + (samples if key is connection else 0) + INPUT_RATE-1)//INPUT_RATE
                          for key,n in self.samples_per_connection.items())
            if self._dob_recovery is not None:
                seconds += self._dob_recovery.held_seconds
            if seconds > caps.audio_seconds:
                yield ErrorFrame(error="cap:audio_seconds", fatal=True)
                return
            offset = self.samples_per_connection[connection]
            if track_input_sources:
                intervals = self._source_intervals.setdefault(connection, _SourceIntervals())
                occurrence, padding = self._source_input.get()
                microphone = padding == BROWSER_PCM
                if microphone:
                    padding = 0
                if (type(occurrence) is not int or occurrence < 1 or type(padding) is not int
                        or not 0 <= padding <= samples or (padding and audio[-2 * padding:].strip(b"\0"))):
                    occurrence, padding, microphone = None, 0, False
                if microphone:
                    intervals.add_browser(offset, audio, occurrence)
                else:
                    intervals.add(offset, samples, occurrence, padding_samples=padding)
            if self._dob_recovery is not None:
                self._dob_recovery.capture(connection, offset, audio)
            self.samples_per_connection[connection] += samples
            try:
                await connection.send_media(audio)
            except BaseException:
                self.uncertain = True
                raise
            yield None

    class MeteredTTS(SpeechConnectionMeter, ReplyContextTTS, DeepgramTTSService):
        submitted_characters = 0
        connected_once = False

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.characters_per_connection = {}

        async def _connect_websocket(self):
            await super()._connect_websocket()
            if self._websocket is not None:
                self.connected_once = True
                if capture_source_evidence:
                    self.characters_per_connection.setdefault(self._websocket, 0)
                if self._base_url != expected_websocket or self._settings.voice != SPEECH_TARIFF["tts_model"]:
                    self.uncertain = True

        async def run_tts(self, text, context_id):
            if self.submitted_characters + len(text) > caps.agent_chars:
                yield ErrorFrame(error="cap:tts_characters", fatal=True)
                return
            self.submitted_characters += len(text)
            submitted = False
            try:
                async for frame in super().run_tts(text, context_id):
                    if isinstance(frame, ErrorFrame):
                        self.uncertain = True
                    else:
                        # The SDK yields after its Speak send. Closing this generator
                        # during later playout cannot undo those submitted characters.
                        if capture_source_evidence and not submitted and self._websocket is not None:
                            socket = self._websocket
                            self.characters_per_connection[socket] = self.characters_per_connection.get(socket, 0) + len(text)
                        submitted = True
                    yield frame
            except BaseException:
                if not submitted:
                    self.uncertain = True
                raise

    expected_websocket = f"wss://{DEEPGRAM_REGION}"
    stt = MeteredSTT(api_key=api_key, base_url=f"https://{DEEPGRAM_REGION}", sample_rate=INPUT_RATE,
                     settings=DeepgramSTTService.Settings(model=STT_MODEL, language="multi", endpointing=False,
                                                         interim_results=True, punctuate=True, smart_format=smart_format))
    # Pipecat can fall back to another endpoint if custom environment construction fails.
    environment = stt._client._client_wrapper.get_environment()
    if environment.production.rstrip("/") != expected_websocket:
        raise RuntimeError("Deepgram STT did not select the configured regional endpoint")
    tts = MeteredTTS(api_key=api_key, base_url=expected_websocket, sample_rate=OUTPUT_RATE,
                     settings=DeepgramTTSService.Settings(model=TTS_MODEL, voice=TTS_MODEL))
    return stt, tts
