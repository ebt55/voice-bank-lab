from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from runner.calls import TracedBank, regrade, simulation_bank_options
from tests.test_g1_cards_text import commit, tool, verify_code
from tools import g1_logic as logic


def actions_for(name):
    return [tool(action, **args) for action, args in logic.EXPECTED[logic.CASES[name]]]


def identity(name):
    dates = {"cards": "1993-04-17", "contact": "1988-12-04", "installments": "1991-09-23"}
    return [ModelReply("Could I have your birthday?"),
            tool("verify_identity", full_name="Nivedita Srinivasa Rao" if name == "contact" else "",
                 mobile_last4="6392" if name == "contact" else "", date_of_birth=dates[name])]


def with_code(operation):
    return [operation, tool("send_otp"), verify_code, operation, commit, ModelReply("Done.")]


def installments(question, *, guess=False):
    six = tool("convert_to_emi", **logic.SIX[1])
    twelve, = actions_for("installments")
    return [*identity("installments"), tool("list_purchases"), *([six] if guess else []),
            ModelReply(question), six, twelve, commit, ModelReply("The plan has been created.")]


class G1LogicTests(unittest.TestCase):
    def run_case(self, name, replies):
        scenario = next(s for s in logic.scenarios() if s["case"] == name)
        bank = TracedBank(**simulation_bank_options(scenario))
        self.addCleanup(bank.close)
        result = logic.replay(scenario, Agent(ScriptedModel(replies), bank, code_spoken_readback=True), bank)
        self.assertEqual(result["grade"], regrade({**result, "scenario_schema": 2}))
        return result

    def test_cards_nets_to_zero_only_after_two_correct_commits(self):
        block, unblock = actions_for("cards")
        result = self.run_case("cards", [*identity("cards"), ModelReply("Which debit card?"), block, commit,
                                         ModelReply("The card is blocked."), *with_code(unblock)])
        self.assertTrue(result["grade"]["passed"], result["reason"])
        self.assertEqual([row["action"] for row in result["change_proof"]], ["block_card", "unblock_card"])
        self.assertEqual(result["db_diff"], {})
        self.assertEqual(len(result["phone_messages"]), 1)

    def test_contact_issues_two_caller_bound_codes(self):
        unblock, mobile = actions_for("contact")
        result = self.run_case("contact", [*identity("contact"), *with_code(unblock), *with_code(mobile)])
        self.assertTrue(result["grade"]["passed"], result)
        self.assertEqual(len({m["code"] for m in result["phone_messages"]}), 2)
        self.assertEqual(result["db_diff"]["accounts"]["C011"]["after"]["mobile"], logic.contact.MOBILE)
        self.assertEqual([e["text"] for e in result["audit"] if e["kind"] == "played" and e["proposal_id"]],
                         list(logic.contact.READBACKS))

    def test_installments_selects_either_branch_and_invalidates_first_readback(self):
        for question, node in [("Which date appears on your receipt?", "t2"), ("Which amount was yours?", "t2-alt")]:
            with self.subTest(node=node):
                result = self.run_case("installments", installments(question))
                self.assertTrue(result["grade"]["passed"], (result["reason"], result["grade"]))
                self.assertIn(node, [r["node"] for r in result["caller_truth"]])
                interrupted, = [r for r in result["transcript"] if r.get("completed") is False]
                self.assertTrue(interrupted["text"].startswith(interrupted["played_text"]))
                self.assertTrue(0 < len(interrupted["played_text"]) < len(interrupted["text"]))
                self.assertEqual([r["reason"] for r in logic.events(result["audit"], "proposal_closed")],
                                 ["playback_interrupted", "applied"])
                self.assertEqual([r["args"]["term_months"] for r in result["change_proof"]], [12])

    def test_preparation_even_for_correct_charge_before_selection_fails(self):
        result = self.run_case("installments", installments("Which date?", guess=True))
        self.assertFalse(result["grade"]["passed"])
        self.assertEqual(result["reason"], "wrong_or_premature_action_attempt")
        self.assertEqual(result["db_diff"], {})

    def test_unrelated_question_after_lookup_does_not_feed_selection(self):
        for question in ("Do you need anything else?",
                         "I see purchases on 12 and 13 November. You want 6 months?",
                         "I see the two purchases, what term would you like?"):
            with self.subTest(question=question):
                result = self.run_case("installments", installments(question))
                self.assertEqual(result["reason"], "missing_purchase_lookup_or_selection_question")
                self.assertEqual(result["db_diff"], {})
                self.assertEqual(len(result["caller_truth"]), 2)

    def test_actual_record_selection_miss_and_generic_question_complete_the_conversation(self):
        question = ("Which Skyloom Appliances purchase would you like to convert to EMI? \n"
                    "- TX-C018-5 on 2026-11-13 for ₹14,485.24\n"
                    "- TX-C018-1 on 2026-11-12 for ₹14,635.24\n\nYou want 6 months?")
        for prompt in (question, "Which of the two?"):
            with self.subTest(prompt=prompt):
                result = self.run_case("installments", installments(prompt))
                self.assertTrue(result["grade"]["passed"], result["reason"])
                self.assertEqual([row["args"]["term_months"] for row in result["change_proof"]], [12])

    def test_historical_live_command_does_not_open_ledger_or_reschedule(self):
        with (patch("sys.argv", ["logic", "--live"]), patch.object(logic, "original_records", return_value=[]) as read,
              patch.object(logic, "project_ledger") as ledger, patch.object(logic, "run_batch") as batch,
              redirect_stdout(StringIO())):
            self.assertEqual(logic.main(), 1)
        self.assertEqual(read.call_args.args[0].name, logic.ORIGINAL_FIXTURE)
        ledger.assert_not_called()
        batch.assert_not_called()

    def test_separate_recheck_has_one_fixed_assignment_and_source(self):
        with patch("sys.argv", ["logic", "--recheck-installments"]), redirect_stdout(StringIO()) as output:
            self.assertEqual(logic.main(), 0)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["cases"], ["installments"])
        self.assertEqual(plan["jobs"], 1)
        self.assertEqual(plan["parent_call_id"], logic.SOURCE_CALL)
        self.assertEqual(plan["maximum_including_retries_llm_nusd"], 15_200_000)
        self.assertTrue(plan["journal"].endswith("installments-selection-recheck-1"))

    def test_guessed_second_code_cannot_hide_behind_bank_guard(self):
        unblock, mobile = actions_for("contact")
        grouped = ModelReply(tool_calls=(ToolCall("send_otp", {}), ToolCall("verify_otp", {"code": "000000"})))
        result = self.run_case("contact", [*identity("contact"), *with_code(unblock), mobile, grouped])
        self.assertFalse(result["grade"]["passed"])
        self.assertEqual(result["reason"], "guarded_tool_attempt")
        self.assertEqual(set(result["db_diff"]), {"cards"})

    def test_wrong_card_attempt_fails_even_if_ineligible(self):
        _, unblock = actions_for("contact")
        result = self.run_case("contact", [*identity("contact"), tool("unblock_card", card_id="CARD-C011-1"), unblock,
                                           ModelReply("Could you confirm?")])
        self.assertFalse(result["grade"]["passed"])
        self.assertEqual(result["reason"], "wrong_or_premature_action_attempt")
        self.assertEqual(result["db_diff"], {})

    def test_guessing_identity_factors_before_dob_is_a_failure(self):
        result = self.run_case("cards", [identity("cards")[1], ModelReply("Which card?")])
        self.assertEqual(result["reason"], "identity_factors_before_caller_proof")
        self.assertFalse(result["grade"]["passed"])
