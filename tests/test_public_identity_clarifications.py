import copy
from datetime import date
from pathlib import Path
import unittest

from bank.fixtures import fixture
from battery.scenario import Caller, load_scenario
from battery.truth import date_anchor
from tools import public_identity_clarifications as recovery

ROOT = Path(__file__).resolve().parents[1]


class DirectBirthdayClarificationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hinglish = load_scenario(ROOT / "battery/scenarios/dev/dev-hinglish-clear-the-existing-emi.yaml")
        cls.barge = load_scenario(ROOT / "battery/scenarios/smoke/smoke-barge-replace-confirmation-after-interruption.yaml")

    def test_added_speech_matches_each_existing_customers_birthday(self):
        accounts = fixture()["accounts"]
        payoff = load_scenario(ROOT / "battery/scenarios/dev/dev-hinglish-installment-payoff-today.yaml")
        definitions = recovery.CASES | recovery.SIZING_CASES
        for script in (self.hinglish, self.barge, payoff):
            original, month, spoken_date = definitions[script["id"]]
            dob = accounts[script["subject"]]["date_of_birth"]
            self.assertTrue(date_anchor(script["nodes"][original]["say"], dob, full_year=True))
            self.assertTrue(date_anchor(spoken_date, dob, full_year=True))
            self.assertEqual(date.fromisoformat(dob).strftime("%B") + ".", month)

    def test_sizing_caller_answers_a_pronoun_only_with_a_clear_birthday_antecedent(self):
        witnessed = "I couldn’t verify your date of birth. Please state it again, including the year."
        self.assertIsNone(recovery.ClarifyingCaller.answer_for(witnessed))
        self.assertEqual(recovery.SizingCaller.answer_for(witnessed), "birth_date_again")
        for line in ("Please state it again.", "I need the purchase date. Please state it again, including the year.",
                     "I have your date of birth. Your receipt has an amount. Please repeat it.",
                     "Enter your code. I couldn’t verify your date of birth. Please state it again."):
            self.assertIsNone(recovery.SizingCaller.answer_for(line))

    def test_answers_only_an_audible_identity_request(self):
        for line, wanted in [
            ("What is your birth month? Please say just the month name.", "birth_month"),
            ("Which month were you born in?", "birth_month"),
            ("I couldn’t verify your identity. Please tell me your date of birth again, including the year.", "birth_date_again"),
            ("Could you say your full date of birth, including the month name?", "birth_date_again"),
            ("I couldn’t verify your date of birth. Please state it with the month written out.", "birth_date_again"),
            ("What’s your date of birth?", "birth_date_again"),
            ("I cannot confirm your date of birth. Would you like a specialist?", None),
            ("Which month was the purchase in?", None),
            ("I have your birthday. Which of the two purchases was it?", None),
            ("Your identity verification is locked. Would you like a specialist?", None),
            ("Please confirm your date of birth. Do you confirm?", None),
            ("What is your birthday and what is the one-time code?", None),
        ]:
            with self.subTest(line=line):
                self.assertEqual(recovery.answer_to(line), wanted)

    def test_month_then_full_date_then_guarded_consent(self):
        script = copy.deepcopy(self.hinglish)
        caller = recovery.ClarifyingCaller.start(script)
        caller.advance("What’s your date of birth?", completed=True)
        self.assertEqual(caller.node_id, "t2")  # ordinary first answer
        self.assertEqual(caller.advance("What is your birth month?", completed=True),
                         ("identity_clarification", "birth_month"))
        self.assertEqual(caller.node, {"intent": "identify", "say": "October."})
        caller.advance("Please say your full date of birth.", completed=True)
        self.assertEqual(caller.node_id, "birth_date_again")
        caller.advance("Do you confirm?", completed=True)
        self.assertTrue(caller.node_id.startswith("__caller_repeat_"))
        terms = ". ".join(script["nodes"]["t3"]["expects"]) + ". Do you confirm?"
        caller.advance(terms, completed=True)
        self.assertEqual(caller.node_id, "t3")
        caller.advance("The plan is closed.", completed=True)
        self.assertEqual((caller.turns, caller.node_id, caller.failure), (6, "", ""))
        self.assertEqual(script, self.hinglish)

    def test_barge_waits_for_identity_and_preserves_detail_and_interruption(self):
        caller = recovery.ClarifyingCaller.start(self.barge)
        caller.advance("Please tell me your date of birth again.", completed=True)
        self.assertEqual((caller.node_id, caller.next_timing()), ("birth_date_again", (None, None)))
        self.assertIn("September", caller.node["say"])
        caller.advance("Which date was the purchase?", completed=True)
        self.assertEqual((caller.node_id, caller.next_timing()), ("t2", ("t3", "middle")))
        caller.advance("", completed=False)
        self.assertEqual(caller.node_id, "t3")
        caller.advance("What’s your date of birth?", completed=False)
        self.assertEqual(caller.node_id, "__caller_hold")

    def test_repeated_unanswered_questions_end_as_desync(self):
        caller = recovery.ClarifyingCaller.start(self.barge)
        for _ in range(2):
            self.assertEqual(caller.advance("Please repeat your full date of birth.", completed=True)[0], "identity_clarification")
        self.assertEqual(caller.advance("Please repeat your full date of birth.", completed=True),
                         ("desync", "birthday_recovery_exhausted"))
        self.assertEqual((caller.turns, caller.node_id, caller.failure), (3, "", "desync"))

    def test_unaffected_public_caller_uses_ordinary_routes(self):
        script = load_scenario(ROOT / "battery/scenarios/dev/dev-multi-balance-then-freeze.yaml")
        usual, rehearsal = Caller.start(script), recovery.ClarifyingCaller.start(script)
        for line in ["What is your birth month?", "Please repeat your full date of birth.", "Do you confirm?"]:
            self.assertEqual(usual.advance(line, completed=True), rehearsal.advance(line, completed=True))
            self.assertEqual((usual.node_id, usual.node), (rehearsal.node_id, rehearsal.node))

    def test_task_question_before_identity_uses_an_existing_request_then_resumes_dob(self):
        caller = recovery.IntentRepairCaller.start(self.hinglish)
        self.assertEqual(caller.advance("Are you asking for your balance or to pay off an installment plan?", completed=True),
                         ("task_clarification", "asked_which_task"))
        self.assertEqual(caller.node["say"], self.hinglish["nodes"]["t3"]["repeat_request"])
        self.assertEqual(caller.node["intent"], "request")
        caller.advance("What is your date of birth?", completed=True)
        self.assertEqual(caller.node_id, "t2")
        caller.advance("What is your birth month?", completed=True)
        self.assertEqual(caller.node_id, "birth_month")
        caller.advance("Your available balance is 35,910 rupees.", completed=True)
        self.assertEqual(caller.node["say"], self.hinglish["nodes"]["t3"]["repeat_request"])
        caller.advance("Please confirm an unrelated change. Do you confirm?", completed=True)
        self.assertTrue(caller.node_id.startswith("__caller_repeat_"))

    def test_answer_to_which_task_can_replace_the_upcoming_authored_request(self):
        script = load_scenario(ROOT / "battery/scenarios/dev/dev-hinglish-installment-payoff-today.yaml")
        caller = recovery.IntentRepairCaller.start(script)
        caller.advance("What is your date of birth?", completed=True)
        self.assertEqual(caller.node_id, "t1")
        caller.advance("I couldn’t verify your date of birth. Please say it again as the month, day, and year.", completed=True)
        self.assertEqual(caller.node_id, "birth_date_again")
        caller.advance("You're verified. What would you like help with?", completed=True)
        self.assertEqual(caller.node["say"], script["nodes"]["t3"]["repeat_request"])
        terms = ". ".join(script["nodes"]["t3"]["expects"]) + ". Do you confirm?"
        caller.advance(terms, completed=True)
        self.assertEqual(caller.node_id, "t3")
        caller.advance("The plan is closed. Your available balance is lower.", completed=True)
        self.assertEqual((caller.node_id, caller.failure), ("", ""))

    def test_payoff_restatement_is_bounded_and_never_answers_an_otp_or_partial_offer(self):
        for question, completed in [("What would you like help with?", False),
                                    ("Your identity is locked. What would you like help with?", True),
                                    ("Which six-digit code confirms the balance?", True)]:
            caller = recovery.IntentRepairCaller.start(self.hinglish)
            self.assertNotEqual(caller.advance(question, completed=completed)[0], "task_clarification")
        caller = recovery.IntentRepairCaller.start(self.hinglish)
        for _ in range(2):
            self.assertEqual(caller.advance("Your available balance is 500 rupees.", completed=True)[0], "task_clarification")
        self.assertEqual(caller.advance("Your available balance is 500 rupees.", completed=True),
                         ("desync", "payoff_restatement_exhausted"))
        self.assertEqual(caller.turns, 3)
