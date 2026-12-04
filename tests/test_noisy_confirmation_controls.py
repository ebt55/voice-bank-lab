"""Check independent public speech/noise fixtures and the acoustic-only inference boundary."""

import asyncio
from collections import Counter
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import noisy_confirmation_controls as controls


class PublicAcousticControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = controls.trials()
        cls.report = json.loads(controls.OUT.read_bytes())
        cls.by_id = {(x.source, x.condition): x for x in cls.inputs}

    def test_all_archived_phrase_conditions_and_separate_study_recording_are_present(self):
        expected = {(f"affirmative-{i:02}", c.value) for i in range(1, 19) for c in controls.Condition}
        positive = [t for t in self.inputs if t.group in ("calibration_target_phrase", "other_affirmative")]
        self.assertEqual({(t.source, t.condition) for t in positive}, expected)
        self.assertEqual(len({t.text for t in positive}), 18)
        self.assertEqual(self.report["archive_sha256"], controls.ARCHIVE_HASH)
        self.assertEqual(set(self.report["by_group"]), set(controls.GROUPS))
        self.assertEqual(len(self.by_id), len(self.inputs))
        calib = self.by_id["affirmative-14", "clean"]
        study = self.by_id["study-confirm", "clean"]
        self.assertEqual(calib.text, study.text.rstrip(".").casefold().replace(",", ""))
        self.assertNotEqual(calib.pcm.digest, study.pcm.digest)
        self.assertEqual((calib.pcm.samples, study.pcm.samples), (12400, 12600))
        with TemporaryDirectory() as path:
            damaged = Path(path) / "calibration.zip"
            damaged.write_bytes(b"incomplete fixture archive")
            with patch.object(controls, "ARCHIVE", damaged), self.assertRaisesRegex(ValueError, "checksum"):
                list(controls.calibration_trials(None))

    def test_every_result_is_bound_to_its_source_and_each_summary_counts_the_recorded_decisions(self):
        rows = self.report["rows"]
        self.assertEqual(len(self.inputs), self.report["assigned"])
        self.assertEqual(len(rows), len(self.inputs))
        for trial, row in zip(self.inputs, rows, strict=True):
            self.assertEqual(trial.pcm.rate, controls.RATE)
            self.assertEqual(trial.manifest(), {k: v for k, v in row.items() if k not in controls.MODES})
            for mode in controls.MODES:
                for start, stop in zip(row[mode]["starts"], row[mode]["stops"], strict=True):
                    self.assertLess(start, stop)
        for group in controls.GROUPS:
            group_rows = [r for r in rows if r["group"] == group]
            self.assertEqual(self.report["by_group"][group]["assigned"], len(group_rows))
            for condition, summary in self.report["by_condition"][group].items():
                self.assertEqual(summary, controls.counts([r for r in group_rows if r["condition"] == condition]))
        for mode in controls.MODES:
            self.assertEqual(self.report["false_triggers"][mode], [[r["source"], r["condition"]] for r in rows
                             if r["group"] in ("noise_only", "non_speech") and r[mode]["starts"]])
            self.assertEqual(self.report["missed_affirmatives"][mode], [[r["source"], r["condition"]] for r in rows
                             if r["group"] in ("study_target", "calibration_target_phrase", "other_affirmative") and not r[mode]["onset_in_clip"]])
        self.assertEqual(self.report["ordinary_differs_from_baseline"], sum(r["ordinary"] != r["baseline"] for r in rows))

    def test_noise_only_is_the_measured_musan_component_and_has_no_caller_words(self):
        samples = [t for t in self.inputs if t.group == "noise_only"]
        self.assertEqual(len(samples), 38)
        self.assertEqual(set(Counter(t.source for t in samples).values()), {2})
        self.assertTrue(all(t.text is None and t.pcm.array().any() for t in samples))
        segments = set()
        for t in samples:
            p = t.provenance
            self.assertLessEqual(p["mixture_residual_max_lsb"], 1)
            self.assertAlmostEqual(p["measured_input_snr_db"], 10.0, places=2)
            segments.add((p["source_wav_sha256"], p["segment_start"], p["segment_samples"]))
        self.assertEqual(len(segments), self.report["by_group"]["noise_only"]["distinct_musan_segments"])
        self.assertEqual({t.source for t in self.inputs if t.group == "non_speech"}, {"silence", "impulse", "double-tap"})

    @unittest.skipUnless(find_spec("pipecat") and find_spec("webrtcvad"), "requires the native CPU speech dependencies")
    def test_pcm_onset_for_a_withdrawal_has_no_bank_model_or_speech_service(self):
        from agent.model import OpenAIChatModel, OpenAIResponsesModel
        from agent.voice import providers
        from bank import Bank

        async def replay():
            for key, mode in ((("withdrawal", "clean"), "reply_window"), (("study-confirm", "noise_codec"), "ordinary"),
                              (("silence", "clean"), "reply_window")):
                trial = self.by_id[key]
                observed = await controls.detect(trial.pcm, mode)
                row, = [r for r in self.report["rows"] if (r["source"], r["condition"]) == key]
                self.assertEqual(observed, row[mode])
                if key[0] == "withdrawal":
                    self.assertTrue(observed["onset_in_clip"])

        with (patch.object(Bank, "__init__", side_effect=AssertionError("Unexpected bank access")),
              patch.object(OpenAIChatModel, "complete", side_effect=AssertionError("Unexpected model decision")),
              patch.object(OpenAIResponsesModel, "complete", side_effect=AssertionError("Unexpected model decision")),
              patch.object(providers, "deepgram_services", side_effect=AssertionError("Unexpected speech service"))):
            asyncio.run(replay())
