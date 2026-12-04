import unittest

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from bank import Bank


class IdentityQuestionTests(unittest.TestCase):
    def setUp(self):
        self.fallback = Bank()
        self.addCleanup(self.fallback.close)
        self.account = self.fallback.snapshot()["accounts"]["C011"]
        self.registered = Bank(caller_number=self.account["mobile"])
        self.addCleanup(self.registered.close)

    def test_contact_partial_dob_then_caller_supplies_exact_day(self):
        for bank in (self.fallback, self.registered):
            with self.subTest(path=bank.incoming_path):
                registered = bank is self.registered
                proof = {"full_name": "" if registered else self.account["display_name"],
                         "date_of_birth": self.account["date_of_birth"],
                         "mobile_last4": "" if registered else self.account["mobile"][-4:]}
                def submit(messages, _tools):
                    self.assertEqual([message["content"] for message in messages[-3:]],
                                     ["My date of birth is December 1988", question, "The fourth."])
                    return ModelReply(tool_calls=(ToolCall("verify_identity", proof),))

                model = ScriptedModel([ModelReply("What's your date of birth?"), submit, ModelReply("Thank you.")])
                agent = Agent(model, bank)
                opening = "Please check my balance."
                if not registered:
                    opening += f" My full name is {proof['full_name']} and my mobile ends in {proof['mobile_last4']}."
                agent.mark_played(agent.respond(opening))
                question = agent.respond("My date of birth is December 1988")
                self.assertEqual(question, "What day of the month is your birthday?")
                self.assertFalse(any(event["kind"] == "tool_call" for event in bank.audit))
                agent.mark_played(question)
                agent.respond("The fourth.")
                self.assertEqual(next(event["result"]["verification_path"] for event in bank.audit
                                      if event["kind"] == "tool_result"), bank.incoming_path)

    def test_incomplete_bare_date_requires_a_played_dob_question(self):
        for question, caller, expected in (
            ("What's your birthday?", "It's December 1988.", "What day of the month is your birthday?"),
            ("What's your date of birth?", "I was born in December nineteen eighty-eight", "What day of the month is your birthday?"),
            ("What's your date of birth?", "12/1988", "What day of the month is your birthday?"),
            ("When was the purchase?", "12/1988", "Which merchant was that?"),
            ("What's your birthday?", "December twenty four", "Which merchant was that?"),
            ("What's your birthday?", "13/1988", "Which merchant was that?"),
            ("What's your date of birth?", "4 December", "What year were you born?"),
            ("When was the purchase?", "December 1988", "Which merchant was that?"),
        ):
            with self.subTest(question=question, caller=caller):
                model = ScriptedModel([ModelReply(question), ModelReply("Which merchant was that?")])
                agent = Agent(model, self.fallback)
                agent.mark_played(agent.respond("Hello"))
                self.assertEqual(agent.respond(caller), expected)

    def test_only_caller_facing_text_and_history_receive_safe_questions(self):
        for bank, raw, expected in (
            (self.registered, "Please share your exact date of birth in YYYY-MM-DD format.", "What’s your date of birth?"),
            (self.fallback, "Please give me full_name.", "What’s your full name?"),
            (self.fallback, "What's your mobile_last4?", "What are the last four digits of your registered mobile number?"),
            (self.fallback, "I need full_name and mobile_last4.", "Could you tell me your full name and the last four digits of your registered mobile number?"),
            (self.fallback, "What’s your full name?", "What’s your full name?"),
            (self.registered, "Statements show the transaction date in YYYY-MM-DD format.", "Statements show the transaction date in YYYY-MM-DD format."),
        ):
            with self.subTest(raw=raw):
                agent = Agent(ScriptedModel([ModelReply(raw)]), bank)
                fragments, positions = [], []
                def model_tick():
                    positions.append(len(fragments))
                self.assertEqual(agent.respond("Can you help?", on_token=fragments.append, on_model_token=model_tick), expected)
                self.assertEqual(positions, [0])
                self.assertEqual(fragments, [expected])
                self.assertTrue(agent.mark_played(expected)["completed"])
                self.assertEqual(agent.messages[-1]["content"], expected)

    def test_verification_lock_and_verified_turns_use_bank_decisions(self):
        proof = {"full_name": "", "date_of_birth": "2000-01-01", "mobile_last4": ""}
        for _ in range(3):
            denial = self.registered.invoke("verify_identity", proof)
        self.assertEqual(denial["code"], "identity_locked")
        agent = Agent(ScriptedModel([ModelReply("Please repeat date_of_birth.")]), self.registered)
        self.assertIn("specialist", agent.respond("My date of birth is December 1988"))
        self.assertEqual(self.registered.invoke("get_balance", {})["code"], "identity_required")

        proof = {"full_name": self.account["display_name"], "date_of_birth": self.account["date_of_birth"],
                 "mobile_last4": self.account["mobile"][-4:]}
        self.assertTrue(self.fallback.invoke("verify_identity", proof)["ok"])
        text = "Your form shows your date of birth in YYYY-MM-DD format."
        agent = Agent(ScriptedModel([ModelReply(text)]), self.fallback)
        self.assertEqual(agent.respond("My date of birth is December 1988"), text)

    def test_anonymous_format_followup_requires_identity_context(self):
        for opening, reply, expected in (
            ("What's your birthday?", "Please use YYYY-MM-DD.", "What’s your date of birth?"),
            ("What's your birthday?", "Please use YYYY-MM-DD for the purchase date.", "Please use YYYY-MM-DD for the purchase date."),
            ("When was the purchase?", "Please use YYYY-MM-DD.", "Please use YYYY-MM-DD."),
        ):
            with self.subTest(opening=opening, reply=reply):
                agent = Agent(ScriptedModel([ModelReply(opening), ModelReply(reply)]), self.registered)
                agent.mark_played(agent.respond("Hello"))
                self.assertEqual(agent.respond("Can you repeat that?", on_token=lambda _: None), expected)
