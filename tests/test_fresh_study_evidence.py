"""The committed fresh-caller evidence must reproduce from its own anonymous slot files."""

from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import json
import unittest

from tools import fresh_cap_headroom, fresh_rerun_prereg, fresh_study_posthoc


class FreshStudyEvidenceTests(unittest.TestCase):
    def test_committed_evidence_reproduces(self):
        self.assertEqual(fresh_study_posthoc.check(), [])

    def test_cap_headroom_reproduces_from_public_evidence(self):
        self.assertEqual(fresh_cap_headroom.check(), [])
        report = fresh_cap_headroom.build()
        self.assertEqual(report["per_type"]["policy"]["v2.2"]["cap_over_largest_preflight"], 1.0)
        self.assertEqual(report["per_type"]["refusal"]["binding_rule"], "largest preflight")
        self.assertEqual(report["public_input_cap_stops"]["count"], 14)

    def test_rerun_preregistration_is_locked(self):
        before = fresh_rerun_prereg.OUT.stat().st_mtime_ns
        self.assertEqual(fresh_rerun_prereg.main(["--check"]), 0)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            fresh_rerun_prereg.main(["check"])  # A mistyped check must not rewrite the file.
        self.assertEqual(fresh_rerun_prereg.OUT.stat().st_mtime_ns, before)
        plan = fresh_rerun_prereg.document
        withheld = {name for name in fresh_rerun_prereg.BILLING if type(plan[name]) is str}
        self.assertIn(withheld, (set(), set(fresh_rerun_prereg.BILLING)))
        if not withheld:  # The private archive holds the file as it was locked.
            self.assertEqual(sha256(fresh_rerun_prereg.BODY).hexdigest(), fresh_rerun_prereg.LOCKED)
        self.assertNotIn("PENDING", fresh_rerun_prereg.BODY.decode())
        self.assertEqual(plan["caps"]["first_run_cap_table_sha256"],
                         "d86cd59ecf5be8249eb36afb2e23f74074777ec4ca09e11832b7848f1cfc399f")
        self.assertEqual(plan["caps"]["rerun"]["policy"]["input_tokens"], 93500)
        self.assertEqual(plan["caps"]["rerun"]["barge"]["input_tokens"], 212412)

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
