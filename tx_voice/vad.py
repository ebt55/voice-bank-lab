"""Noise-floor-aware confirmation VAD and quiet boundary detection."""

from __future__ import annotations

from collections import deque
from math import isfinite

import webrtcvad
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection

from agent.voice.browser_source import (
    BROWSER_PCM,
    QUIET_BORDERLINE_RMS,
    QUIET_BOUNDARY_PEAK,
    QUIET_BOUNDARY_RMS,
    QUIET_BOUNDARY_SAMPLES,
    BrowserSpeechSources,
    _tag,
    at_codec_floor,
    is_quiet_boundary_audio,
)
from agent.voice.confirmation_vad import ConfirmationVAD as NoiseFloorConfirmationVAD
from agent.voice.core import INPUT_RATE, SOURCE_OCCURRENCE, VAD_START, VAD_STOP


def _tx_onset_start(frames, start_secs: float = VAD_START, *, sample_rate: int = INPUT_RATE) -> int:
    """Extend confirmed onset only across a quiet boundary (including -45 dBFS room hum via WebRTC VAD)."""
    if type(start_secs) not in (int, float) or not isfinite(start_secs) or start_secs < 0:
        start_secs = VAD_START
    if start_secs == 0:
        return len(frames)
    remaining = round(min(start_secs, VAD_START) * sample_rate)
    first_confirmed = len(frames)
    while first_confirmed and len(frames[first_confirmed - 1].audio) // 2 <= remaining:
        first_confirmed -= 1
        remaining -= len(frames[first_confirmed].audio) // 2
    boundary = None
    quiet = 0
    quiet_vad = webrtcvad.Vad(3)
    for i, frame in enumerate(frames):
        if not is_quiet_boundary_audio(frame.audio, sample_rate=sample_rate, vad=quiet_vad):
            quiet = 0
        else:
            if not quiet:
                start = i
            quiet += len(frame.audio) // 2
            if quiet >= QUIET_BOUNDARY_SAMPLES:
                boundary = start
    return boundary if boundary is not None else first_confirmed


class TxBrowserSpeechSources(BrowserSpeechSources):
    """BrowserSpeechSources subclass passing WebRTC VAD consistently across every quiet-boundary check."""

    async def process_frame(self, frame, direction):
        await super(BrowserSpeechSources, self).process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, InputAudioRawFrame):
                rate = getattr(frame, "sample_rate", INPUT_RATE) or INPUT_RATE
                self._recent_quiet = (
                    min(QUIET_BOUNDARY_SAMPLES, (self._recent_quiet or 0) + len(frame.audio) // 2)
                    if is_quiet_boundary_audio(frame.audio, sample_rate=rate, vad=self._quiet_vad)
                    else 0
                )
                if self._recent_quiet >= QUIET_BOUNDARY_SAMPLES:
                    self._needs_reply_gap = False
                if not self.speaking:
                    self._preroll.append(frame)
                    self._samples += len(frame.audio) // 2
                    while self._samples - len(self._preroll[0].audio) // 2 >= round(VAD_STOP * INPUT_RATE):
                        await self._release(direction)
                    return
                _tag(frame, None if self._crossed_readback else self.current)
            elif isinstance(frame, VADUserStartedSpeakingFrame) and not self.speaking:
                self.current += 1
                self.speaking = True
                self.on_start(self.current)
                frame.metadata[SOURCE_OCCURRENCE] = self.current
                await self.push_frame(frame, direction)
                start = _tx_onset_start(self._preroll, frame.start_secs, sample_rate=INPUT_RATE)
                boundary_vad = webrtcvad.Vad(3)
                self._crossed_readback = self._needs_reply_gap or any(
                    not is_quiet_boundary_audio(
                        self._preroll[i].audio,
                        sample_rate=getattr(self._preroll[i], "sample_rate", INPUT_RATE) or INPUT_RATE,
                        vad=boundary_vad,
                    )
                    for i in range(start, self._pre_readback_frames)
                )
                for _ in range(start):
                    await self._release(direction)
                while self._preroll:
                    await self._release(direction, None if self._crossed_readback else self.current)
                return
            elif isinstance(frame, VADUserStoppedSpeakingFrame) and self.speaking:
                frame.metadata[SOURCE_OCCURRENCE] = self.current
                self.speaking = False
                self._crossed_readback = False
            elif isinstance(frame, EndFrame):
                while self._preroll:
                    await self._release(direction)
        await self.push_frame(frame, direction)


class _TxReplySpeech:
    """Corroborate weak Silero speech with WebRTC VAD, passing VAD to quiet-boundary checks."""

    def __init__(self, sample_rate: int, preceding_bytes: int, *, quiet_at_readback: bool) -> None:
        self.classifier = webrtcvad.Vad(3)
        self._boundary_vad = webrtcvad.Vad(3)
        self.rate = sample_rate
        self.frame_bytes = sample_rate // 100 * 2
        self.skip = preceding_bytes
        self.tail = b""
        self.quiet_frames = 0
        self.ready = quiet_at_readback
        self.first_voice_pending = quiet_at_readback
        self.immediate = quiet_at_readback
        self.frames = 0
        self.consecutive_voiced = 0
        self.immediate_supported = False
        self.scores: deque[float] = deque(maxlen=4)

    def supports(self, audio: bytes, score: float) -> bool:
        if self.skip:
            excluded = min(self.skip, len(audio))
            self.skip -= excluded
            audio = audio[excluded:]
        data = self.tail + audio
        complete = len(data) - len(data) % self.frame_bytes
        self.tail = data[complete:]
        votes = []
        for offset in range(0, complete, self.frame_bytes):
            frame = data[offset : offset + self.frame_bytes]
            voiced = self.classifier.is_speech(frame, self.rate)
            self.frames += 1
            self.consecutive_voiced = self.consecutive_voiced + 1 if voiced else 0
            if self.first_voice_pending:
                quiet = is_quiet_boundary_audio(frame, sample_rate=self.rate, vad=self._boundary_vad)
                self.quiet_frames = self.quiet_frames + 1 if quiet else 0
                if not quiet or self.quiet_frames >= 8:
                    self.first_voice_pending = False
                    if quiet:
                        self.immediate = False
            if not self.ready:
                self.quiet_frames = 0 if voiced else self.quiet_frames + 1
                self.ready = self.quiet_frames >= 8
            votes.append(voiced)
        if not self.ready:
            return False
        self.scores.append(score)
        supported = bool(votes) and all(votes) and max(self.scores) >= 0.20
        self.immediate_supported = (
            self.immediate and self.frames <= 32 and self.consecutive_voiced >= 10 and supported
        )
        return supported


class TxConfirmationVAD(NoiseFloorConfirmationVAD):
    """ConfirmationVAD subclass passing WebRTC VAD consistently on borderline -45 dBFS room hum."""

    async def analyze_audio(self, buffer):
        reply_open = self._listening_for_reply is not None and self._listening_for_reply()
        if reply_open and self._reply_speech is None:
            self._reply_speech = _TxReplySpeech(
                self.sample_rate,
                len(self._vad_buffer),
                quiet_at_readback=self._quiet_samples >= QUIET_BOUNDARY_SAMPLES,
            )
        return await super().analyze_audio(buffer)


__all__ = [
    "BROWSER_PCM",
    "NoiseFloorConfirmationVAD",
    "QUIET_BORDERLINE_RMS",
    "QUIET_BOUNDARY_PEAK",
    "QUIET_BOUNDARY_RMS",
    "QUIET_BOUNDARY_SAMPLES",
    "TxBrowserSpeechSources",
    "TxConfirmationVAD",
    "at_codec_floor",
    "is_quiet_boundary_audio",
]
