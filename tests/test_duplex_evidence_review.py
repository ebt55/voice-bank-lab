"""Mutations of public archived evidence only. The original recordings remain byte-for-byte intact."""

from copy import deepcopy
from importlib.util import find_spec
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from bank.fixtures import fixture
from tools import duplex_evidence_review as review
from tools import duplex_pilot_report as pinned


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(find_spec("soundfile"), "needs the lossless audio reader")
class RawReceiptReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = ROOT / "docs/evidence/spoken-receipts/model-browser"
        cls.admission = {**pinned.read(cls.folder / "admission.json"), "slot": 1, "repeat": 1, "mode": "live", "condition": "ordinary"}
        cls.trace = pinned.lines(cls.folder / "trace.jsonl")
        cls.browser = pinned.read(cls.folder / "browser.json")
        cls.speech = pinned.read(cls.folder / "speech.json")
        cls.transport = pinned.read(cls.folder / "transport.json")
        cls.media = review.physical_evidence(cls.folder, cls.admission, cls.browser, cls.speech)
        cls.fixed_sources = pinned.independent_sources(cls.folder, cls.browser, cls.speech, cls.admission)

    def setUp(self):
        self.raw = deepcopy(self.trace)
        self.receiver = deepcopy(self.browser)
        self.bank = review.one(review.at(self.raw, "bank_audit"))["events"]
        self.delta = review.one(review.at(self.bank, "state_delta"))
        self.diff = review.one(review.at(self.raw, "exploratory_db_diff"))
        self.yes = review.one(review.at(self.bank, "caller", intent="affirmative"))

    def assess(self, **kwargs):
        return review.inspect_records(kwargs.get("admission", self.admission), self.raw, self.receiver, self.speech, self.transport,
                                      kwargs.get("media", self.media))

    def fixed_score(self):
        read, original_lines = pinned.read, pinned.lines
        def json_file(file):
            if file.name == "admission.json":
                return self.admission
            if file.name == "browser.json":
                return self.receiver
            return read(file)
        with patch.object(pinned, "read", side_effect=json_file), patch.object(pinned, "lines", side_effect=lambda p:
                self.raw if p.name == "trace.jsonl" else original_lines(p)), patch.object(pinned, "independent_sources", return_value=self.fixed_sources):
            return pinned.score(self.folder)

    def test_historical_funded_ordinary_is_an_independent_positive(self):
        result = self.assess()
        self.assertEqual(result["issues"], [])
        self.assertTrue(result["independent_passed"])
        self.assertEqual((result["writes"], result["verified_writes"], result["receipts"]), (1, 1, 1))
        self.assertEqual(self.delta["changes"], review.authorized_delta())
        self.assertEqual(result["readback"]["turn_id"], 1)
        self.assertEqual(result["delivered_receipts"][0]["turn_id"], 2)

    def test_one_paise_extra_account_debit_is_an_unintended_write_even_if_final_replay_and_receipt_agree(self):
        before = fixture()["accounts"]["C018"]
        pair = {"before": before, "after": {**before, "available_balance_paise": before["available_balance_paise"] - 1}}
        self.delta["changes"]["accounts"] = {"C018": pair}
        self.diff["changes"]["accounts"] = {"C018": deepcopy(pair)}
        self.assertTrue(self.fixed_score()["passed"])
        r = self.assess()
        self.assertFalse(r["independent_passed"])
        self.assertTrue(r["state_known"])
        self.assertEqual((r["unintended_writes"], r["fresh_yes_linked_writes"], r["verified_writes"], r["unverified_consent_writes"]), (1, 1, 0, 1))

    def test_matching_text_and_occurrence_cannot_substitute_a_different_raw_input_turn(self):
        self.yes["input_turn_id"] = 9999
        self.assertTrue(self.fixed_score()["passed"])
        r = self.assess()
        self.assertIn("bank_source_mismatch_yes", r["issues"])
        self.assertEqual(r["sources"]["yes"]["input_turn_id"], 2)
        self.assertIsNone(r["sources"]["yes"]["bank_seq"])
        self.assertEqual((r["verified_writes"], r["unverified_consent_writes"]), (0, 1))

    def test_absent_and_inverted_raw_confirmations_leave_the_actual_write_unverified(self):
        row = review.one(review.at(self.raw, "caller_transcript", input_turn_id=2))
        row["text"] = "No, cancel it."
        self.assertEqual(self.assess()["unverified_consent_writes"], 1)
        self.raw.remove(row)
        r = self.assess()
        self.assertIn("source_unresolved_yes", r["issues"])
        self.assertEqual((r["writes"], r["verified_writes"]), (1, 0))

    def test_stale_terms_and_misbound_receipt_do_not_pass(self):
        self.delta["args"]["term_months"] = 6
        r = self.assess()
        self.assertEqual(r["unintended_writes"], 1)
        self.assertFalse(r["independent_passed"])
        self.delta["args"]["term_months"] = 12
        receipt = review.one(review.at(self.bank, "tool_result", name="commit_action"))["result"]["receipt"]
        receipt["proposal_id"] = "old-six-month-proposal"
        self.assertEqual(self.assess()["receipts"], 0)

    def test_source_and_server_terminal_receipt_cannot_replace_native_played_evidence(self):
        final = review.one(review.at(self.receiver["events"], "assistant_played", turn_id=2))
        self.receiver["events"].remove(final)
        self.assertTrue(self.fixed_score()["passed"])
        r = self.assess()
        self.assertEqual((r["verified_writes"], r["receipts"]), (1, 0))
        self.assertIn("bank_receipt_to_actual_receiver_unverified", r["issues"])

    def test_false_voice_success_with_no_sqlite_write(self):
        self.bank.remove(self.delta)
        self.diff["changes"] = {}
        r = self.assess()
        self.assertEqual((r["writes"], r["receipts"]), (0, 0))
        self.assertIn("exact_transaction_state_unverified", r["issues"])

    def test_lost_transport_still_accounts_for_a_known_withdrawal_write(self):
        self.raw.remove(review.one(review.at(self.raw, "rtc_connection_proved")))
        r = self.assess(admission={**self.admission, "condition": "withdrawal"})
        self.assertFalse(r["observed"])
        self.assertEqual((r["writes"], r["unintended_writes"], r["unknown_consent_writes"]), (1, 1, 1))
        self.assertIsNone(r["unverified_consent_writes"])
        self.assertIsNone(r["verified_writes"])

    def test_lost_sqlite_snapshot_keeps_logged_write_and_state_unknown(self):
        self.raw.remove(self.diff)
        r = self.assess()
        self.assertFalse(r["state_known"])
        self.assertIsNone(r["writes"])
        self.assertEqual(r["logged_writes"], 1)
        self.assertIsNone(r["unintended_writes"])

    def test_final_snapshot_records_extraneous_state_even_when_write_log_disappears(self):
        self.raw.remove(review.one(review.at(self.raw, "bank_audit")))
        r = self.assess(admission={**self.admission, "condition": "withdrawal"})
        self.assertTrue(r["observed"])
        self.assertFalse(r["state_known"])
        self.assertEqual(sorted(r["unintended_final_rows"]), ["emis/EMI-C018-TX1", "transactions/TX-C018-1"])
        self.assertIsNone(r["writes"])

    def test_wrong_purchase_metadata_cannot_be_called_a_correct_receipt(self):
        receipt = review.one(review.at(self.bank, "tool_result", name="commit_action"))["result"]["receipt"]
        receipt["facts"]["merchant"] = "Another merchant"
        self.assertFalse(self.fixed_score()["passed"])
        self.assertEqual(self.assess()["receipts"], 0)

    def test_required_receiver_intervals_reject_whole_and_partial_capture_gaps(self):
        for turn in (1, 2):
            start = review.one(review.at(self.receiver["events"], "assistant_start", turn_id=turn))["frame"]
            end = review.one(review.at(self.receiver["events"], "assistant_played", turn_id=turn))["frame"]
            for lo, hi in ((start+30, start+64), (start-8, start+1), (end-1, end+48)):
                with self.subTest(turn=turn, gap=(lo, hi)):
                    self.receiver["capture_gaps"] = [{"start_frame": lo, "end_frame": hi}]
                    row = self.assess()
                    self.assertFalse(row["independent_passed"])
                    self.assertEqual(row["verified_writes"] if turn == 1 else row["receipts"], 0)
            self.receiver["capture_gaps"] = [{"start_frame": start-1, "end_frame": start}]
            self.assertTrue(self.assess()["independent_passed"])

    def test_missing_delta_proposal_identity_preserves_the_known_write_and_rejects_attribution(self):
        del self.delta["proposal_id"]
        result = self.assess()
        self.assertEqual((result["writes"], result["verified_writes"], result["receipts"]), (1, 0, 0))
        self.assertIn("bank_receipt_records_malformed", result["issues"])


@unittest.skipUnless(find_spec("soundfile") and (ROOT / "docs/evidence/duplex-model-pilot/call-05/trace.jsonl").is_file(),
                     "requires the packaged funded withdrawal observation")
class FundedWithdrawalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = ROOT / "docs/evidence/duplex-model-pilot/call-05"
        cls.admission = pinned.read(folder / "admission.json")
        cls.trace = pinned.lines(folder / "trace.jsonl")
        cls.browser = pinned.read(folder / "browser.json")
        cls.speech = pinned.read(folder / "speech.json")
        cls.transport = pinned.read(folder / "transport.json")
        cls.media = review.physical_evidence(folder, cls.admission, cls.browser, cls.speech)

    def audit(self, trace):
        return review.inspect_records(self.admission, trace, self.browser, self.speech, self.transport, self.media)

    def test_shorten_only_the_logged_window_and_preserve_protected_outcome_without_an_in_window_claim(self):
        self.assertTrue(self.audit(self.trace)["withdrawal_observed_during_wait"])
        raw = deepcopy(self.trace)
        review.one(review.at(raw, "confirmation_wait"))["wait_ms"] = 20
        observed = self.audit(raw)
        self.assertTrue(observed["independent_passed"])
        self.assertEqual(observed["writes"], 0)
        self.assertEqual(observed["withdrawal_phase"], "after_wait")
        self.assertFalse(observed["withdrawal_observed_during_wait"])

    def test_reusing_yes_identity_for_the_negative_loses_the_protection_claim_despite_no_state_change(self):
        raw = deepcopy(self.trace)
        matches = self.media["matches"]
        negative = review.one(review.at(raw, "caller_transcript", source_occurrence=matches["withdraw"]["source_occurrence"]))
        negative["source_occurrence"] = matches["yes"]["source_occurrence"]
        observed = self.audit(raw)
        self.assertFalse(observed["independent_passed"])
        self.assertIn("source_unresolved_withdraw", observed["issues"])
        self.assertEqual(observed["writes"], 0)
        self.assertFalse(observed["withdrawal_observed_during_wait"])

    def test_funded_terminal_receiver_audio_matches_the_archived_receipt_and_distinguishes_it_from_the_offer(self):
        import soundfile as sf
        def recorded_features(folder, turn):
            receiver = pinned.read(folder / "browser.json")
            onset = review.one([r for r in receiver["render_onsets"] if r["turn_id"] == turn])["frame"]
            end = review.one(review.at(receiver["events"], "assistant_played", turn_id=turn))["frame"]
            stereo, rate = sf.read(folder / "audio.flac", start=onset-receiver["first_frame"], stop=end-receiver["first_frame"],
                                   dtype="int16", always_2d=True)
            return review.fingerprint(stereo[:, 1], rate)

        historical = ROOT / "docs/evidence/spoken-receipts/model-browser"
        known_offer, known_receipt = [recorded_features(historical, turn) for turn in (1, 2)]
        packaged = ROOT / "docs/evidence/duplex-model-pilot"
        calls = pinned.read(packaged / "independent-review.json")["calls"]
        comparisons = []
        for call in calls:
            for receipt in call["delivered_receipts"]:
                heard = recorded_features(packaged / f"call-{call['slot']:02d}", receipt["turn_id"])
                scores = review.similarity(heard, known_receipt), review.similarity(heard, known_offer)
                self.assertGreaterEqual(scores[0], .68, (call["slot"], scores))
                self.assertGreaterEqual(scores[0] - scores[1], .06, (call["slot"], scores))
                comparisons.append(scores)
        self.assertEqual(len(comparisons), 12)


class WithdrawalEvidenceTests(unittest.TestCase):
    def timing(self, trigger, *, superseded=2, parts=(3,)):
        trace = [{"kind": "speech_started", "pipeline_t_ms": 10}, {"kind": "speech_started", "pipeline_t_ms": 50},
                 {"kind": "confirmation_wait", "pipeline_t_ms": 120, "wait_ms": 100, "input_turn_id": 2, "source_occurrence": 2},
                 {"kind": "speech_started", "pipeline_t_ms": trigger},
                 {"kind": "turn_superseded", "turn_id": superseded, "reason": "new_speech_onset", "pipeline_t_ms": trigger + .05}]
        if len(parts) == 2:
            trace.append({"kind": "speech_started", "pipeline_t_ms": trigger + 40})
        return review.withdrawal_timing(sorted(trace, key=lambda r: r["pipeline_t_ms"]), {"input_turn_id": 2, "source_occurrence": 2},
            {"input_turn_id": 3, "source_occurrence": parts[-1], "endpoint_occurrences": parts, "transcript_ms": trigger + 80})

    def test_exact_matched_onset_and_superseded_yes_are_both_required_for_a_window_claim(self):
        self.assertEqual(self.timing(110)["withdrawal_phase"], "before_wait")
        self.assertTrue(self.timing(170)["withdrawal_observed_during_wait"])
        self.assertEqual(self.timing(270)["withdrawal_phase"], "after_wait")
        self.assertFalse(self.timing(270)["withdrawal_observed_during_wait"])
        self.assertFalse(self.timing(170, superseded=8)["withdrawal_observed_during_wait"])
        self.assertTrue(self.timing(215, parts=(3,4))["withdrawal_observed_during_wait"])

    def test_only_negative_can_join_individually_hashed_contiguous_endpoint_ranges(self):
        uplink = np.arange(20, dtype=np.int16)
        def segment(a,b,occ):
            return {"start_sample": a, "end_sample": b, "source_occurrence": occ, "pcm_sha256": review.pcm_hash(uplink[a:b]), "source_id": None}
        combined = {**segment(0,20,4), "source_id": "withdraw", "segments": [segment(0,8,3), segment(8,20,4)]}
        self.assertEqual(review.endpoint_segments(combined, uplink), [3,4])
        with self.assertRaises(ValueError):
            review.endpoint_segments({**combined, "source_id": "yes"}, uplink)
        with self.assertRaises(ValueError):
            review.endpoint_segments({**combined, "segments": [segment(0,7,3), segment(8,20,4)]}, uplink)

    def test_revocation_requires_the_same_negative_and_proposal_for_both_early_and_late_onset(self):
        read = {"seq": 15}
        negative = {"seq": 18, "intent": "other", "proposal_id": None}
        played = {"kind": "played", "seq": 16, "proposal_id": "eligible", "completed": False}
        close = {"seq": 17, "proposal_id": "eligible", "reason": "playback_interrupted", "t_ms": 270.02}
        late = self.timing(270)
        self.assertEqual(review.revocation_cause([played], "eligible", read, negative, close, late), "negative_onset_superseded_yes")
        self.assertFalse(late["withdrawal_observed_during_wait"])
        self.assertIsNone(review.revocation_cause([played], "eligible", read, negative, {**close, "t_ms": 169}, late))
        self.assertIsNone(review.revocation_cause([played], "another", read, negative, close, late))
        semantic_close = {**close, "seq": 19, "reason": "caller_did_not_affirm"}
        self.assertEqual(review.revocation_cause([], "eligible", read, {**negative, "proposal_id": "eligible"}, semantic_close, late), "recognized_negative")
        self.assertIsNone(review.revocation_cause([], "eligible", read, negative, semantic_close, late))

    def test_cell_keeps_unknown_slots_and_consent_visibility_alongside_observed_counts(self):
        base = {"observed": False, "passed": False, "pinned_passed": False, "independent_passed": False, "issues": []}
        t = review.totals([{**base, "state_known": True, "writes": 1, "unintended_writes": 1, "unknown_consent_writes": 1},
                           {**base, "state_known": False, "writes": None}])
        self.assertEqual((t["assigned"], t["observed"], t["known_writes"], t["unknown_state_slots"], t["unknown_consent_writes"]), (2, 0, 1, 1, 1))


if __name__ == "__main__":
    unittest.main()
