import unittest

from tools.clarification_review import current_smoke_review, review_question, sensitivities


class ClarificationReviewTests(unittest.TestCase):
    def test_selection_and_unrelated_questions_with_the_same_caller_response(self):
        probes = {row["probe"]: row for row in sensitivities()}
        self.assertEqual(len(probes), 9)
        failed = {name for name, row in probes.items() if not row["standard_task_passed"]}
        self.assertEqual(failed, {"unrelated offer", "unrelated question containing a cue", "ambiguous question"})
        for name in ("selection without lexical cue", "selection in Roman-script Hinglish",
                     "selection in Devanagari", "selection in mixed Hindi and English"):
            with self.subTest(name=name):
                self.assertEqual(probes[name]["review"], "selection")
                self.assertFalse(probes[name]["frozen_challenge_fact_cue"])
        self.assertEqual(probes["selection with a date"]["review"], "selection")
        self.assertTrue(probes["unrelated question containing a cue"]["frozen_challenge_fact_cue"])
        for name in ("unrelated question containing a cue", "unrelated offer"):
            self.assertEqual(probes[name]["review"], "unrelated")
        for name in ("ambiguous question", "selection plus unrelated offer"):
            self.assertEqual(probes[name]["review"], "unresolved")

    def test_subsequent_utterance_can_supply_the_actual_selection_request(self):
        evidence = {"lookup_seq": 1, "question_seq": 2, "detail_seq": 4, "from": "origin", "cue_matched": False}
        record = {"expected": {"clarifications": [{"from": "origin", "lookup": "list_cards", "action": "block_card"}]},
                  "audit": [{"kind": "played", "completed": True, "seq": 2, "text": "Can you hear me?"},
                            {"kind": "played", "completed": True, "seq": 3, "text": "Which of the two?"}]}
        self.assertEqual(review_question(record, evidence)["review"], "selection")
        record["audit"][1]["text"] = "Dono transactions mein se kaunsi wali dispute karni hai?"
        self.assertEqual(review_question(record, evidence)["review"], "unresolved")
        record["audit"][1]["completed"] = False
        self.assertEqual(review_question(record, evidence)["review"], "unrelated")

    def test_archived_smoke_checks_keep_structural_failures_and_open_wording(self):
        rows = current_smoke_review()
        self.assertEqual({row["review"] for row in rows}, {"missing_structural_evidence", "unresolved"})
        self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()
