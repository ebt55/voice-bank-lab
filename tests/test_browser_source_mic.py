"""Verify physical-microphone quiet room noise allows confirmation while overlapping speech stays blocked."""

import asyncio
from importlib.util import find_spec
import math
import random
import struct
import unittest

VOICE_INSTALLED = all(find_spec(m) is not None for m in ("pipecat", "webrtcvad", "aiohttp", "loguru", "numpy"))

if VOICE_INSTALLED:
    from pipecat.audio.vad.vad_analyzer import VADParams
    from pipecat.frames.frames import (
        EndFrame, InputAudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    from agent.voice.browser_source import (
        BrowserSpeechSources, at_codec_floor, is_quiet_boundary_audio,
    )
    from agent.voice.confirmation_vad import ConfirmationVAD, _ReplySpeech
    from agent.voice.core import INPUT_RATE, SOURCE_OCCURRENCE, VAD_START, VAD_STOP


def _noise_frame(dbfs: float, *, seed: int, samples: int = 320) -> bytes:
    """Deterministic Gaussian-like room floor at target dBFS RMS."""
    rng = random.Random(seed)
    target_rms = (10 ** (dbfs / 20)) * 32768
    raw = [rng.gauss(0.0, target_rms) for _ in range(samples)]
    clamped = [max(-32767, min(32767, int(round(x)))) for x in raw]
    return struct.pack(f"<{samples}h", *clamped)


def _speech_like_frame(amplitude: int = 3500, *, samples: int = 320, phase: int = 0) -> bytes:
    """Voiced multi-harmonic waveform resembling speech energy well above room floor."""
    vals = []
    for i in range(samples):
        t = (phase + i) / INPUT_RATE
        sample = amplitude * (0.65 * math.sin(2 * math.pi * 190 * t) + 0.35 * math.sin(2 * math.pi * 570 * t))
        vals.append(max(-32767, min(32767, int(round(sample)))))
    return struct.pack(f"<{samples}h", *vals)


@unittest.skipUnless(find_spec("pipecat") and find_spec("webrtcvad"), "requires native voice dependencies")
class BrowserSourcePhysicalMicTests(unittest.IsolatedAsyncioTestCase):
    def test_quiet_boundary_accepts_codec_floor_and_real_mic_noise_but_rejects_speech(self):
        codec = struct.pack("<320h", *([1, -1] * 160))
        mic_76 = _noise_frame(-76.0, seed=101)
        mic_55 = _noise_frame(-55.0, seed=202)
        loud_speech = _speech_like_frame(3500)

        self.assertTrue(at_codec_floor(codec))
        self.assertFalse(at_codec_floor(mic_76))
        self.assertFalse(at_codec_floor(mic_55))
        self.assertTrue(is_quiet_boundary_audio(codec))
        self.assertTrue(is_quiet_boundary_audio(mic_76))
        self.assertTrue(is_quiet_boundary_audio(mic_55))
        self.assertFalse(is_quiet_boundary_audio(loud_speech))

    async def test_human_yes_passes_after_readback_on_76dbfs_and_55dbfs_mic_noise(self):
        for dbfs, seed in ((-76.0, 11), (-55.0, 22)):
            with self.subTest(dbfs=dbfs):
                emitted = []
                occurrences = []
                proc = BrowserSpeechSources(on_start=occurrences.append)

                async def capture(frame, _direction):
                    if isinstance(frame, InputAudioRawFrame):
                        emitted.append(frame.metadata.get(SOURCE_OCCURRENCE))

                proc.push_frame = capture

                # 1. Room noise before read-back finishes (200 ms)
                for idx in range(10):
                    await proc.process_frame(
                        InputAudioRawFrame(_noise_frame(dbfs, seed=seed + idx), INPUT_RATE, 1),
                        FrameDirection.DOWNSTREAM,
                    )
                # 2. Agent finishes read-back
                proc.mark_reply_boundary()
                self.assertFalse(proc._needs_reply_gap)

                # 3. 300 ms of quiet room floor after read-back
                for idx in range(15):
                    await proc.process_frame(
                        InputAudioRawFrame(_noise_frame(dbfs, seed=seed + 100 + idx), INPUT_RATE, 1),
                        FrameDirection.DOWNSTREAM,
                    )
                emitted.clear()

                # 4. Human speaks "Yes"
                await proc.process_frame(VADUserStartedSpeakingFrame(start_secs=0.096), FrameDirection.DOWNSTREAM)
                for idx in range(15):
                    await proc.process_frame(
                        InputAudioRawFrame(_speech_like_frame(3500, phase=idx * 320), INPUT_RATE, 1),
                        FrameDirection.DOWNSTREAM,
                    )
                await proc.process_frame(VADUserStoppedSpeakingFrame(stop_secs=VAD_STOP), FrameDirection.DOWNSTREAM)
                await proc.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)

                self.assertEqual(occurrences, [1])
                # Every spoken frame after onset must be bound to occurrence 1 (not None).
                self.assertEqual(emitted[-15:], [1] * 15)

    async def test_pre_readback_overlapping_speech_stays_unbound_on_real_mic(self):
        emitted = []
        proc = BrowserSpeechSources(on_start=lambda _: None)

        async def capture(frame, _direction):
            if isinstance(frame, InputAudioRawFrame):
                emitted.append(frame.metadata.get(SOURCE_OCCURRENCE))

        proc.push_frame = capture

        # Speech already active BEFORE read-back boundary
        for idx in range(6):
            await proc.process_frame(
                InputAudioRawFrame(_speech_like_frame(3500, phase=idx * 320), INPUT_RATE, 1),
                FrameDirection.DOWNSTREAM,
            )
        proc.mark_reply_boundary()
        self.assertTrue(proc._needs_reply_gap)

        # Speech continues right across the boundary into VAD onset
        for idx in range(4):
            await proc.process_frame(
                InputAudioRawFrame(_speech_like_frame(3500, phase=(6 + idx) * 320), INPUT_RATE, 1),
                FrameDirection.DOWNSTREAM,
            )
        emitted.clear()
        await proc.process_frame(VADUserStartedSpeakingFrame(start_secs=0.096), FrameDirection.DOWNSTREAM)
        for idx in range(10):
            await proc.process_frame(
                InputAudioRawFrame(_speech_like_frame(3500, phase=(10 + idx) * 320), INPUT_RATE, 1),
                FrameDirection.DOWNSTREAM,
            )
        await proc.process_frame(VADUserStoppedSpeakingFrame(stop_secs=VAD_STOP), FrameDirection.DOWNSTREAM)
        await proc.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)

        # Overlapping pre-readback speech must stay completely unbound (None).
        self.assertTrue(emitted)
        self.assertEqual(set(emitted), {None})

    async def test_confirmation_vad_arms_quiet_at_readback_with_55dbfs_mic_noise(self):
        reply_open = False
        vad = ConfirmationVAD(
            sample_rate=INPUT_RATE,
            params=VADParams(start_secs=VAD_START, stop_secs=VAD_STOP),
            awaiting_confirmation=lambda: False,
            listening_for_reply=lambda: reply_open,
        )
        vad.set_sample_rate(INPUT_RATE)
        try:
            for idx in range(6):  # 120 ms of -55 dBFS room floor before read-back ACK
                await vad.analyze_audio(_noise_frame(-55.0, seed=500 + idx))
            reply_open = True
            await vad.analyze_audio(_noise_frame(-55.0, seed=599))
            self.assertIsNotNone(vad._reply_speech)
            self.assertTrue(vad._reply_speech.ready)
        finally:
            await vad.cleanup()

        # _ReplySpeech treats -55 dBFS room floor as quiet while waiting for first voice.
        rs = _ReplySpeech(INPUT_RATE, 0, quiet_at_readback=True)
        rs.supports(_noise_frame(-55.0, seed=601), 0.05)
        self.assertTrue(rs.first_voice_pending)
        self.assertGreater(rs.quiet_frames, 0)


if __name__ == "__main__":
    unittest.main()
