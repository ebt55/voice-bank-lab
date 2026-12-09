"""The committed wording sensitivity must follow from the public dev records."""

import unittest

from tools.clarification_wording_sensitivity import REPORT, check


class ClarificationWordingSensitivityTest(unittest.TestCase):
    def test_committed_report_matches_public_records(self):
        report = check()
        self.assertEqual(report["published"]["complete_scenarios"]["scenarios"], 136)
        self.assertEqual(report["published"]["complete_call_pairs"]["pairs"], 412)
        raw = REPORT.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.endswith(b"}\n"))


if __name__ == "__main__":
    unittest.main()
