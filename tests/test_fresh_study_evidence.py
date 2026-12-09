"""The committed fresh-caller evidence must reproduce from its own anonymous slot files."""

import json
import unittest

from tools import fresh_study_posthoc


class FreshStudyEvidenceTests(unittest.TestCase):
    def test_committed_evidence_reproduces(self):
        self.assertEqual(fresh_study_posthoc.check(), [])

    def test_public_slots_carry_no_per_call_billing(self):
        for _, slots_name, _ in fresh_study_posthoc.SCORERS:
            body = (fresh_study_posthoc.EVIDENCE / slots_name).read_bytes()
            self.assertNotIn(b"\r", body)
            self.assertNotIn(b"billing_nusd", body)
            self.assertEqual(len(json.loads(body)["slots"]), 1920)

    def test_strip_billing_leaves_the_source_untouched(self):
        source = {"slots": [{"slot": 1, "billing_nusd": {"openai_settled": 1}}]}
        public = fresh_study_posthoc.strip_billing(source)
        self.assertEqual(public, {"slots": [{"slot": 1}]})
        self.assertIn("billing_nusd", source["slots"][0])

    def test_slot_export_round_trips(self):
        document = {"schema": 1, "packs": [{"pack": 1}], "slots": [{"slot": 1, "passed": None}, {"slot": 2}]}
        self.assertEqual(json.loads(fresh_study_posthoc._dump_slots(document)), document)


if __name__ == "__main__":
    unittest.main()
