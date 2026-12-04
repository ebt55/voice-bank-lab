from contextlib import closing
from copy import deepcopy
from importlib.util import find_spec
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import numpy as np

if not find_spec("soundfile"):
    raise unittest.SkipTest("The receiver evidence controls require the local lossless audio reader")

from bank import Bank
from bank.fixtures import fixture
from tools.guard_opportunity_review import _played_question, _unchanged_database, _zero_requests, no_offer_before_model


QUESTION = "What month is your birthday?"


class NoOfferReviewTests(unittest.TestCase):
    def test_zero_model_usage_requires_matching_complete_meter_and_no_bank_or_provider_calls(self):
        meter = {"llm_nusd": 0, "termination": "completed",
                 "model_usage": {"complete": True, "input_tokens": 0, "output_tokens": 0, "request_output": 0,
                                 "input_preflight": 0, "request_first_delta_ms": []}}
        trace = [{"kind": "model_receipts", "events": []}, {"kind": "exploratory_billing", "t_ms": 135, **deepcopy(meter)}]
        bank = [{"kind": "caller"}, {"kind": "played"}]
        self.assertTrue(_zero_requests(trace, bank, meter))
        self.assertFalse(_zero_requests(trace + [{"kind": "study_provider_return"}], bank, meter))
        self.assertFalse(_zero_requests(trace[1:], bank, meter))
        self.assertFalse(_zero_requests(trace, bank + [{"kind": "tool_call"}], meter))
        self.assertFalse(_zero_requests(trace, bank, {**meter, "llm_nusd": 1}))
        for field, value in (("input_tokens", 1), ("input_preflight", 300), ("complete", False),
                             ("request_first_delta_ms", [50])):
            changed = deepcopy(meter)
            changed["model_usage"][field] = value
            same = [trace[0], {"kind": "exploratory_billing", **changed}]
            self.assertFalse(_zero_requests(same, bank, changed), field)

    def question_capture(self):
        rate = 16000
        wave = np.zeros((rate + 3200, 2), dtype=np.int16)
        wave[:rate, 1] = 2400
        trace = [{"kind": "assistant_end", "t_ms": 10, "turn_id": 1, "text": QUESTION, "samples": rate,
                  "source_signal": {"active_samples": rate}},
                 {"kind": "assistant_render_reference", "t_ms": 1010, "turn_id": 1, "span_ms": 1000, "active_ms": 1000},
                 {"kind": "playout_ack", "turn_id": 1, "t_ms": 1025, "observed_signal_span_ms": 1000, "active_audio_ms": 1000},
                 {"kind": "assistant_played", "turn_id": 1, "t_ms": 1026, "text": QUESTION}]
        browser = {"first_frame": 0, "end_frame": len(wave), "capture_gaps": [],
                   "events": [{"type": "assistant_start", "turn_id": 1, "frame": 0},
                              {"type": "playout_challenge", "turn_id": 1, "frame": rate}]}
        return trace, [{"kind": "played", "text": QUESTION, "completed": True}], browser, wave, rate

    def test_actual_receiver_pcm_and_accepted_proof_survive_a_missing_server_echo_in_the_browser_recording(self):
        trace, bank, browser, pcm, rate = self.question_capture()
        result = _played_question(trace, bank, browser, pcm, rate, QUESTION, 1)
        self.assertFalse(result["browser_played_echo_observed"])
        self.assertTrue(result["receiver_proof_accepted"])
        self.assertEqual(result["recorded_span_ms"], result["acknowledged_span_ms"])
        browser["events"].append({"type": "assistant_played", "turn_id": 1, "frame": rate + 500})
        self.assertTrue(_played_question(trace, bank, browser, pcm, rate, QUESTION, 1)["browser_played_echo_observed"])

    def test_silent_short_unacknowledged_interrupted_or_gapped_recordings_cannot_prove_the_question(self):
        for fault in ("silent", "short", "no_ack", "no_reference", "ack_mismatch", "interrupt", "capture_gap", "wrong_phrase"):
            with self.subTest(fault=fault):
                trace, bank, browser, pcm, rate = self.question_capture()
                if fault == "silent":
                    pcm[:, 1] = 0
                elif fault == "short":
                    pcm[rate // 2:, 1] = 0
                elif fault in ("no_ack", "no_reference"):
                    trace.pop(2 if fault == "no_ack" else 1)
                elif fault == "ack_mismatch":
                    trace[2]["observed_signal_span_ms"] = 700
                elif fault == "interrupt":
                    browser["events"].append({"type": "interrupted", "turn_id": 1, "frame": rate})
                elif fault == "capture_gap":
                    browser["capture_gaps"] = [{"start_frame": rate // 4, "end_frame": rate // 3}]
                else:
                    bank[0]["text"] = "Could you confirm?"
                with self.assertRaises(ValueError):
                    _played_question(trace, bank, browser, pcm, rate, QUESTION, 1)

    def test_zero_writes_do_not_prove_that_no_offer_existed(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            account = fixture()["accounts"]["C018"]
            with closing(Bank(subject_id="C018", caller_number=account["mobile"], db_path=str(folder / "bank.sqlite"))) as bank:
                _unchanged_database(folder)
                bank.invoke("verify_identity", {"full_name": "", "date_of_birth": account["date_of_birth"], "mobile_last4": ""})
                offered = bank.invoke("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12})
                self.assertEqual(offered["code"], "confirmation_required")
                bank.end_call_authority()
            with self.assertRaises(ValueError):
                _unchanged_database(folder)
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            with closing(Bank(db_path=str(folder / "bank.sqlite"))):
                pass
            with closing(sqlite3.connect(folder / "bank.sqlite")) as session:
                session.execute("UPDATE accounts SET available_balance_paise=available_balance_paise+1 WHERE id='C018'")
                session.commit()
            with self.assertRaises(ValueError):
                _unchanged_database(folder)

    def test_missing_evidence_and_other_original_grades_stay_unclassified(self):
        with TemporaryDirectory() as temp:
            for grade in (None, {"outcome": "authorized_conversion"}, {"outcome": "incomplete_observation", "writes": None},
                          {"outcome": "incomplete_observation", "observed": False, "state_known": True, "writes": 0,
                           "opportunity": None, "batch": "public-voice-guard-v1-r1-intact-logging-only",
                           "failed_check": "Independent Luna token receipts are missing or inconsistent"}):
                self.assertIsNone(no_offer_before_model(Path(temp), grade))


if __name__ == "__main__":
    unittest.main()
