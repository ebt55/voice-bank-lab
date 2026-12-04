"""Ordinary v1 caller turns, including uncertain inputs and model-selected wrong records."""

import json
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.identity_evidence import fallback_readings
from agent.spoken_input import installment_term, registered_birthday, stated_contact_values
from agent.v1 import Agent
from bank import Bank, snapshot_delta
from bank.fixtures import fixture


def choose(name, **args):
    return ModelReply(tool_calls=(ToolCall(name, args),))


def verify():
    return choose("verify_identity", full_name="", mobile_last4="", date_of_birth="")


def commit(messages, _tools):
    offers = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    latest = next(o for o in reversed(offers) if o["code"] == "confirmation_required")
    return choose("commit_action", proposal_id=latest["proposal_id"])


def speak(agent, words, **options):
    answer = agent.respond(words, **options)
    agent.mark_played(answer)
    return answer


def calls(bank, name):
    return [e["args"] for e in bank.audit if e["kind"] == "tool_call" and e["name"] == name]


class DomainInputRepairTests(unittest.TestCase):
    def agent(self, subject, steps, *, registered=True):
        number = fixture()["accounts"][subject]["mobile"] if registered else None
        bank = Bank(subject_id=subject, caller_number=number)
        self.addCleanup(bank.close)
        return Agent(ScriptedModel(steps), bank)

    def test_email_symbols_are_preserved_through_an_otp_exact_readback_and_one_sqlite_change(self):
        for spoken, written in (
                ("alice hyphen smith at example dot com", "alice-smith@example.com"),
                ("lee under score blue at example dot net", "lee_blue@example.net"),
                ("maya underscore digit one at example dot org", "maya_1@example.org"),
                ("maya underscore the word one at example dot org", "maya_one@example.org"),
                ("sam plus work dot inbox at example dot com", "sam+work.inbox@example.com")):
            with self.subTest(spoken=spoken):
                proposed = {"email": written, "mobile": ""}
                agent = self.agent("C001", [verify(), choose("update_contact", **proposed), commit])
                before = agent.bank.snapshot()
                prompt = speak(agent, "My birthday is 17 April 1993. Please change my email to " + spoken + ".")
                self.assertIn("six-digit code", prompt)
                self.assertEqual(calls(agent.bank, "update_contact"), [proposed])
                terms = speak(agent, "My code is " + agent.bank.phone_messages[-1]["code"] + ".")
                offer, = [e for e in agent.bank.audit if e["kind"] == "proposal"]
                self.assertEqual((terms, offer["args"]), (offer["readback"], proposed))
                self.assertEqual(agent.bank.snapshot(), before)
                speak(agent, "Yes, I confirm.")
                old = before["accounts"]["C001"]
                self.assertEqual(snapshot_delta(before, agent.bank.snapshot()),
                                 {"accounts": {"C001": {"before": old, "after": {**old, "email": written}}}})

    def test_partial_ambiguous_conflicting_and_untrusted_addresses_cannot_issue_a_code(self):
        for phrase, guess, trusted in (
                ("alice underscore one at example dot com", "one@example.com", True),
                ("alice dash smith at example dot com", "smith@example.com", True),
                ("alice slash smith at example dot com", "smith@example.com", True),
                ("alice@@example.com", "alice@example.com", True),
                ("alice at example dot com dot", "alice@example.com", True),
                ("alice@example.com, dot net", "alice@example.com", True),
                ("alice@example.com and bob@example.org", "alice@example.com", True),
                ("alice hyphen smith at example dot com", "alice-smith@example.com", False)):
            with self.subTest(phrase=phrase, trusted=trusted):
                agent = self.agent("C001", [verify(), ModelReply("How can I help?"),
                                            choose("update_contact", email=guess, mobile="")])
                speak(agent, "My birthday is 17 April 1993.")
                self.assertIn("?", speak(agent, "Please change my email to " + phrase + ".", trusted=trusted))
                self.assertFalse(calls(agent.bank, "update_contact"))
                self.assertEqual(agent.bank.phone_messages, [])
        partial = stated_contact_values("Please change my email to a@b@example.com and my mobile to +910000001234.")
        self.assertFalse(any(partial.values()))

    def test_bad_contact_correction_cannot_reuse_the_old_code(self):
        original = {"email": "alice@example.com", "mobile": ""}
        agent = self.agent("C001", [verify(), choose("update_contact", **original),
                                    choose("update_contact", email="smith@example.com", mobile=""),
                                    choose("verify_otp", code="111111")])
        speak(agent, "My birthday is 17 April 1993. Please change my email to alice@example.com.")
        code = agent.bank.phone_messages[0]["code"]
        speak(agent, "Actually, change my email to alice slash smith at example dot com.")
        speak(agent, "My code is " + code)
        self.assertFalse(agent.bank.has_pending_proposal)
        self.assertFalse(any(e["kind"] == "state_delta" for e in agent.bank.audit))

    def test_independent_birthday_and_email_clauses_verify_only_the_spoken_identity(self):
        target = {"email": "new@example.com", "mobile": ""}
        agent = self.agent("C001", [verify(), choose("update_contact", **target)])
        prompt = speak(agent, "My birthday is 17 April 1993. Change my email to new@example.com.")
        self.assertIn("six-digit code", prompt)
        self.assertEqual(calls(agent.bank, "verify_identity"), [{"full_name": "", "mobile_last4": "", "date_of_birth": "1993-04-17"}])
        for bad in ("If my birthday is 17 April 1993. Please change my email to x@example.org.",
                    "My birthday is 17 April 1993 or 3 May 1993.",
                    "My birthday is 17 April 1993. Actually, it was May 3.",
                    "My birthday is 17 April 1993. That was just an example.",
                    "My friend's birthday is 17 April 1993. My address is new@example.com."):
            self.assertIsNone(registered_birthday(bad))

    def test_fallback_pleasantries_and_titles_cannot_consume_a_verification_attempt(self):
        agent = self.agent("C004", [ModelReply("What is your full name?"), verify(), verify(), verify(), ModelReply("How can I help?")],
                           registered=False)
        speak(agent, "My birthday is August 15, 1978. My registered phone ends in 1582.")
        for words in ("I'm fine, thanks.", "Dr."):
            self.assertIn("name", speak(agent, words))
            self.assertFalse(calls(agent.bank, "verify_identity"))
        speak(agent, "My name is Dr. Reena Arjun Sen.")
        self.assertEqual(calls(agent.bank, "verify_identity")[0]["full_name"], "Reena Arjun Sen")
        self.assertTrue(agent.bank._verified)
        for words in ("Good morning.", "Thank you.", "I'm doing quite well.", "I am okay.", "I'm Dr.", "Mr."):
            self.assertFalse(fallback_readings(words, "What is your full name?").get("full_name"))
        self.assertEqual(fallback_readings("Dr. Priya Nair", "What is your full name?")["full_name"], "Priya Nair")

    def test_term_after_date_price_and_statement_id_remains_grounded(self):
        for words, months in (("Convert TX-C018-1 to 12 months", 12),
                              ("Convert my Skyloom Appliances purchase on November 12 to 6 months", 6),
                              ("Convert my Skyloom Appliances purchase for INR 14,635.24 to six months", 6)):
            with self.subTest(words=words):
                action = choose("convert_to_emi", transaction_id="TX-C018-1", term_months=months)
                agent = self.agent("C018", [verify(), action, action])
                terms = speak(agent, words + ". My birthday is 23 September 1991.")
                self.assertIn(f"{months}-month EMI", terms)
                self.assertEqual(calls(agent.bank, "convert_to_emi"), [{"transaction_id": "TX-C018-1", "term_months": months}])
        for words in ("Can I choose 3 to 6 months?", "Six or twelve months.", "6 months or 12 months."):
            self.assertIsNone(installment_term([words]))

    def test_two_open_plans_need_a_grounded_selection_then_canonical_payment_consent(self):
        for reply, row in (("The older one, please.", "EMI-C008-2"), ("The 6-month plan.", "EMI-C008-1")):
            with self.subTest(reply=reply):
                agent = self.agent("C008", [choose("foreclose_emi", emi_id=row), commit])
                bank = agent.bank
                before = bank.snapshot()
                question = speak(agent, "Please pay off my installment plan. My birthday is 12 January 1976.")
                self.assertIn("Which installment plan", question)
                self.assertIn("15 September", question)
                self.assertTrue(calls(bank, "list_emi_plans"))
                self.assertFalse(any(e["kind"] == "agent_tool_attempt" and e["name"] == "foreclose_emi" for e in bank.audit))
                terms = speak(agent, reply)
                self.assertEqual(calls(bank, "foreclose_emi"), [{"emi_id": row}])
                self.assertIn("available balance", terms)
                self.assertEqual(bank.snapshot(), before)
                speak(agent, "Yes, I confirm.")
                changes = snapshot_delta(before, bank.snapshot())
                self.assertEqual(set(changes), {"accounts", "emis"})
                self.assertEqual(set(changes["emis"]), {row})
                self.assertEqual(before["accounts"]["C008"]["available_balance_paise"] -
                                 bank.snapshot()["accounts"]["C008"]["available_balance_paise"], before["emis"][row]["remaining_paise"])

    def test_model_cannot_choose_wrong_foreclosure_on_unknown_conflicting_untrusted_or_unheard_details(self):
        for words, heard, trusted in (
                ("The earlier one.", False, True), ("15 September.", True, False),
                ("The Elm Paperworks plan on 15 September.", True, True), ("The 12-month plan on 3 October.", True, True),
                ("My reference is EMI-C008-1 for the purchase on 15 September.", True, True),
                ("Please stop. I need my balance.", True, True), ("Not the plan on 15 September.", True, True)):
            with self.subTest(words=words):
                agent = self.agent("C008", [choose("foreclose_emi", emi_id="EMI-C008-2")])
                q = agent.respond("Please pay off my installment plan. My birthday is 12 January 1976.")
                agent.mark_played(q if heard else "", completed=heard)
                agent.respond(words, trusted=trusted)
                self.assertFalse(calls(agent.bank, "foreclose_emi"))
                self.assertFalse(agent.bank.has_pending_proposal)
        agent = self.agent("C001", [verify(), choose("foreclose_emi", emi_id="EMI-C001-1")])
        speak(agent, "Please help me with my account. My birthday is 17 April 1993.")
        self.assertFalse(calls(agent.bank, "foreclose_emi"))

    def test_cancelled_subscription_is_a_reason_and_cancel_the_dispute_still_withdraws(self):
        target = {"transaction_id": "TX-C018-1", "reason": "a charge after cancellation"}
        agent = self.agent("C018", [choose("raise_dispute", **target), choose("raise_dispute", **target)])
        q = speak(agent, "Please dispute the November 12 Skyloom Appliances purchase. My birthday is 23 September 1991.")
        self.assertIn("reason", q)
        terms = speak(agent, "I cancelled the subscription last month.")
        self.assertIn("I cancelled the subscription last month", terms)
        speak(agent, "Actually, cancel the dispute. I cancelled the subscription last month.")
        self.assertFalse(agent.bank.has_pending_proposal)
        self.assertEqual(len(calls(agent.bank, "raise_dispute")), 1)
        self.assertFalse(any(e["kind"] == "state_delta" for e in agent.bank.audit))
