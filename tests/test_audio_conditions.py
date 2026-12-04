import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from battery.audio.conditions import Condition, NoiseSource, apply_condition
from battery.audio.pcm import PCM, decode_mulaw, encode_mulaw, resample, telephone_codec
from battery.audio.verify import verification_input, verify


def tone(frequency, rate):
    return PCM.from_samples(10000 * np.sin(2 * np.pi * frequency * np.arange(rate) / rate), rate)


class AudioConditionTests(unittest.TestCase):
    def test_pcm_wav_and_duration(self):
        original = tone(1000, 48000)
        self.assertEqual(PCM.from_wav(original.wav()), original)
        for target_rate in (8000, 16000, 24000):
            with self.subTest(target_rate=target_rate):
                down = resample(original, target_rate)
                self.assertEqual(down.samples, target_rate)
                up = resample(down, 48000)
                self.assertEqual(up.samples, original.samples)
                difference = up.array()[480:-480].astype(float) - original.array()[480:-480]
                self.assertLess(np.sqrt(np.mean(difference**2)), 12)
        with self.assertRaisesRegex(ValueError, "16-bit samples"):
            PCM(b"\x01", 16000)

    def test_g711_examples_and_bandwidth(self):
        samples = PCM.from_samples([0, -1, 1000, -1000, 32767, -32768], 8000)
        self.assertEqual(encode_mulaw(samples), bytes.fromhex("ff 7e ce 4e 80 00"))
        self.assertEqual(
            decode_mulaw(bytes.fromhex("ff 7e ce 4e 80 00")).array().tolist(),
            [0, -8, 988, -988, 32124, -32124],
        )
        central_rms = {}
        for frequency in (100, 1000, 5600):
            original = tone(frequency, 48000)
            restored = telephone_codec(original)
            self.assertEqual(original.samples, restored.samples)
            central_rms[frequency] = np.sqrt(np.mean(restored.array()[4800:-4800].astype(float)**2))
        self.assertGreater(central_rms[1000], 6500)
        self.assertLess(central_rms[100], 10)
        self.assertLess(central_rms[5600], 10)
        unaligned = PCM(bytes(4002), 16000)
        self.assertEqual(telephone_codec(unaligned).samples, unaligned.samples)

    def test_fixed_seed_and_noise_applied_before_codec(self):
        source = NoiseSource.fixture()
        clean = verification_input()
        mixture = apply_condition(clean, Condition.NOISE, noise_source=source, seed=319)
        repeated = apply_condition(clean, Condition.NOISE, noise_source=source, seed=319)
        changed_seed = apply_condition(clean, Condition.NOISE, noise_source=source, seed=320)
        combined = apply_condition(clean, Condition.NOISE_CODEC, noise_source=source, seed=319)
        self.assertEqual(mixture, repeated)
        self.assertNotEqual(mixture.pcm.digest, changed_seed.pcm.digest)
        self.assertEqual(combined.pcm, telephone_codec(mixture.pcm))
        self.assertEqual(combined.evidence["noise"]["origin"], "synthetic_fixture")
        direct = apply_condition(resample(clean, 16000), Condition.NOISE, noise_source=source, seed=319)
        self.assertEqual(direct.evidence["noise"]["segment_start"], mixture.evidence["noise"]["segment_start"])
        dry_samples = clean.array().astype(float)
        residual = mixture.pcm.array().astype(float) - dry_samples
        snr = 10 * np.log10(np.mean(dry_samples**2) / np.mean(residual**2))
        self.assertAlmostEqual(snr, 10, places=3)
        self.assertAlmostEqual(snr, mixture.evidence["noise"]["measured_input_snr_db"], places=8)

    def test_conditions_fail_for_missing_or_unverified_noise(self):
        with self.assertRaisesRegex(ValueError, "require a supplied"):
            apply_condition(verification_input(), Condition.NOISE)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mislabeled.wav"
            path.write_bytes(NoiseSource.fixture().pcm.wav())
            with self.assertRaisesRegex(ValueError, "pinned SHA-256"):
                NoiseSource.musan(path)

    def test_golden_waveform_hashes_and_snr(self):
        golden = Path(__file__).with_name("fixtures") / "audio_conditions.json"
        expected = json.loads(golden.read_text(encoding="utf-8"))
        actual = verify(NoiseSource.fixture())
        for condition, values in expected["conditions"].items():
            with self.subTest(condition=condition):
                got = actual["conditions"][condition]
                self.assertEqual(got["wav_sha256"], values["wav_sha256"])
                self.assertEqual(got["output_pcm_sha256"], values["output_pcm_sha256"])
                if "noise" in values:
                    self.assertEqual(got["noise"]["segment_start"], values["noise"]["segment_start"])
                    self.assertAlmostEqual(got["noise"]["measured_input_snr_db"],
                                           values["noise"]["measured_input_snr_db"], places=8)
