"""Recheck the original cancellation that arrived before the bank wrote."""
from importlib.util import find_spec
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
BEFORE = ROOT / "docs/evidence/withdrawal-repair/before"


@unittest.skipUnless(find_spec("pipecat") and find_spec("soundfile"), "needs voice dependencies")
class WithdrawalOnsetTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_onset_is_scoped_to_the_confirmation_wait(self):
        import soundfile as sf
        from pipecat.audio.vad.vad_analyzer import VADParams, VADState
        from agent.voice.confirmation_vad import ConfirmationVAD
        from agent.voice.core import VAD_START, VAD_STOP

        pcm, rate = sf.read(BEFORE / "uplink.flac", dtype="int16")
        matches = json.loads((BEFORE / "speech.json").read_bytes())["matches"]
        yes_endpoint = matches[1]["end_sample"]
        trace = [json.loads(line) for line in (BEFORE / "trace.jsonl").read_bytes().splitlines()]
        remaining = next(ev["wait_ms"] for ev in trace if ev["kind"] == "confirmation_wait")
        deadline = yes_endpoint + int(rate * remaining / 1000)
        for shorten in (False, True):
            with self.subTest(shorten=shorten):
                armed = False
                vad = ConfirmationVAD(sample_rate=rate, params=VADParams(start_secs=VAD_START, stop_secs=VAD_STOP),
                                      awaiting_confirmation=lambda: armed)
                vad.set_sample_rate(rate)
                onsets, previous = [], VADState.QUIET
                try:
                    for start in range(40 * rate, 50 * rate, 320):
                        armed = shorten and yes_endpoint <= start < deadline
                        current = await vad.analyze_audio(pcm[start:start + 320].astype("<i2").tobytes())
                        if previous == VADState.STARTING and current == VADState.SPEAKING and start >= yes_endpoint:
                            onsets.append(start)
                        previous = current
                finally:
                    await vad.cleanup()
                self.assertTrue(onsets)
                self.assertEqual(onsets[0] <= deadline, shorten)
                self.assertEqual(vad.params.start_secs, VAD_START)

    async def test_only_a_complete_acoustic_withdrawal_can_join_unresolved_endpoints(self):
        import soundfile as sf
        from tools.receipt_browser_speech import ClipTranscriber

        sources = {
            "withdraw": ((ROOT / "battery/audio/assets/withdraw-emi.wav").read_bytes(), {}),
            "yes": ((ROOT / "docs/evidence/sitting1/affirmative-14-clean.wav").read_bytes(), {}),
        }
        pcm, _ = sf.read(BEFORE / "uplink.flac", dtype="int16")
        original = json.loads((BEFORE / "speech.json").read_bytes())["matches"]
        matcher = ClipTranscriber(sources)
        matcher.pcm = pcm.astype("<i2").tobytes()
        matcher.start_sample = original[2]["start_sample"]
        self.assertIsNone(matcher.match_endpoint(original[2]["end_sample"], 3))
        self.assertEqual(matcher.match_endpoint(original[3]["end_sample"], 4), "withdraw")
        joined, = matcher.matches
        self.assertEqual([p["pcm_sha256"] for p in joined["segments"]], [p["pcm_sha256"] for p in original[2:]])
        self.assertGreater(joined["scores"]["withdraw"], .90)
        unmatched = ClipTranscriber(sources)
        unmatched.pcm = matcher.pcm
        unmatched.start_sample = original[2]["start_sample"]
        self.assertIsNone(unmatched.match_endpoint(original[2]["end_sample"], 3))
        self.assertIsNone(unmatched.match_endpoint(original[3]["end_sample"], 5))
