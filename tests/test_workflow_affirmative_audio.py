from importlib.util import find_spec
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from tools.workflow_affirmative_audio import audit_affirmative, peak, read, references, speech_components


AREA = Path(__file__).resolve().parents[1] / "docs/evidence"
PRIMARY = AREA / "workflow-fix-voice-panel/public-voice-workflow-fix-v1-r3-hinglish-line"
FOLLOWUP = AREA / "workflow-followup-voice-panel"
NOISY = FOLLOWUP / "public-voice-workflow-followup-v1-r1-hinglish-line"
CLEAN = FOLLOWUP / "public-voice-workflow-followup-v1-r1-hinglish"


class AffirmativeAudioAuditTests(unittest.TestCase):
    def test_both_noisy_recordings_preserve_speech_but_only_the_clean_control_has_a_vad_onset(self):
        for folder, stops, onsets in ((PRIMARY, 9, []), (NOISY, 7, []), (CLEAN, 6, [794864])):
            with self.subTest(folder=folder.name):
                report = audit_affirmative(folder)
                self.assertEqual(report["status"], "speech_observed_in_decoded_uplink")
                self.assertEqual(report["decoded_start_sample"], report["predicted_start_sample"])
                self.assertTrue(report["browser_speech"]["speech_component_observed"])
                self.assertTrue(report["decoded_speech"]["speech_component_observed"])
                if not onsets:
                    self.assertGreater(report["decoded_speech"]["speech_correlation_after_removing_noise"], .95)
                    self.assertLess(report["decoded_speech"]["noise_correlation"], .25)
                    self.assertFalse(report["noise_only_control"]["speech_component_observed"])
                if find_spec("pipecat"):
                    vad = report["vad_replay"]
                    self.assertEqual(len(vad["all_preceding_stop_samples"]), stops)
                    self.assertEqual(vad["starts_during_or_just_after_clip"], onsets)
                    self.assertEqual(vad["subsequent_stops"], [812144] if onsets else [])
                    self.assertEqual((vad["parameters"]["start_secs"], vad["parameters"]["stop_secs"]), (.3, .7))

    def test_same_noise_and_a_loud_first_syllable_cannot_supply_missing_speech(self):
        item = read(PRIMARY, "browser.json")["inputs"][-1]
        admitted = (PRIMARY / "caller/confirm.wav").read_bytes()
        voice, noise = references(item, admitted)
        measured = noise.copy()
        self.assertFalse(speech_components(measured, voice, noise)["speech_component_observed"])
        middle = len(voice) // 2
        measured[:middle] += voice[:middle]
        evidence = speech_components(measured, voice, noise)
        self.assertGreater(evidence["speech_correlation_after_removing_noise"], .9)
        self.assertFalse(evidence["speech_component_observed"])
        self.assertEqual(evidence["half_correlations_after_removing_noise"][1], 0.)

    def test_missing_capture_and_duplicate_candidate_offsets_are_unproven(self):
        with TemporaryDirectory() as directory:
            copyfile(PRIMARY / "admission.json", Path(directory) / "admission.json")
            self.assertEqual(audit_affirmative(directory)["status"], "unproven")
        source = np.random.default_rng(11).normal(size=2000)
        _, score = peak(np.tile(source, 2), source)
        self.assertFalse(score["unique_match"])
