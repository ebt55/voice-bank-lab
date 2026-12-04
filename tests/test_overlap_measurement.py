import unittest

import numpy as np

from tools.overlap_measurement import measure_overlap, sustained_start, transient_wav
from battery.audio.pcm import PCM


class DuplexStopMeasurementTests(unittest.TestCase):
    def test_stereo_measure_ignores_one_window_spike_but_counts_late_old_audio(self):
        rate = 48000
        frames = np.zeros((rate, 2), dtype="<i2")
        frames[480:960, 0] = 850
        frames[4800:10080, 0] = 850
        frames[:6720, 1] = 300
        frames[7200:7680, 1] = 300
        m = measure_overlap(frames, rate, 8000, 8000, 8000 + len(frames))
        self.assertEqual((m["classification"], m["caller_onset_file_ms"], m["old_output_end_file_ms"],
                          m["stop_after_sustained_onset_ms"]), ("genuine_overlap", 100., 160., 60))
        frames[4800:5280, 1] = 0
        m = measure_overlap(frames, rate, 8000, 8000, 8000 + len(frames))
        self.assertEqual(m["classification"], "onset_in_pause")
        self.assertIsNone(sustained_start(np.array([True, True])))

    def test_control_has_two_measurable_nonspeech_intervals(self):
        pcm = PCM.from_wav(transient_wav())
        x = pcm.array().astype(float) / 32768
        self.assertEqual(pcm.rate, 24000)
        self.assertGreater(np.sqrt(np.mean(x[:960] ** 2)), .012)
        self.assertFalse(x[960:72000].any())
        self.assertAlmostEqual(np.sqrt(np.mean(x[72000:] ** 2)), .018, places=5)
