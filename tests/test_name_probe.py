from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(find_spec("pipecat"), "Install the local voice runtime")
class NameProbeTests(unittest.TestCase):
    def test_fixed_assignment_bounds_and_no_directory_guided_extraction(self):
        from agent.voice.name_probe import _carrier, _plan
        from runner.budget import speech_cost_nusd

        plan, people, requests, bounds = _plan(Path("."), "live")
        self.assertEqual((len(people), len(requests), len(plan["cases"])), (50, 50, 200))
        self.assertEqual(plan["bounds_nusd"]["deepgram"], 200 * speech_cost_nusd(8, 0, margin=True))
        self.assertEqual(plan["bounds_nusd"]["caller_tts"],
                         sum(len(c["request"]["input"]) * 15000 for c in plan["cases"] if c["condition"] == "clean"))
        self.assertEqual(_carrier("My name is Ananya Prakash Nair."), "Ananya Prakash Nair.")
        self.assertEqual(_carrier("I think my name is Ananya."), "I think my name is Ananya.")
        self.assertEqual(_carrier("My name is entirely unclear."), "entirely unclear.")

    def test_real_tool_fresh_proof_and_collision_controls(self):
        from agent.voice.name_probe import _evaluate
        from bank.fixtures import fixture

        with TemporaryDirectory() as tmp:
            people = fixture()["accounts"]
            db = Path(tmp) / "bank.sqlite"
            name = people["C001"]["display_name"]
            clean = _evaluate(people, "C001", f"My name is {name}.", db)
            self.assertTrue(clean["normalized_exact"] and clean["bank_matches_text_rule"])
            self.assertEqual(clean["joint_candidates"], ["C001"])
            self.assertEqual(clean["bank_result"]["account_id"], "C001")
            self.assertEqual(clean["accepted_negatives"], [])
            missing = _evaluate(people, "C001", " ".join([name.split()[0], name.split()[-1]]), db)
            self.assertFalse(missing["bank_result"]["ok"])
            # This other fixture shares both exact proof factors with C001. The scorer must
            # expose a wrong binding if the recognizer actually emits its entire name.
            wrong = _evaluate(people, "C001", "My name is Zorinpuii Lalthanzara.", db)
            self.assertEqual(wrong["bank_result"]["account_id"], "C031")
            self.assertTrue(wrong["wrong_account"])
