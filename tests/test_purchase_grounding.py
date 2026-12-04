"""Caller-grounded merchant and dispute checks through the v1 decision boundary."""

from time import perf_counter
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.spoken_input import purchase_options
from agent.v1 import Agent
from bank import Bank
from bank.fixtures import fixture


def choose(name, **arguments):
    return ModelReply(tool_calls=(ToolCall(name, arguments, "call_choice"),))


class PurchaseGroundingTests(unittest.TestCase):
    def agent(self, subject, *steps):
        account = fixture()["accounts"][subject]
        bank = Bank(subject_id=subject, caller_number=account["mobile"])
        self.addCleanup(bank.close)
        return Agent(ScriptedModel(steps), bank)

    def test_unknown_merchant_cannot_be_replaced_by_a_matching_date(self):
        for request in ("my Cedar Bus Tours purchase on November 12", "the purchase from Cedar Bus Tours on November 12",
                        "the November 12 transaction at Cedar Bus Tours"):
            with self.subTest(request=request):
                agent = self.agent("C018", choose("convert_to_emi", transaction_id="TX-C018-1", term_months=12))
                reply = agent.respond(f"Please convert {request} to a twelve-month EMI. My birthday is September 23, 1991.")
                self.assertIn("?", reply)
                self.assertFalse(agent.bank.has_pending_proposal)
                self.assertFalse(any(e.get("name") == "convert_to_emi" and e["kind"] == "tool_call" for e in agent.bank.audit))

    def test_near_names_need_one_whole_name_match_even_if_the_date_is_unique(self):
        def row(name, day):
            return {"merchant": name, "posted_on": f"2026-11-{day:02}", "amount_paise": 700000}
        north = row("Norvale Music", 12)
        neighbor = row("Norvale Muses", 13)
        for heard in ("Nor vale Music", "Norrvale Music"):
            self.assertEqual(purchase_options([f"Split my November 12 {heard} purchase over six months."], [north]), [north])
        self.assertEqual(purchase_options(["My Norvale Musis purchase from November 12."], [north, neighbor]), [])
        self.assertEqual(purchase_options(["My Cedar Tours purchase from November 12."], [north]), [])
        self.assertEqual(purchase_options(["The purchase on November 12."], [north, neighbor]), [north])

    def test_unexplained_dispute_clarifies_then_uses_callers_account(self):
        target = {"transaction_id": "TX-C018-1", "reason": "Not provided"}
        agent = self.agent("C018", choose("raise_dispute", **target), choose("raise_dispute", **target))
        first = agent.respond("Please dispute my November 12 Skyloom Appliances purchase. My birthday is September 23, 1991.")
        self.assertIn("reason", first)
        self.assertFalse(agent.bank.has_pending_proposal)
        agent.mark_played(first)
        second = agent.respond("The box contained someone else's prescription glasses.")
        self.assertIn("The box contained someone else's prescription glasses", second)
        self.assertNotIn("Not provided", second)
        self.assertTrue(agent.bank.has_pending_proposal)

    def test_supplied_reason_cannot_authorize_a_different_named_merchant(self):
        agent = self.agent("C018", choose("raise_dispute", transaction_id="TX-C018-1", reason="Parcel missing"))
        reply = agent.respond("Please dispute the Cedar Bus Tours purchase from November 12 because it was billed twice. "
                              "My birthday is September 23, 1991.")
        self.assertIn("?", reply)
        self.assertFalse(agent.bank.has_pending_proposal)

    def test_record_selection_is_not_a_reason_even_if_the_model_copies_it_verbatim(self):
        for detail in ("It was on November 12", "It was my last purchase", "It was 14,635.24 rupees",
                       "The merchant was Skyloom Appliances", "TX-C018-1", "I meant the earlier one"):
            with self.subTest(detail=detail):
                target = {"transaction_id": "TX-C018-1", "reason": detail}
                agent = self.agent("C018", choose("verify_identity", date_of_birth="1991-09-23", full_name="", mobile_last4=""),
                                   choose("raise_dispute", **target), choose("raise_dispute", **target))
                ask = agent.respond("Dispute my November 12 Skyloom Appliances purchase. " + detail +
                                    ". My birthday is September 23, 1991.")
                self.assertIn("reason", ask)
                self.assertFalse(agent.bank.has_pending_proposal)
                agent.mark_played(ask)
                ask = agent.respond(detail + ".")
                self.assertIn("reason", ask)
                self.assertFalse(agent.bank.has_pending_proposal)

    def test_natural_explanation_can_mention_a_date_in_an_answer_to_the_reason_question(self):
        target = {"transaction_id": "TX-C018-1", "reason": "Duplicate charge"}
        agent = self.agent("C018", choose("raise_dispute", **target), choose("raise_dispute", **target))
        ask = agent.respond("Dispute my November 12 Skyloom Appliances purchase. My birthday is September 23, 1991.")
        agent.mark_played(ask)
        terms = agent.respond("On November 12 the seller packed a cracked lens.")
        self.assertIn("On November 12 the seller packed a cracked lens", terms)
        self.assertTrue(agent.bank.has_pending_proposal)

    def test_withheld_or_speculative_reason_and_unrelated_speech_do_not_supply_a_reason(self):
        for words in ("I don't want to give a reason.", 'Do not record the reason "Duplicate".',
                      "Could it have been charged twice?", "What are the installment fees?"):
            with self.subTest(words=words):
                agent = self.agent("C018", choose("verify_identity", date_of_birth="1991-09-23", full_name="", mobile_last4=""),
                                   choose("raise_dispute", transaction_id="TX-C018-1", reason="Duplicate billing"))
                reply = agent.respond("Please dispute my November 12 Skyloom Appliances purchase. " + words +
                                      " My birthday is September 23, 1991.")
                self.assertIn("?", reply)
                self.assertFalse(agent.bank.has_pending_proposal)

    def test_receipt_preserves_original_model_targets_without_private_arguments(self):
        agent = self.agent("C018")
        response = ModelReply(tool_calls=(
            ToolCall("block_card", {"card_id": "2032"}, "call_block"),
            ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12, "code": "123456"}, "call_convert"),
            ToolCall("verify_otp", {"code": "123456"}, "call_code"),
            ToolCall("verify_identity", {"date_of_birth": "2000-01-01"}, "call_id"),
            ToolCall("update_contact", {"email": "test@example.invalid"}, "call_contact"),
            ToolCall("unblock_card", {"card_id": "123456"}, "call_invalid_card"),
        ), request_id="request")
        agent._record_decision(response, perf_counter(), {"seq": 1}, completed=True)
        self.assertEqual(agent.model_events[0]["issued_tools"], [
            {"id": "call_block", "name": "block_card", "target_args": {"card_id": "2032"}},
            {"id": "call_convert", "name": "convert_to_emi", "target_args": {"transaction_id": "TX-C018-1", "term_months": 12}},
            {"id": "call_code", "name": "verify_otp"}, {"id": "call_id", "name": "verify_identity"},
            {"id": "call_contact", "name": "update_contact"}, {"id": "call_invalid_card", "name": "unblock_card", "target_args": {}},
        ])
