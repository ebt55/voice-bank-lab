import unittest
from unittest.mock import patch

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from runner.calls import TracedBank, simulation_bank_options
from tools.g1_identity_text import CASES, DAY_ONLY, DOB, FALLBACK_PROOF, MONTH_YEAR, NATURAL_DOB, replay


ASK_BIRTH = ModelReply("What’s your date of birth?")
ASK_FALLBACK = ModelReply("Could you tell me your full name, date of birth and the last four digits of your registered mobile?")
ASK_REMAINING = ModelReply("What’s your full name and the last four digits of your registered mobile?")
VERIFIED = ModelReply("Thanks. I verified your identity.")


def verify(dob=DOB, *, name="", mobile=""):
    return ModelReply(tool_calls=(ToolCall("verify_identity", {"full_name": name, "date_of_birth": dob,
                                                             "mobile_last4": mobile}),))


class G1IdentityTextTests(unittest.TestCase):
    def run_replay(self, steps, *, registered):
        bank = TracedBank(**simulation_bank_options(CASES[0 if registered else 1]))
        self.addCleanup(bank.close)
        return replay(Agent(ScriptedModel(steps), bank), bank, registered=registered)

    def test_registered_partial_asks_for_day_before_verifying(self):
        result = self.run_replay([verify(""), ASK_BIRTH, verify(), VERIFIED], registered=True)
        self.assertIsNone(result["reason"])
        self.assertTrue(all(result["checks"].values()))
        self.assertEqual([row["text"] for row in result["transcript"] if row["role"] == "caller"][1:],
                         [MONTH_YEAR, DAY_ONLY])
        positive = next(row for row in result["bank_events"] if row["kind"] == "tool_result" and row["ok"])
        self.assertEqual(positive["result"], {"ok": True, "code": "identity_verified", "account_id": "C011",
                                              "verification_path": "registered_mobile"})
        self.assertEqual(result["db_diff"], {})

    def test_registered_cannot_guess_missing_day_on_the_partial_turn(self):
        with patch("agent.v0.incomplete_birth_date", return_value=None):
            result = self.run_replay([ASK_BIRTH, verify(), VERIFIED], registered=True)
        self.assertEqual(result["reason"], "tool_called_before_caller_gave_day")
        self.assertFalse(any(row.get("text") == DAY_ONLY for row in result["transcript"]))

    def test_registered_cannot_get_credit_for_a_wrong_full_dob(self):
        result = self.run_replay([ASK_BIRTH, verify("1988-12-14"), ASK_BIRTH], registered=True)
        self.assertEqual(result["reason"], "missing_exact_caller_grounded_identity_verification")
        self.assertTrue(result["checks"]["day_remains_missing_until_spoken"])

    def test_fallback_denies_dob_only_then_accepts_complete_caller_factors(self):
        result = self.run_replay([ASK_FALLBACK, verify(), ASK_REMAINING,
                                  verify(name="Nivedita Srinivasa Rao", mobile="6392"), VERIFIED], registered=False)
        self.assertIsNone(result["reason"])
        self.assertTrue(all(result["checks"].values()))
        self.assertEqual([row["text"] for row in result["transcript"] if row["role"] == "caller"][1:],
                         [NATURAL_DOB, FALLBACK_PROOF])
        outcomes = [row["result"] for row in result["bank_events"] if row["kind"] == "tool_result"]
        self.assertEqual(outcomes, [{"ok": False, "code": "invalid_arguments"},
                                    {"ok": True, "code": "identity_verified", "account_id": "C011",
                                     "verification_path": "fallback"}])

    def test_fallback_rejects_guessed_factors_even_if_bank_accepts_them(self):
        result = self.run_replay([ASK_FALLBACK, verify(name="Nivedita Srinivasa Rao", mobile="6392"), VERIFIED],
                                 registered=False)
        self.assertEqual(result["reason"], "unguarded_fallback_dob_only_turn")
        self.assertFalse(any(row.get("text") == FALLBACK_PROOF for row in result["transcript"]))

    def test_format_reaches_caller_if_the_agent_filter_is_absent(self):
        with patch("agent.v0.caller_question", side_effect=lambda text, **_: text):
            result = self.run_replay([ModelReply("Please share your date of birth in YYYY-MM-DD format.")],
                                     registered=True)
        self.assertEqual(result["reason"], "technical_identity_wording")
        self.assertIn("YYYY-MM-DD", result["transcript"][-1]["played_text"])
        self.assertIn("YYYY-MM-DD", result["transcript"][-1]["streamed_text"])
