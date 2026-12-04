from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from battery.scenario import audio_nodes
from runner.budget import Bound, BudgetExceeded
from runner.calibration import select_cases
from runner.calls import FixtureModel, regrade, text_call
from runner.matched_input_pilot import FIRST_MODEL, FIRST_SPEECH, ROOT, PilotLedger, recognized_turns
from tools.summarize_matched_input import _verify_input_roles, first_difference, slot_summary


class MatchedInputPilotTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        smoke, _ = select_cases(ROOT)
        cls.case = smoke[0]
        cls.sources = {k: {"transcript": n["say"], "source_wav_sha256": "a" * 64}
                       for k, n in audio_nodes(cls.case).items()}

    def test_identity_transcription_yields_the_same_bank_grade_for_both_versions(self):
        for arm in ("v0", "v1"):
            with self.subTest(arm=arm):
                meta = {"agent_version": arm, "condition": "text", "readback_decision": {"code_spoken": True}}
                authored, _ = text_call(self.case, meta, "fake")
                recognized, _ = recognized_turns(self.case, meta, FixtureModel(), self.sources, fixture=True)
                self.assertEqual(recognized["grade"], regrade(recognized))
                self.assertEqual(authored["grade"], recognized["grade"])
                self.assertEqual(first_difference(authored, recognized)["kind"], "no_measured_difference")

    def test_recognized_input_and_original_grader_truth_remain_independent(self):
        start = self.case["start"]
        original = self.sources[start]["transcript"]
        heard = original + " Thank you."
        sources = {**self.sources, start: {**self.sources[start], "transcript": heard}}
        meta = {"agent_version": "v0", "condition": "text", "readback_decision": {"code_spoken": True}}
        record, _ = recognized_turns(self.case, meta, FixtureModel(), sources, fixture=True)
        caller = next(e for e in record["audit"] if e["kind"] == "caller")
        self.assertEqual(caller["text"], heard)
        self.assertEqual(record["caller_truth"][0]["original_text"], original)
        record["input_mode"] = "recognized_text"
        _verify_input_roles(record, self.case, sources)
        with self.assertRaises(ValueError):
            _verify_input_roles(record, self.case, self.sources)
        self.assertEqual(slot_summary(record, 1)["first_recognition_difference"], {"turn": 1, "node": start})
        sources[start] = {**sources[start], "transcript": ""}
        empty, _ = recognized_turns(self.case, meta, FixtureModel(), sources, fixture=True)
        self.assertEqual((empty["termination"], empty["input_reason"]), ("desync", "empty_prerecorded_transcript"))
        self.assertFalse(empty["caller_truth"])
        self.assertFalse(any(e["kind"] == "caller" for e in empty["audit"]))

    def test_reservations_are_idempotent_and_enforce_both_ceilings_across_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = PilotLedger(Path(tmp), calibration=True)
            ledger.opening_speech_nusd = FIRST_SPEECH + 100
            first = [("first", Bound(llm=FIRST_MODEL, deepgram=FIRST_SPEECH))]
            ledger.reserve("pilot", first)
            ledger.reserve("pilot", first)
            with self.assertRaises(BudgetExceeded):
                ledger.reserve("pilot", [("would_exceed_opening", Bound(deepgram=101))])
            with self.assertRaises(BudgetExceeded):
                ledger.reserve("pilot", [("would_exceed_total", Bound(llm=450_000_000))])
            with self.assertRaises(ValueError):
                ledger.reserve("replacement", [("duplicate_study", Bound(llm=1))])
            ledger.reserve("pilot", [("funded_retry", Bound(llm=1, deepgram=100))])
            with closing(ledger._db()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM spend").fetchone()[0], 2)
