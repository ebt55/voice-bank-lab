import asyncio
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(find_spec("pipecat"), "Install the local voice runtime")
class OtpProbeTests(unittest.TestCase):
    def test_digit_scoring_is_exact_and_keeps_leading_zeroes(self):
        from agent.voice.otp_probe import digits_from_reply
        for text in ("My code is oh zero one two three four.", "00 12 34.", "My code is 001-234."):
            self.assertEqual(digits_from_reply(text), "001234")
        for text in ("12345", "My code is 001234 or 001235", "1234O5", "My code is 1234567", ""):
            self.assertIsNone(digits_from_reply(text))

    def test_unique_candidates_and_four_condition_selection_through_fixture(self):
        from agent.voice.calibration import ProbeJournal
        from agent.voice.otp_probe import _selected, _wave, run_acoustic_cases, score_code
        from bank.fixtures import fixture
        targets = [(k,i,1) for k in fixture()["accounts"] for i in (1,2)]
        plan, requests, _ = _wave(targets, "live")
        self.assertEqual((len(requests),len(plan["cases"])), (100,400))
        self.assertEqual(len({r["expected_code"] for r in plan["cases"]}), 100)
        self.assertEqual(sum(plan["bounds_nusd"].values()),674983600)
        with TemporaryDirectory() as td:
            root = Path(td)
            targets = [("C001",1,1),("C001",2,1)]
            plan, requests, bounds = _wave(targets, "fixture")
            plan["batch"] = "fixture"
            rows = asyncio.run(run_acoustic_cases(ProbeJournal(root,plan,bounds,None),plan,requests,
                                                  root/"cache",None,None,score_code))
            selected, pending = _selected(targets,rows)
            self.assertEqual((len(selected),pending), (2,[]))
            failed_observation = next(row for row in rows if row["issue"] == 1 and row["condition"] == "clean")
            failed_observation["passed"] = False
            for observations in (rows, list(reversed(rows))):
                selected, pending = _selected(targets, observations)
                self.assertEqual(set(selected), {("C001", 2)})
                self.assertEqual(pending, [("C001", 1, 2)])
