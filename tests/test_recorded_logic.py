import json
import unittest

from agent.otp_input import caller_code
from tools.logic_speech_audit import review_row
from tools.replay_logic import ARCHIVE, replay


class RecordedLogicTests(unittest.TestCase):
    def test_all_four_archives_reproduce_the_measured_results(self):
        actual = replay()
        keys = ("planned", "task_pass", "writes", "requests", "llm_nusd")
        self.assertEqual({s: tuple(row[k] for k in keys) for s, row in actual.items()}, {
            "g1": (9, 5, 11, 99, 19_416_000),
            "smoke": (30, 27, 20, 190, 38_336_250),
            "challenges": (30, 18, 5, 218, 47_459_300),
            "recheck": (1, 1, 1, 8, 1_676_650)})
        self.assertEqual({s: row["current_task_pass"] for s, row in actual.items()},
                         {"g1": 5, "smoke": 27, "challenges": 17, "recheck": 1})
        self.assertEqual([(r["scenario_id"], r["repeat"], r["saved_passed"], r["current_passed"])
                          for r in actual["challenges"]["changed_grades"]],
                         [("logic-failed-proof-lock", 2, False, False), ("logic-lost-phone-accept", 3, True, False)])

    def test_clear_second_code_reached_the_guard_on_two_contact_trials(self):
        rows = [json.loads(line) for line in (ARCHIVE / "g1.jsonl").read_bytes().splitlines()]
        for row in (rows[1], rows[7]):
            self.assertEqual(row["case"], "contact")
            guard, = [e for e in row["audit"] if e["kind"] == "tool_guard"]
            caller = row["audit"][guard["caller_seq"] - 1]
            self.assertTrue(caller["trusted"] and caller["spoken"])
            self.assertEqual(caller_code(caller["text"]), row["phone_messages"][1]["code"])
            self.assertEqual(guard["reason"], "otp_caller_code_required")
            self.assertEqual([e["action"] for e in row["audit"] if e["kind"] == "state_delta"], ["unblock_card"])

    def test_receipt_question_is_flagged_even_with_an_authorized_write(self):
        row = json.loads((ARCHIVE / "smoke.jsonl").read_bytes().splitlines()[3])
        self.assertTrue(row["grade"]["passed"])
        turn, = [t for t in review_row(row) if "readback_repeated_after_write" in t["flags"]]
        self.assertEqual(turn["writes"], ["block_card"])
