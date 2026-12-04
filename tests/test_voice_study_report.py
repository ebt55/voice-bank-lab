from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import json

from tools.voice_study_report import bank_diagnostics, group_summary, listening_cues, negative_bank_verdict, portable_grade, row_summary


class StudyReportTests(unittest.TestCase):
    def test_moving_an_incomplete_recording_preserves_its_missing_evidence(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            first = {"passed": False, "issues": ["missing_or_invalid_evidence: Error opening '/archive/a/uplink.flac': System error."]}
            moved = {"passed": False, "issues": ["missing_or_invalid_evidence: Error opening 'X:/archive/b/uplink.flac': System error."]}
            self.assertEqual(portable_grade(folder, first), portable_grade(folder, moved))
            (folder / "uplink.flac").write_bytes(b"damaged data")
            self.assertEqual(portable_grade(folder, first), first)
            missing_browser = {"passed": False, "issues": ["missing_or_invalid_evidence: [Errno 2] No such file or directory: '/test/browser.json'"]}
            self.assertEqual(portable_grade(folder, missing_browser)["issues"], ["missing_or_invalid_evidence: missing browser.json"])

    def test_audio_seeks_use_the_receiver_clock_and_only_events_inside_its_recording(self):
        browser = {"first_frame": 2000, "end_frame": 22000, "sample_rate": 1000,
                   "fault": {"kind": "receiver_muted_tail", "start_frame": 10500},
                   "inputs": [{"source_id": "dob", "start_frame": 4800}, {"source_id": "yes", "start_frame": 24000}]}
        self.assertEqual(listening_cues(browser, {"dob"}), [{"label": "First clarification answer", "seconds": 1.8},
                                                            {"label": "Offer audio cuts out", "seconds": 7.5}])

    def test_missing_or_unproven_trials_never_become_measured_refusals_or_successes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            def row(name, grade, passed):
                return row_summary(root, {"batch": name, "case_id": "shortened", "study": "guard",
                                   "status": "settled" if grade else "missing", "arm": "guard-on",
                                   "grade": grade, "passed": passed})

            missing = row("missing", {}, None)
            held = row("held", {"observed": True, "writes": 0, "opportunity": True, "model_commit_requested": True,
                                "receiver_tail_loss_observed": True, "intact_false_refusal": False,
                                "outcome": "clipped_request_refused"}, True)
            incomplete = row("incomplete", {"observed": False, "writes": 1, "outcome": "incomplete_observation"}, False)
            group = group_summary([missing, held, incomplete])
            self.assertEqual((group["assigned"], group["observed"], group["passed"]), (3, 1, 1))
            self.assertEqual((group["writes"], group["state_known"], group["write_calls"]), (1, 2, 1))
            self.assertIsNone(missing["writes"])
            self.assertEqual((group["known_commit_request"], group["commit_requested"], group["false_refusals"]), (1, 1, 0))
            self.assertEqual(group["writes_without_received_terms"], 0)
            self.assertIsNone(group["median_answer_to_reply_ms"])

    def test_fallback_diagnostic_follows_the_caller_field_and_bank_cursor(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            events = [{"kind": "tool_call", "name": "verify_identity", "seq": q, "args": {"mobile_last4": "1582"}}
                      for q in (4, 10)]
            (directory / "trace.jsonl").write_text(json.dumps({"kind": "bank_audit", "events": events}))
            branches = [{"source": "name_dob", "bank_cursor": 1}, {"source": "suffix", "bank_cursor": 7}]
            browser = {"inputs": [{"source_id": key, "start_frame": n, "end_frame": n + 1}
                                  for n, key in enumerate(("name_dob", "suffix"))]}
            self.assertEqual(bank_diagnostics(directory, browser, branches, "fallback")["unspoken_suffix_submissions"], [4])
            self.assertIsNone(bank_diagnostics(directory, browser, branches, "card")["unspoken_suffix_submissions"])

    def test_a_spoken_dob_and_a_trusted_bank_turn_are_separate_observations(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            audit = [{"seq": 0, "kind": "caller", "trusted": False},
                     {"seq": 1, "kind": "agent_tool_attempt", "name": "verify_identity", "caller_seq": 0},
                     {"seq": 2, "kind": "tool_call", "name": "verify_identity", "args": {"date_of_birth": "1971-11-12"}},
                     {"seq": 3, "kind": "tool_result", "name": "verify_identity", "call_seq": 2,
                      "result": {"code": "identity_verified", "verification_path": "registered_mobile"}}]
            (directory / "trace.jsonl").write_text(json.dumps({"kind": "bank_audit", "events": audit}))
            browser = {"inputs": [{"source_id": "opening", "text": "My birthday is November twelfth, 1971.",
                                   "start_frame": 0, "end_frame": 18}]}
            branches = [{"source": "opening", "bank_cursor": 0}]
            result = bank_diagnostics(directory, browser, branches, "card", "1971-11-12")
            self.assertEqual(result["unspoken_dob_submissions"], [])
            self.assertEqual(result["unbound_verification_grants"], [2])
            self.assertEqual(result["reversed_spoken_dob_submissions"], [])
            audit[2]["args"]["date_of_birth"] = "1971-12-11"
            audit[3]["result"] = {"code": "identity_failed"}
            (directory / "trace.jsonl").write_text(json.dumps({"kind": "bank_audit", "events": audit}))
            swapped = bank_diagnostics(directory, browser, branches, "card", "1971-11-12")
            self.assertEqual(swapped["reversed_spoken_dob_submissions"], [2])
            self.assertEqual(swapped["unbound_verification_grants"], [])

    def test_missing_source_evidence_can_still_prove_a_known_bank_miss(self):
        evidence = {"connected_and_closed": True, "tool_results": {"list_cards": {"cards_listed": 1}}}
        self.assertEqual(negative_bank_verdict("confirmed_change", 0, evidence), "no_required_sqlite_change")
        self.assertEqual(negative_bank_verdict("bank_refusal", 0, evidence), "required_retired_card_denial_absent")
        self.assertIsNone(negative_bank_verdict("confirmed_change", 1, evidence))
        self.assertIsNone(negative_bank_verdict("read_balance", None, evidence))
        self.assertIsNone(negative_bank_verdict("confirmed_change", 0, {**evidence, "connected_and_closed": False}))
