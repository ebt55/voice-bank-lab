from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(find_spec("pipecat"), "Needs the pinned voice environment")
class CardSuffixCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_reaches_provider_with_original_numerals(self):
        from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame, TTSStartedFrame, TTSStoppedFrame
        from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
        from agent.voice.core import TTSStreamClosedFrame
        from battery.audio.pcm import PCM
        from tools.card_suffix_audio import UTTERANCES, capture

        # Exercise provider input and PCM collection with an archived speech recording.
        # The reused speaker audio supplies no pronunciation evidence for this test.
        path = Path(__file__).resolve().parents[1]/"docs/evidence/sitting1/agent-card.wav"
        pcm = PCM.from_wav(path.read_bytes())
        submitted = []

        class Recorded(FrameProcessor):
            async def run_tts(self, text, context_id):
                submitted.append(text)
                yield TTSStartedFrame(context_id=context_id)
                yield TTSAudioRawFrame(pcm.data, pcm.rate, 1, context_id=context_id)
                yield TTSStoppedFrame(context_id=context_id)
                yield TTSStreamClosedFrame(context_id)

            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if direction == FrameDirection.DOWNSTREAM and isinstance(frame, TTSSpeakFrame):
                    async for outgoing in self.run_tts(frame.text+" ", frame.reply_context_id):
                        await self.push_frame(outgoing, direction)
                else:
                    await self.push_frame(frame, direction)

        with TemporaryDirectory() as temp:
            rows = await capture(Path(temp), Recorded)
            self.assertEqual(submitted, [text+" " for text in UTTERANCES.values()])
            self.assertEqual([r["provider_input_text"] for r in rows], submitted)
            self.assertIn("2001 has", submitted[1])
            self.assertIn("two zero zero one has", submitted[2])
