"""Attribute incoming WebRTC samples to speech detected on the server."""

from collections import deque
from math import isfinite
import numpy as np
import webrtcvad

from pipecat.frames.frames import EndFrame, InputAudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from .core import INPUT_RATE, SOURCE_OCCURRENCE, VAD_START, VAD_STOP


BROWSER_PCM = "browser_vad_pcm"
QUIET_BOUNDARY_SAMPLES = INPUT_RATE * 80 // 1000
# Physical microphones carry thermal/room floor well above +-1 LSB (-90 dBFS).
# Audio strictly below -48 dBFS RMS (~130 int16) and -36 dBFS peak (~519 int16) is
# quiet room ambient noise; borderline audio up to -42 dBFS requires non-speech from
# a caller-owned WebRTC VAD instance (never a shared global stateful detector).
QUIET_BOUNDARY_RMS = 10 ** (-48 / 20) * 32768
QUIET_BOUNDARY_PEAK = round(10 ** (-36 / 20) * 32768)
QUIET_BORDERLINE_RMS = 10 ** (-42 / 20) * 32768


def at_codec_floor(audio):
    """A silent decoded Opus stream can contain one least-significant bit of resampler dither."""
    pcm = np.frombuffer(audio, dtype="<i2")
    return bool(pcm.size and pcm.min() >= -1 and pcm.max() <= 1)


def is_quiet_boundary_audio(audio, *, sample_rate=INPUT_RATE, vad=None):
    """Accept digital codec floor or quiet physical-mic room noise that is non-speech."""
    if at_codec_floor(audio):
        return True
    pcm = np.frombuffer(audio, dtype="<i2")
    if not pcm.size:
        return False
    rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
    peak = int(np.max(np.abs(pcm.astype(np.int32))))
    frame_bytes = sample_rate // 100 * 2  # 10 ms WebRTC VAD frame
    vad_speech = False
    if vad is not None and frame_bytes > 0 and len(audio) >= frame_bytes:
        complete = len(audio) - len(audio) % frame_bytes
        for offset in range(0, complete, frame_bytes):
            if vad.is_speech(audio[offset:offset + frame_bytes], sample_rate):
                vad_speech = True
    if rms <= QUIET_BOUNDARY_RMS and peak <= QUIET_BOUNDARY_PEAK:
        return True
    if vad is not None and rms <= QUIET_BORDERLINE_RMS and not vad_speech:
        return True
    return False


def _onset_start(frames, start_secs=VAD_START):
    """Extend the detector's confirmed lead only across a measured onset after codec-floor PCM."""
    if type(start_secs) not in (int, float) or not isfinite(start_secs) or start_secs < 0:
        start_secs = VAD_START
    if start_secs == 0:
        return len(frames)
    remaining = round(min(start_secs, VAD_START) * INPUT_RATE)
    first_confirmed = len(frames)
    while first_confirmed and len(frames[first_confirmed-1].audio) // 2 <= remaining:
        first_confirmed -= 1
        remaining -= len(frames[first_confirmed].audio) // 2
    boundary = None
    quiet = 0
    for i, frame in enumerate(frames):
        if not at_codec_floor(frame.audio):
            quiet = 0
        else:
            if not quiet:
                start = i
            quiet += len(frame.audio) // 2
            if quiet >= QUIET_BOUNDARY_SAMPLES:
                boundary = start
    # An earlier sound separated by a real quiet gap remains unowned. Without a
    # measured leading boundary, a long history alone never extends the normal tag.
    return boundary if boundary is not None else first_confirmed


def _tag(frame, occurrence):
    frame.metadata.pop(SOURCE_OCCURRENCE, None)
    frame.metadata.pop(BROWSER_PCM, None)
    if occurrence is not None:
        frame.metadata[SOURCE_OCCURRENCE] = occurrence
        frame.metadata[BROWSER_PCM] = True


class BrowserSpeechSources(FrameProcessor):
    def __init__(self, on_start):
        super().__init__()
        self.on_start = on_start
        self.current = 0
        self.speaking = False
        self._preroll = deque()
        self._samples = 0
        self._pre_readback_frames = 0
        self._crossed_readback = False
        self._recent_quiet = None
        self._needs_reply_gap = False
        self._quiet_vad = webrtcvad.Vad(3)

    def mark_reply_boundary(self):
        """Buffered microphone frames from before the terms played cannot belong to the next answer."""
        self._pre_readback_frames = len(self._preroll)
        self._needs_reply_gap = self._recent_quiet is not None and self._recent_quiet < QUIET_BOUNDARY_SAMPLES
        if self.speaking:
            self._crossed_readback = True

    async def _release(self, direction, occurrence=None):
        frame = self._preroll.popleft()
        self._samples -= len(frame.audio) // 2
        if self._pre_readback_frames:
            self._pre_readback_frames -= 1
            occurrence = None
        _tag(frame, occurrence)
        await self.push_frame(frame, direction)

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, InputAudioRawFrame):
                self._recent_quiet = (min(QUIET_BOUNDARY_SAMPLES, (self._recent_quiet or 0) + len(frame.audio) // 2)
                                      if is_quiet_boundary_audio(frame.audio, vad=self._quiet_vad) else 0)
                if self._recent_quiet >= QUIET_BOUNDARY_SAMPLES:
                    self._needs_reply_gap = False
                if not self.speaking:
                    # Silero needs sustained evidence after the first actual sound. Keep at
                    # most one endpoint window, then inspect that PCM when speech is confirmed.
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
                start = _onset_start(self._preroll, frame.start_secs)
                # A late detector onset can belong to speech already in progress at readback.
                # Its trailing words cannot become a second, independently started answer.
                self._crossed_readback = self._needs_reply_gap or any(
                    not is_quiet_boundary_audio(self._preroll[i].audio) for i in range(start, self._pre_readback_frames))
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
