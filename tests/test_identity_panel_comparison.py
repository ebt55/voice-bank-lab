from copy import deepcopy
import unittest

from tools.identity_panel_comparison import MATCHED_FIELDS, counts, factor_proofs, matched_admissions


class IdentityPanelComparisonTests(unittest.TestCase):
    def test_pairs_require_the_same_caller_bytes_bank_target_and_model(self):
        old = dict.fromkeys(MATCHED_FIELDS, "fixed")
        old.update(caller_inputs=[{"source_id": "dob", "source_sha256": "original"}],
                   batch="first", source_commit="old", source_checkout_clean=True)
        new = {**deepcopy(old), "batch": "second", "source_commit": "new"}
        matched_admissions(old, new)
        for field in ("caller_inputs", "expected_args", "model_id", "condition", "repeat", "max_openai_nusd"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                matched_admissions(old, {**new, field: "changed"})
        with self.assertRaises(ValueError):
            matched_admissions(old, {**new, "batch": old["batch"]})

    def test_unmeasured_factor_evidence_has_its_own_denominator(self):
        sample = dict(passed=True, task_pass=True, verified=True, verification_attempts=1, grants=1, exact_bank_dates=1,
                      reversed_bank_dates=0, unbound_attempts=0,
                      unbound_grants=0, unspoken_factor_attempts=0, reversed_spoken_dobs=0, writes=1, delivered_receipts=1,
                      otp_sent=0, otp_used=0, openai_nusd=20, deepgram_nusd=40, stage="full_pass",
                      factor_proofs=[], blocked_for_missing_evidence=0)
        summary = counts([sample, {**sample, "passed": False, "task_pass": None, "verified": False,
                                   "unspoken_factor_attempts": None, "reversed_spoken_dobs": None}])
        self.assertEqual((summary["assigned"], summary["bank_tasks_known"], summary["calls_verified"]), (2, 1, 1))
        self.assertEqual((summary["reversed_spoken_dobs"], summary["observed_calls"]["reversed_spoken_dobs"]), (0, 1))

    def test_an_audio_grant_requires_the_factor_in_its_physically_matched_stimulus(self):
        caller = {"seq": 1, "kind": "caller", "trusted": True, "spoken": True, "source_occurrence": 3,
                  "input_turn_id": 7, "text": "My birthday is March 5, 1971."}
        bank = [caller, {"seq": 2, "kind": "identity_factor_evidence", "factor_caller_seqs": {"date_of_birth": [1]}},
                {"seq": 3, "kind": "tool_call", "name": "verify_identity"},
                {"seq": 4, "kind": "identity_verification_basis", "call_seq": 3, "caller_seq": 1,
                 "factor_caller_seqs": {"date_of_birth": [1]}}]
        final = [{"kind": "caller_transcript", "final": True, "source_occurrence": 3, "input_turn_id": 7,
                  "source_segment_ids": [4], "text": caller["text"]}]
        grants = [{"seq": 5, "call_seq": 3, "result": {"verification_path": "registered_mobile"}}]
        grade = {"caller_sources": [{"matched_uplink_occurrence": 3, "stimulus": "opening",
                                     "bound_to_bank_caller": True, "live_stt_segment_ids": [4]}]}
        self.assertEqual(factor_proofs(final, bank, grants, grade, {"opening": caller["text"]})[0]["status"], "waveform_and_bank")
        self.assertEqual(factor_proofs(final, bank, grants, grade, {"opening": "Please block my card."})[0]["status"], "bank_only")
        caller["trusted"] = False
        self.assertEqual(factor_proofs(final, bank, grants, grade, {"opening": caller["text"]})[0]["status"], "invalid_bank_basis")
