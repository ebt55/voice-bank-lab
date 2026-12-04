from collections import Counter
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Direct PCM qualification requires the installed voice pipeline")

from battery.audio.cache import FakeCallerSpeech, SpeechRequest
from battery.audio.pcm import PCM
from runner.v2_eval import v2_audio_call
from tools import public_release_direct as direct


def fixture_speech(text, _rate):
    provider = FakeCallerSpeech()
    wav, _ = provider.synthesize(SpeechRequest(text).identity(provider))
    return PCM.from_wav(wav), []


class PublicDirectSizingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.inputs = Path(tmp.name)
        cls.scripts = direct.cases()
        with patch.object(direct, "synthesize", fixture_speech):
            direct.prepare(cls.inputs, cls.scripts)
        cls.plan = direct.plan("release-qualification-direct-fixture", cls.inputs, cls.scripts)

    def test_fixed_matrix_uses_each_type_once_per_arm_and_condition(self):
        counts = Counter((s["type"], s["agent_version"], s["condition"]) for s in self.plan["slots"])
        self.assertEqual(len(counts), 28)
        self.assertEqual(set(counts.values()), {1})
        self.assertEqual(self.plan["bounds"]["llm"], sum(s["max_openai_nusd"] for s in self.plan["slots"]))
        self.assertEqual(self.plan["bounds"]["deepgram"], sum(s["max_deepgram_nusd"] for s in self.plan["slots"]))

    def test_tampered_input_does_not_get_a_live_plan(self):
        script = next(iter(self.scripts.values()))
        candidate = self.inputs / script["id"] / (script["start"] + ".wav")
        original = candidate.read_bytes()
        try:
            candidate.write_bytes(original[:-2])
            with self.assertRaisesRegex(ValueError, "input bytes differ"):
                direct.plan(self.plan["batch"], self.inputs, self.scripts)
        finally:
            candidate.write_bytes(original)

    def test_rehearsal_reuses_the_exact_original_wavs_and_seals_four_new_lines(self):
        with TemporaryDirectory() as tmp, patch.object(direct, "synthesize", wraps=fixture_speech) as tts:
            destination = Path(tmp)
            with patch.object(direct.recovery, "ORIGINAL_AUDIO_MANIFEST", self.plan["source_manifest_sha256"]):
                direct.prepare(destination, self.scripts, reuse=self.inputs)
                self.assertEqual(tts.call_count, 4)
                revised = direct.plan("release-qualification-birthday-fixture", destination, self.scripts, clarifications=True)
                self.assertEqual(revised["caller_profile"], direct.recovery.PROFILE)
                for before, after in zip(self.plan["slots"], revised["slots"], strict=True):
                    old = before["case_wavs_sha256"]
                    self.assertEqual(old, {k: after["case_wavs_sha256"][k] for k in old})
                    self.assertEqual(before["caps"], after["caps"])
                with self.assertRaisesRegex(ValueError, "roster differs"):
                    direct.plan(revised["batch"], destination, self.scripts)
                new = destination / "dev-hinglish-clear-the-existing-emi" / "birth_month.wav"
                new.write_bytes(new.read_bytes()[:-4])
                with self.assertRaisesRegex(ValueError, "input bytes differ"):
                    direct.plan(revised["batch"], destination, self.scripts, clarifications=True)

    def test_public_policy_executes_both_real_arms_with_fake_providers(self):
        slots = [s for s in self.plan["slots"] if s["type"] == "policy"]
        outcomes = []
        with patch.object(direct.voice, "_sources", direct.direct_sources):
            for slot in slots:
                record, cost = v2_audio_call(self.scripts[slot["scenario_id"]], slot, live=False, pace=False, cache_dir=self.inputs)
                outcomes.append((slot, record))
                self.assertTrue(record["grade"]["passed"])
                self.assertEqual(record["termination"], "completed")
                self.assertEqual(record["transport"], "direct_pcm")
                self.assertEqual((cost.llm, cost.deepgram), (0, 0))
        hashes = {}
        for slot, result in outcomes:
            pcm, = result["audio_sources"]
            hashes.setdefault(slot["condition"], set()).add(pcm["transport_pcm_sha256"])
        self.assertTrue(all(len(h) == 1 for h in hashes.values()))
        self.assertNotEqual(hashes["clean"], hashes["noise_codec"])
