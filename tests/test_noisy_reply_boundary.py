"""An acknowledgement separates already captured microphone samples from a new answer."""

from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, skipUnless


@skipUnless(find_spec("pipecat"), "requires the native voice dependencies")
class ReplyBoundaryTests(IsolatedAsyncioTestCase):
    async def test_buffered_speech_before_ack_cannot_ground_the_first_word(self):
        from pipecat.frames.frames import InputAudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
        from pipecat.processors.frame_processor import FrameDirection

        from agent.voice.browser_source import BROWSER_PCM, BrowserSpeechSources
        from agent.voice.core import SOURCE_OCCURRENCE
        from agent.voice.providers import _SourceIntervals
        from tools.replay_nova_source import nova_result

        sources = BrowserSpeechSources(lambda _: None)
        clock = _SourceIntervals()
        forwarded = []

        async def capture(frame, _direction):
            if isinstance(frame, InputAudioRawFrame):
                sample = sum(len(audio) // 2 for audio in forwarded)
                occurrence = frame.metadata.get(SOURCE_OCCURRENCE)
                if frame.metadata.get(BROWSER_PCM):
                    clock.add_browser(sample, frame.audio, occurrence)
                else:
                    clock.add(sample, len(frame.audio) // 2, occurrence)
                forwarded.append(frame.audio)

        sources.push_frame = capture
        down = FrameDirection.DOWNSTREAM
        voiced = b"\x00\x20" * 320
        for _ in range(5):
            await sources.process_frame(InputAudioRawFrame(voiced, 16000, 1), down)
        sources.mark_reply_boundary()
        for _ in range(5):
            await sources.process_frame(InputAudioRawFrame(voiced, 16000, 1), down)
        await sources.process_frame(VADUserStartedSpeakingFrame(start_secs=.30), down)
        self.assertEqual(b"".join(forwarded), voiced * 10)

        def resolve(start, end):
            return clock.resolve(nova_result({"words": [[start, end]], "start": start, "duration": end - start}))

        self.assertIsNone(resolve(.02, .07))
        self.assertIsNone(resolve(.08, .12))
        self.assertIsNone(resolve(.11, .17))
        await sources.process_frame(VADUserStoppedSpeakingFrame(stop_secs=.7), down)
        for _ in range(5):
            await sources.process_frame(InputAudioRawFrame(bytes(640), 16000, 1), down)
        for _ in range(5):
            await sources.process_frame(InputAudioRawFrame(voiced, 16000, 1), down)
        await sources.process_frame(VADUserStartedSpeakingFrame(start_secs=.096), down)
        self.assertEqual(resolve(.32, .38), 2)
