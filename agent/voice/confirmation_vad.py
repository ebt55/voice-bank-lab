"""Detect a caller's reply to played terms and short withdrawals while a decision is pending."""

from collections import deque

import webrtcvad
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADState

from .browser_source import QUIET_BOUNDARY_SAMPLES, is_quiet_boundary_audio


class _ReplySpeech:
    """Corroborate weak Silero speech with consecutive WebRTC decisions on the same microphone."""

    def __init__(self, sample_rate, preceding_bytes, *, quiet_at_readback):
        self.classifier = webrtcvad.Vad(3)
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
        self.scores = deque(maxlen=4)

    def supports(self, audio, score):
        # Silero's first 32 ms block may include the tail of a packet from before the acknowledgement.
        if self.skip:
            excluded = min(self.skip, len(audio))
            self.skip -= excluded
            audio = audio[excluded:]
        data = self.tail + audio
        complete = len(data) - len(data) % self.frame_bytes
        self.tail = data[complete:]
        # Feed every 10 ms frame to the stateful classifier, including silence.
        votes = []
        for offset in range(0, complete, self.frame_bytes):
            frame = data[offset:offset + self.frame_bytes]
            voiced = self.classifier.is_speech(frame, self.rate)
            self.frames += 1
            self.consecutive_voiced = self.consecutive_voiced + 1 if voiced else 0
            if self.first_voice_pending:
                quiet = is_quiet_boundary_audio(frame, sample_rate=self.rate)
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
        supported = bool(votes) and all(votes) and max(self.scores) >= .20
        # At a silent readback boundary the native volume smoother starts cold. Only
        # after 100 ms of uninterrupted post-ACK WebRTC speech plus a Silero vote
        # can two subsequent loud scoring blocks establish this immediate onset.
        self.immediate_supported = self.immediate and self.frames <= 32 and self.consecutive_voiced >= 10 and supported
        return supported


class ConfirmationVAD(SileroVADAnalyzer):
    def __init__(self, *, awaiting_confirmation, listening_for_reply=None, **kwargs):
        super().__init__(**kwargs)
        self._awaiting_confirmation = awaiting_confirmation
        self._listening_for_reply = listening_for_reply
        self._reply_speech = None
        self._quiet_samples = 0
        self._quiet_vad = webrtcvad.Vad(3)
        self._ordinary_start = self.params.start_secs
        self._last_state = VADState.QUIET

    def voice_confidence(self, buffer):
        score = super().voice_confidence(buffer)
        if self._reply_speech is not None:
            probability = score.item() if hasattr(score, "item") else score
            if self._reply_speech.supports(buffer, probability):
                return max(self.params.confidence, probability)
        return score

    async def analyze_audio(self, buffer):
        reply_open = self._listening_for_reply is not None and self._listening_for_reply()
        if reply_open:
            if self._reply_speech is None:
                self._reply_speech = _ReplySpeech(self.sample_rate, len(self._vad_buffer),
                                                  quiet_at_readback=self._quiet_samples >= QUIET_BOUNDARY_SAMPLES)
        else:
            self._reply_speech = None
        # Silence can establish the start boundary before the receipt of the readback.
        # The new classifier still receives exclusively post-readback audio.
        self._quiet_samples = (min(QUIET_BOUNDARY_SAMPLES, self._quiet_samples + len(buffer)//2)
                               if is_quiet_boundary_audio(buffer, sample_rate=self.sample_rate, vad=self._quiet_vad) else 0)
        # Three consecutive 32 ms frames can catch a short answer. Change the
        # onset duration only between utterances: set_params resets VAD counters.
        if self._last_state == VADState.QUIET:
            seconds = .096 if reply_open or self._awaiting_confirmation() else self._ordinary_start
            if self._reply_speech is not None and self._reply_speech.immediate_supported:
                seconds = .064
            if self.params.start_secs != seconds:
                self.set_params(self.params.model_copy(update={"start_secs": seconds}))
        self._last_state = await super().analyze_audio(buffer)
        return self._last_state
