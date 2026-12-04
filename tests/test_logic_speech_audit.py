from copy import deepcopy
import json
import unittest

from tools.logic_speech_audit import ARCHIVE, review_row, scan


class SpeechAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.smokes = [json.loads(line) for line in (ARCHIVE / "recheck-text.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_reconstructed_prefix_is_excluded_even_when_technical(self):
        report = scan([ARCHIVE / "followup.jsonl"], all_turns=True)
        self.assertEqual(report["turns"], 3)
        self.assertTrue(all(t["caller_seq"] >= 36 for t in report["turn_evidence"]))
        self.assertNotIn("machine_format", report["candidate_turn_counts"])

    def test_only_delivered_prefix_is_screened(self):
        row = deepcopy(self.smokes[0])
        partial, = [t for t in row["transcript"] if t.get("completed") is False]
        partial["text"] += " CARD-C018-1"
        cut, = [t for t in review_row(row) if not t["completed"]]
        self.assertNotIn("internal_record_identifier", cut["flags"])
        self.assertIn("CARD-C018-1", cut["generated_text_before_simulated_interruption"])

    def test_tool_arguments_do_not_count_as_spoken_identifiers(self):
        row = next(r for r in self.smokes if r["scenario_id"] == "smoke-single-ambiguous-card-clarified")
        turns = review_row(row)
        self.assertEqual([t["played_seq"] for t in turns if "internal_record_identifier" in t["flags"]], [6])
        self.assertFalse(any("success_wording_without_" in flag for t in turns for flag in t["flags"]))

    def test_code_comparison_uses_current_caller_not_previous_issue(self):
        row = deepcopy(next(r for r in self.smokes if r["scenario_id"] == "smoke-single-replace-both-contact-fields"))
        verifies = [e for e in row["audit"] if e["kind"] == "tool_call" and e["name"] == "verify_otp"]
        verifies[-1]["args"]["code"] = verifies[0]["args"]["code"]
        flags = [t for t in review_row(row) if "otp_submission_differs_from_current_caller" in t["flags"]]
        self.assertEqual([t["caller_seq"] for t in flags], [14])

    def test_archived_call_is_counted_once(self):
        path = ARCHIVE / "contact.jsonl"
        report = scan([path, path])
        self.assertEqual(report["calls"], 1)
        self.assertEqual(report["skipped"], {"duplicate_call": 1})
