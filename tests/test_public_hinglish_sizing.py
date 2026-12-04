from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from itertools import product
import json
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from tests.test_public_release_direct import fixture_speech
from tools import public_release_direct as direct


CASES = ("dev-hinglish-clear-the-existing-emi", "dev-hinglish-installment-payoff-today")
CONDITIONS = ("clean", "noise_codec")
BATCH = "release-qualification-direct-hinglish-fixture"
CAPS = {"input_tokens": 93946, "output_tokens": 1134, "audio_seconds": 80,
        "agent_chars": 1934, "wall_seconds": 266, "request_output": 156}


class PublicHinglishSizingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        original = Path(tmp.name) / "original"
        cls.r1 = Path(tmp.name) / "r1"
        scripts = direct.cases()
        cls.scripts = direct.cases(hinglish_sizing=True)
        with patch.object(direct, "synthesize", fixture_speech):
            direct.prepare(original, scripts)
            digest = direct.plan_sha256(direct.read(original / "manifest.json"))
            with patch.object(direct.recovery, "ORIGINAL_AUDIO_MANIFEST", digest):
                direct.prepare(cls.r1, scripts, reuse=original)
        cls.r1_manifest = direct.read(cls.r1 / "manifest.json")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.inputs = Path(tmp.name) / "prepared"
        self.enterContext(patch.object(direct, "HINGLISH_R1_AUDIO_MANIFEST", direct.plan_sha256(self.r1_manifest)))
        self.enterContext(patch.object(direct, "HINGLISH_R1_PAYOFF_AUDIO", direct.plan_sha256(self.r1_manifest["cases"][CASES[0]])))

    def prepare(self, *, reuse=None):
        with patch.object(direct, "synthesize", wraps=fixture_speech) as tts:
            direct.prepare(self.inputs, self.scripts, reuse=reuse or self.r1, hinglish_sizing=True)
        return tts.call_args_list

    def test_fixed_repeats_use_approved_caps_and_alternate_axes(self):
        self.prepare()
        spec = direct.plan(BATCH, self.inputs, self.scripts, hinglish_sizing=True)
        self.assertEqual(spec["caller_profile"], "public-hinglish-sizing-v1")
        self.assertEqual(spec["original_audio_manifest_sha256"], direct.HINGLISH_R1_AUDIO_MANIFEST)
        self.assertEqual(spec["retries"], 0)
        self.assertEqual(spec["bounds"], {"llm": 16 * 9961600, "deepgram": 16 * 87858334})
        slots = spec["slots"]
        counts = Counter((s["repeat"], s["scenario_id"], s["condition"], s["agent_version"]) for s in slots)
        self.assertEqual(counts, Counter(product((1, 2), CASES, CONDITIONS, ("v0", "v2"))))
        self.assertEqual([s["call_id"] for s in slots], [f"{BATCH}-{n}" for n in range(1, 17)])
        for slot in slots:
            self.assertEqual((slot["attempt"], slot["type"], slot["caps"]), (1, "hinglish", CAPS))
            self.assertEqual((slot["max_openai_nusd"], slot["max_deepgram_nusd"]), (9961600, 87858334))
        first_arms = ("v0", "v2", "v2", "v0", "v2", "v0", "v0", "v2")
        for i, ((repeat, case, condition), first) in enumerate(zip(product((1, 2), CASES, CONDITIONS), first_arms, strict=True)):
            a, b = slots[2 * i:2 * i + 2]
            for slot in (a, b):
                self.assertEqual((slot["repeat"], slot["scenario_id"], slot["condition"]), (repeat, case, condition))
            self.assertEqual(a["agent_version"], first)
            self.assertNotEqual(a["agent_version"], b["agent_version"])

    def test_preparation_reuses_eight_r1_wavs_and_synthesizes_only_second_case(self):
        synthesized = self.prepare()
        first, second = CASES
        self.assertEqual(self.scripts[first]["nodes"]["t3"]["say"], "Haan ji.")
        self.assertEqual(self.scripts[second]["nodes"]["t3"]["say"], "Yes, go ahead.")
        nodes = direct.recovery.source_nodes(self.scripts[second], direct.recovery.SIZING_PROFILE)
        self.assertEqual(synthesized, [call(direct.normalize_caller_text(node["say"]), 0) for node in nodes.values()])
        source = direct.read(self.inputs / "manifest.json")
        self.assertEqual(source["voice"], direct.VOICE)
        original = source["cases"][first]
        self.assertEqual(original, self.r1_manifest["cases"][first])
        self.assertEqual(len(original), 8)
        self.assertTrue({"birth_month", "birth_date_again"} <= original.keys())
        for key in original:
            relative = Path(first) / (key + ".wav")
            self.assertEqual((self.inputs / relative).read_bytes(), (self.r1 / relative).read_bytes())
        self.assertEqual(source["cases"][second].keys(), nodes.keys())

    def test_preparation_rejects_wrong_r1_manifest_even_if_payoff_entry_matches(self):
        prior = self.inputs.parent / "altered-r1"
        copytree(self.r1, prior)
        manifest = direct.read(prior / "manifest.json")
        manifest["cases"].pop("smoke-policy-retrieve-emi-fee-policy")
        direct.atomic_lines(prior / "manifest.json", [manifest])
        with patch.object(direct, "synthesize") as tts, self.assertRaisesRegex(ValueError, "measured R1 direct-PCM input manifest"):
            direct.prepare(self.inputs, self.scripts, reuse=prior, hinglish_sizing=True)
        tts.assert_not_called()
        self.assertFalse(self.inputs.exists())

    def test_preparation_rejects_missing_and_changed_r1_wavs(self):
        prior = self.inputs.parent / "altered-r1"
        copytree(self.r1, prior)
        wave = prior / CASES[0] / "birth_month.wav"
        original = wave.read_bytes()
        wave.unlink()
        with self.assertRaisesRegex(ValueError, "WAV is missing"):
            self.prepare(reuse=prior)
        self.assertFalse(self.inputs.exists())
        wave.write_bytes(original[:-4])
        with self.assertRaisesRegex(ValueError, "input bytes differ"):
            self.prepare(reuse=prior)
        self.assertFalse(self.inputs.exists())

    def test_bad_destination_bytes_and_rewritten_hash_fail_before_admission(self):
        self.prepare()
        wave = self.inputs / CASES[0] / "birth_date_again.wav"
        wave.write_bytes(wave.read_bytes()[:-4])
        with self.assertRaisesRegex(ValueError, "input bytes differ"):
            direct.plan(BATCH, self.inputs, self.scripts, hinglish_sizing=True)
        manifest = direct.read(self.inputs / "manifest.json")
        manifest["cases"][CASES[0]]["birth_date_again"]["source_wav_sha256"] = sha256(wave.read_bytes()).hexdigest()
        direct.atomic_lines(self.inputs / "manifest.json", [manifest])
        with patch.object(direct, "existing_ledger") as ledger, self.assertRaisesRegex(ValueError, "preserve its measured R1 recordings"):
            direct.main(["--name", "direct-hinglish-fixture", "--inputs", str(self.inputs), "--hinglish-sizing", "--live", "0" * 64])
        ledger.assert_not_called()

    def test_cli_plan_selects_sizing_profile_and_prints_admission_fields(self):
        self.prepare()
        output = StringIO()
        with redirect_stdout(output):
            exit_code = direct.main(["--name", "direct-hinglish-fixture", "--inputs", str(self.inputs), "--hinglish-sizing", "--plan"])
        self.assertEqual(exit_code, 0)
        summary = json.loads(output.getvalue())
        self.assertEqual(set(summary), {"plan_sha256", "source_commit", "arm_identities", "bounds", "assigned", "caller_profile"})
        self.assertEqual((summary["assigned"], summary["caller_profile"]), (16, direct.recovery.SIZING_PROFILE))

    def test_intent_repair_keeps_the_sizing_order_caps_model_and_wavs(self):
        self.prepare()
        prior = direct.plan(BATCH, self.inputs, self.scripts, hinglish_sizing=True)
        self.enterContext(patch.object(direct, "HINGLISH_SIZING_AUDIO_MANIFEST", prior["source_manifest_sha256"]))
        self.enterContext(patch.object(direct, "HINGLISH_SIZING_PLAN_SHA256", prior["plan_sha256"]))
        self.enterContext(patch.object(direct, "HINGLISH_SIZING_DESIGN_SHA256", direct.hinglish_design_sha256(prior)))
        batch = "release-qualification-hinglish-intent-fixture"
        with patch.object(direct, "synthesize") as tts:
            repaired = direct.plan(batch, self.inputs, self.scripts, hinglish_intent_repair=True)
        tts.assert_not_called()
        self.assertEqual(repaired["caller_profile"], direct.recovery.INTENT_PROFILE)
        self.assertEqual(repaired["prior_plan_sha256"], prior["plan_sha256"])
        self.assertEqual(repaired["original_audio_manifest_sha256"], prior["source_manifest_sha256"])
        self.assertNotEqual(repaired["plan_sha256"], prior["plan_sha256"])
        for key in ("model_fields", "arm_identities", "script_sha256", "cap_table_sha256", "bounds", "source_manifest_sha256", "retries"):
            self.assertEqual(repaired[key], prior[key])
        for number, (before, after) in enumerate(zip(prior["slots"], repaired["slots"], strict=True), 1):
            self.assertEqual(after, {**before, "call_id": f"{batch}-{number}"})
        with patch.object(direct, "WORKERS", 1), self.assertRaisesRegex(ValueError, "must keep the settled Hinglish sizing"):
            direct.plan(batch, self.inputs, self.scripts, hinglish_intent_repair=True)

    def test_intent_repair_rejects_changed_audio_even_with_rewritten_second_case_hash(self):
        self.prepare()
        manifest = direct.read(self.inputs / "manifest.json")
        self.enterContext(patch.object(direct, "HINGLISH_SIZING_AUDIO_MANIFEST", direct.plan_sha256(manifest)))
        wave = self.inputs / CASES[1] / "birth_month.wav"
        wave.write_bytes(wave.read_bytes()[:-4])
        with self.assertRaisesRegex(ValueError, "input bytes differ"):
            direct.plan(BATCH, self.inputs, self.scripts, hinglish_intent_repair=True)
        manifest["cases"][CASES[1]]["birth_month"]["source_wav_sha256"] = sha256(wave.read_bytes()).hexdigest()
        direct.atomic_lines(self.inputs / "manifest.json", [manifest])
        with patch.object(direct, "existing_ledger") as ledger, self.assertRaisesRegex(ValueError, "exact settled Hinglish sizing input manifest"):
            direct.main(["--name", "hinglish-intent-fixture", "--inputs", str(self.inputs), "--hinglish-intent-repair", "--live", "0" * 64])
        ledger.assert_not_called()

    def test_intent_repair_cli_rejects_preparation(self):
        output = StringIO()
        with redirect_stderr(output), self.assertRaises(SystemExit) as error:
            direct.main(["--name", "hinglish-intent-fixture", "--inputs", str(self.inputs), "--hinglish-intent-repair", "--prepare"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("the existing --inputs folder", output.getvalue())
        self.assertFalse(self.inputs.exists())
