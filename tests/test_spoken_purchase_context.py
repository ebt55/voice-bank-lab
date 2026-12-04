"""The model receives caller observations and the full catalog, and selects the bank tool itself."""

import json
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.spoken_input import caller_installment_details, partial_birthday
from agent.v1 import Agent
from bank import Bank
from bank.fixtures import fixture


def call(name, **arguments):
    return ModelReply(tool_calls=(ToolCall(name, arguments, "call_chosen"),))


class SpokenPurchaseContextTests(unittest.TestCase):
    def setup_agent(self, subject, *steps, registered=True):
        number = fixture()["accounts"][subject]["mobile"] if registered else None
        bank = Bank(subject_id=subject, caller_number=number)
        self.addCleanup(bank.close)
        return Agent(ScriptedModel(steps), bank)

    def test_different_heard_names_unknown_shop_and_ties_all_get_unfiltered_catalogs(self):
        for subject, heard, selection, birthday, target, term, passes in (
            ("C018", "Skylarm Appliances", "on November 12", "September 23, 1991", "TX-C018-1", 12, True),
            ("C006", "Saffren Battery Works", "on November 17", "June 20, 1981", "TX-C006-5", 6, True),
            ("C006", "Cedar Bus Tours", "on November 17", "June 20, 1981", "TX-C006-5", 6, False),
            ("C006", "Saffren Battery Works", "", "June 20, 1981", "TX-C006-5", 6, False),
        ):
            with self.subTest(subject=subject, heard=heard, selection=selection):
                def choose(messages, _tools):
                    catalog = [json.loads(m["content"]) for m in messages if m["role"] == "tool"][-1]["purchases"]
                    all_ids = {r["id"] for r in fixture()["transactions"].values() if r["account_id"] == subject}
                    self.assertEqual({r["id"] for r in catalog}, all_ids)
                    extra = messages[-1]
                    self.assertEqual(extra["role"], "developer")
                    self.assertIn("across every listed purchase", extra["content"])
                    self.assertNotIn(subject, extra["content"])
                    self.assertNotIn(birthday, extra["content"])
                    fields = json.loads(extra["content"].split(": ", 1)[1].split("}.", 1)[0] + "}")
                    expected = {"merchant_as_heard": heard.casefold(), "term_months": term}
                    if selection:
                        expected["purchase_date_as_heard"] = selection.removeprefix("on ").casefold()
                    self.assertEqual(fields, expected)
                    return call("convert_to_emi", transaction_id=target, term_months=term)
                agent = self.setup_agent(subject, choose)
                agent.respond(f"Please split my {heard} purchase {selection} into {term} monthly payments. My birthday is {birthday}.")
                self.assertEqual(agent.bank.has_pending_proposal, passes)
                self.assertFalse(any(e["kind"] == "state_delta" for e in agent.bank.audit))
                attempt, = [e for e in agent.bank.audit if e.get("name") == "convert_to_emi" and e["kind"] == "agent_tool_attempt"]
                self.assertEqual(attempt["source"], "model")

    def test_the_model_can_still_ask_or_choose_an_inconsistent_target(self):
        opening = "Please split my Saffren Battery Works purchase from November 17 into six monthly payments. My birthday is June 20, 1981."
        for decision in [ModelReply("Which purchase?"), call("convert_to_emi", transaction_id="TX-C006-1", term_months=6)]:
            agent = self.setup_agent("C006", decision)
            self.assertIn("?", agent.respond(opening))
            self.assertFalse(agent.bank.has_pending_proposal)

    def test_neither_fragmented_dob_nor_account_facts_supply_missing_purchase_fields(self):
        for private in ("My birthday is. November 12, 1991.", "I was born on November. Twelfth. Nineteen ninety one.",
                        "My date of birth is 11/12/1991 and my mobile ends in 9032."):
            details = caller_installment_details(["Please split my Amber Books purchase into six monthly payments. " + private])
            self.assertEqual(details, {"merchant_as_heard":"amber books", "term_months":6})
        details = caller_installment_details(["My birthday is June 20, 1981. Please split my Amber Books purchase "
                                             "for 8,100.25 rupees into six monthly payments."])
        self.assertEqual(details, {"merchant_as_heard":"amber books", "amount_rupees":"8100.25", "term_months":6})
        for phrase in ("Hold off on", "I'm only comparing", "Don't set up", "What does it cost for"):
            self.assertIsNone(caller_installment_details([phrase + " a six-month EMI on my November 12 Amber Books purchase."]))

    def test_missing_month_stops_before_identification_and_can_be_filled_only_after_the_delivered_question(self):
        for words in ("twenty third nineteen ninety one", "twenty. third, um, nineteen-ninety one"):
            with self.subTest(words=words):
                agent = self.setup_agent("C018", call("convert_to_emi", transaction_id="TX-C018-1", term_months=12))
                ask = agent.respond("I want a twelve month installment plan on my November 12 Skylarm appliances "
                                    "purchase, and my birthday is " + words + ".")
                self.assertIn("month", ask)
                original = next(e for e in agent.bank.audit if e["kind"] == "caller")
                self.assertFalse(agent.model_events)
                self.assertFalse(any(e["kind"] == "tool_call" for e in agent.bank.audit))
                agent.mark_played(ask)
                offer = agent.respond("September.")
                self.assertIn("12-month EMI", offer)
                verify, = [e for e in agent.bank.audit if e["kind"] == "tool_call" and e["name"] == "verify_identity"]
                self.assertEqual(verify["args"]["date_of_birth"], "1991-09-23")
                facts, = [e for e in agent.bank.audit if e["kind"] == "caller_purchase_details"]
                self.assertEqual(facts["context_caller_seqs"], [original["seq"]])

    def test_unplayed_question_untrusted_reply_and_separate_purchase_date_never_supply_birth_month(self):
        attempted = call("verify_identity", date_of_birth="1991-11-23", full_name="", mobile_last4="")
        for played, trusted in ((False, True), (True, False)):
            agent = self.setup_agent("C018", attempted)
            ask = agent.respond("My birthday is 23rd, 1991. November 12 was the purchase at Skylarm Appliances.")
            self.assertIn("month", ask)
            agent.mark_played(ask if played else "", completed=played)
            self.assertIn("birth", agent.respond("November.", trusted=trusted))
            self.assertFalse(any(e["kind"] == "tool_call" for e in agent.bank.audit))
        self.assertEqual(partial_birthday("My birthday is February 1990. My purchase was on 24 November.")[0],
                         {"month":2, "year":1990, "day":None})
