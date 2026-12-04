"""Evidence checks for the native, synthetic-caller microphone fixture."""
from importlib.util import find_spec
from pathlib import Path
import unittest

import numpy as np

from battery.audio.pcm import PCM, resample


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(find_spec("pipecat"), "needs the voice environment")
class ReceiptJourneyTests(unittest.TestCase):
    def test_scripted_native_model_uses_the_verified_catalog_on_its_first_request(self):
        from agent.model import MODEL_ID
        from agent.v1 import Agent
        from bank import Bank
        from bank.fixtures import fixture
        from runner.budget import MeteredModel
        from tools.receipt_browser_speech import JourneyModel, SOURCE_TEXT, SUBJECT

        bank = Bank(subject_id=SUBJECT, caller_number=fixture()["accounts"][SUBJECT]["mobile"])
        self.addCleanup(bank.close)
        agent = Agent(MeteredModel(JourneyModel(api_key=None, model_id=MODEL_ID)), bank)
        offer = agent.respond(SOURCE_TEXT["twelve"])
        self.assertEqual(offer, next(e["readback"] for e in bank.audit if e["kind"] == "proposal"))
        self.assertEqual(len(agent.model_events), 1)
        agent.mark_played(offer)
        self.assertIn("I've converted", agent.respond(SOURCE_TEXT["yes"]))
        self.assertEqual(sum(e["kind"] == "state_delta" for e in bank.audit), 1)

    def test_capture_counts_real_buffers_through_a_repeated_native_timestamp(self):
        from web.check_receipt_journey import align_capture

        samples = np.arange(1024, dtype="<i2").reshape(512, 2)
        timeline = {"first_frame": 1000, "end_frame": 1640, "capture_clock_steps": [
            {"observed_frame": 128, "expected_frame": 1128, "reported_frame": 1000},
            {"observed_frame": 256, "expected_frame": 1128, "reported_frame": 1256},
            {"observed_frame": 384, "expected_frame": 1384, "reported_frame": 1512}]}
        result = align_capture(samples, timeline)
        self.assertEqual(timeline["capture_gaps"], [{"start_frame": 1384, "end_frame": 1512}])
        self.assertEqual(timeline["repeated_quantum_observed_offsets"], [128])
        np.testing.assert_array_equal(result[:384], samples[:384])
        self.assertFalse(result[384:512].any())
        np.testing.assert_array_equal(result[512:], samples[384:])
        bad = {"first_frame": 0, "end_frame": 512, "capture_clock_steps": [
            {"observed_frame": 128, "expected_frame": 128, "reported_frame": 0}]}
        with self.assertRaisesRegex(AssertionError, "Unresolved backwards"):
            align_capture(samples, bad)

    def test_clip_recognition_depends_on_audio(self):
        from tools.receipt_browser_speech import ARCHIVE, INPUT_RATE, compare_clip, fingerprint

        long_yes = resample(PCM.from_wav((ROOT / ARCHIVE).read_bytes()), INPUT_RATE)
        short_yes = resample(PCM.from_wav((ROOT / "docs/evidence/sitting1/affirmative-11-clean.wav").read_bytes()), INPUT_RATE)
        templates = {"yes_i_confirm": fingerprint(long_yes), "yes": fingerprint(short_yes)}
        quiet = bytes(INPUT_RATE)
        attenuated = PCM.from_samples(long_yes.array() * .78, INPUT_RATE)
        decoded = PCM(quiet + attenuated.data + quiet, INPUT_RATE)
        self.assertEqual(compare_clip(decoded, templates)[0], "yes_i_confirm")
        self.assertEqual(compare_clip(short_yes, templates)[0], "yes")
        self.assertIsNone(compare_clip(PCM(quiet, INPUT_RATE), templates)[0])
        ambiguous = {"clip_a": templates["yes"], "clip_b": templates["yes"]}
        self.assertIsNone(compare_clip(short_yes, ambiguous)[0])
        unrelated = PCM.from_samples(np.random.default_rng(86).normal(0, 1500, INPUT_RATE), INPUT_RATE)
        self.assertIsNone(compare_clip(unrelated, templates)[0])
