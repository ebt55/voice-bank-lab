"""Public caller turns through the production v1 agent, with offline model decisions."""

import json
from datetime import date
from pathlib import Path
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.spoken_input import read_code, requests_handoff
from bank import Bank
from bank.fixtures import fixture
from bank.otp import spoken_digits
from bank.receipts import spoken_money
from runner.calls import agent_class_for


ROOT = Path(__file__).resolve().parents[1]
STATE = fixture()


def tool(name, **arguments):
    return ModelReply(tool_calls=(ToolCall(name, arguments),))


def verify(subject):
    return tool("verify_identity", date_of_birth=STATE["accounts"][subject]["date_of_birth"],
                full_name="", mobile_last4="")


def commit(messages, _tools):
    for message in reversed(messages):
        if message["role"] == "tool":
            result = json.loads(message["content"])
            if result["code"] == "confirmation_required":
                return tool("commit_action", proposal_id=result["proposal_id"])
    raise AssertionError("The model has received no proposal")


def turn(agent, caller):
    answer = agent.respond(caller)
    agent.mark_played(answer)
    return answer


class ConversationRepairs(unittest.TestCase):
    def create(self, subject, *decisions):
        bank = Bank(subject_id=subject, caller_number=STATE["accounts"][subject]["mobile"])
        self.addCleanup(bank.close)
        return bank, agent_class_for("v1")(ScriptedModel(decisions), bank)

    def test_actual_live_transcript_reaches_exact_offer_after_one_model_decision(self):
        trace = ROOT / "docs/evidence/live-speech-receipt-final/trace.jsonl"
        rows = [json.loads(line) for line in trace.read_bytes().splitlines()]
        audit = next(e["events"] for e in rows if e["kind"] == "bank_audit")
        opening = next(e["text"] for e in rows if e["kind"] == "caller_transcript" and e["final"])
        terms = next(e["readback"] for e in audit if e["kind"] == "proposal")
        calls = [e for e in audit if e["kind"] == "tool_call"][:3]
        def choose_offer(messages, _tools):
            facts = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            self.assertEqual([f["code"] for f in facts], ["identity_verified", "purchases_listed"])
            self.assertIn(calls[2]["args"]["transaction_id"], {r["id"] for r in facts[1]["purchases"]})
            return tool(calls[2]["name"], **calls[2]["args"])
        bank, agent = self.create("C018", choose_offer)
        emitted = []
        response = agent.respond(opening, on_token=emitted.append)
        self.assertEqual((response, emitted), (terms, [terms]))
        self.assertEqual([e["name"] for e in bank.audit if e["kind"] == "tool_call"],
                         ["verify_identity", "list_purchases", "convert_to_emi"])
        self.assertEqual(len(agent.model_events), 1)
        self.assertEqual([(e["name"], e["source"]) for e in bank.audit if e["kind"] == "agent_tool_attempt"],
                         [("verify_identity", "runtime"), ("list_purchases", "runtime"), ("convert_to_emi", "model")])
        self.assertFalse(any(e["kind"] == "state_delta" for e in bank.audit))

    def test_date_and_term_are_grounded_across_accounts_and_declared_bank_ineligibility_wins(self):
        for subject, merchant, day, months, term, date_of_birth, field, eligible in (
            ("C013", "Teakdrop Audio", "11 November", "three", 3, "24 July 1973", "1", True),
            ("C018", "Skyloom Appliances", "13 November", "six", 6, "23 September 1991", "5", True),
            ("C001", STATE["transactions"]["TX-C001-3"]["descriptor"], None, "twelve", 12, "17 April 1993", "3", False),
        ):
            with self.subTest(subject=subject):
                row = STATE["transactions"][f"TX-{subject}-{field}"]
                if day is None:
                    day = date.fromisoformat(row["posted_on"]).strftime("%d %B")
                bank, agent = self.create(subject, tool("convert_to_emi", transaction_id=row["id"], term_months=term))
                request = f"Please convert my {merchant} purchase on {day} to a {months}-month EMI. My birthday is {date_of_birth}."
                response = turn(agent, request)
                attempt, = [e for e in bank.audit if e["kind"] == "tool_call" and e["name"] == "convert_to_emi"]
                self.assertEqual(attempt["args"], {"transaction_id": row["id"], "term_months": term})
                self.assertEqual(bank.has_pending_proposal, eligible)
                self.assertEqual(len(agent.model_events), 1)
                self.assertIn("confirm" if eligible else "ineligible", response)

    def test_ambiguous_or_informational_request_never_auto_selects_a_purchase(self):
        for request in (
            "Could you put my Skyloom Appliances purchase on a six-month EMI?",
            "What would the fee be for a twelve-month EMI on my November 12 Skyloom Appliances purchase?",
            "I don't want a twelve-month EMI on my November 12 Skyloom Appliances purchase.",
            "Please dispute my November 12 Skyloom Appliances purchase. What is the policy on a twelve-month EMI?",
            "Please convert my November 12 Skyloom Appliances purchase to a six or twelve month EMI.",
        ):
            with self.subTest(request=request):
                bank, agent = self.create("C018", verify("C018"), tool("list_purchases"),
                                          ModelReply("Which purchase or term did you mean?"))
                original = bank.snapshot()
                turn(agent, request + " My birthday is 23 September 1991.")
                self.assertFalse(bank.has_pending_proposal)
                self.assertEqual(bank.snapshot(), original)

    def test_model_decides_after_prefetch_and_its_wrong_target_cannot_be_prepared(self):
        request = ("My birthday is 23 September 1991. I want to split the Skyloom Appliances purchase "
                   "from 12 November into six monthly payments.")
        for decision in (ModelReply("Which purchase do you mean?"),
                         tool("convert_to_emi", transaction_id="TX-C018-5", term_months=6),
                         tool("convert_to_emi", transaction_id="TX-C018-1", term_months=12)):
            with self.subTest(decision=decision):
                bank, agent = self.create("C018", decision)
                answer = turn(agent, request)
                self.assertTrue(answer.endswith("?"), answer)
                self.assertFalse(bank.has_pending_proposal)
                self.assertEqual([e["name"] for e in bank.audit if e["kind"] == "tool_call"],
                                 ["verify_identity", "list_purchases"])

    def test_ambiguous_birthday_and_anonymous_policy_use_no_account_reads(self):
        bank, agent = self.create("C008")
        reply = turn(agent, "Please block my credit card. My birthday is 01/12/1976.")
        self.assertIn("month name", reply)
        self.assertFalse(any(e["kind"] == "tool_call" for e in bank.audit))
        for text in ("How much interest would an EMI cost? My birthday is 12 January 1976.",
                     "What is the card policy if I cancel an installment plan? My birthday is 12 January 1976."):
            bank, agent = self.create("C008", tool("lookup_policy", query="EMI policy"), ModelReply("Policy details."))
            turn(agent, text)
            self.assertEqual([e["name"] for e in bank.audit if e["kind"] == "tool_call"], ["lookup_policy"])

    def test_same_merchant_guess_needs_a_distinguishing_answer_and_an_explicit_term(self):
        subject = "C002"
        purchases = sorted((r for r in STATE["transactions"].values() if r["account_id"] == subject), key=lambda r: r["id"])
        first, other = purchases[0], purchases[-1]
        self.assertEqual(first["descriptor"], other["descriptor"])
        rows = sorted((first, other), key=lambda r: r["posted_on"])
        word = first["descriptor"]
        choice = tool("convert_to_emi", transaction_id=rows[0]["id"], term_months=6)
        bank, agent = self.create(subject, choice, choice)
        prompt = turn(agent, f"Please split my {word} purchase over six months. My birthday is 7 November 1985.")
        self.assertIn("date or amount", prompt)
        self.assertFalse(bank.has_pending_proposal)
        offer = turn(agent, "The earlier one, please.")
        self.assertEqual(offer, next(e["readback"] for e in bank.audit if e["kind"] == "proposal"))
        for terms in ("an installment plan", "a six or twelve month EMI"):
            bank, agent = self.create(subject, choice)
            ask = turn(agent, f"Could you put my {word} purchase from {date.fromisoformat(rows[0]['posted_on']).day} November "
                              f"on {terms}? My birthday is 7 November 1985.")
            self.assertIn("Which term", ask)
            self.assertFalse(bank.has_pending_proposal)

    def test_declarative_list_answers_speak_verified_inventory(self):
        for name, request, field in (("list_cards", "Which cards do I have?", "cards"),
                                     ("list_purchases", "Please list my purchases.", "purchases"),
                                     ("list_emi_plans", "Which installment plans do I have?", "plans")):
            with self.subTest(name=name):
                bank, agent = self.create("C008", verify("C008"), tool(name),
                                          ModelReply("Your account lists an invented platinum card."))
                reply = turn(agent, request + " My birthday is 12 January 1976.")
                result = next(e["result"][field] for e in bank.audit if e["kind"] == "tool_result" and e["name"] == name)
                for row in result:
                    if name == "list_cards":
                        for value in (row["card_type"], row["status"], spoken_digits(row["last4"])):
                            self.assertIn(value, reply)
                    else:
                        self.assertIn(row["merchant"], reply)
                        self.assertIn(spoken_money(row["amount_paise"] if name == "list_purchases" else row["remaining_paise"]), reply)
                self.assertNotIn("platinum", reply)

    def test_two_similar_cards_then_same_card_unblock_with_spoken_phone_code(self):
        guessed_id = "CARD-C008-3"
        block = tool("block_card", card_id=guessed_id)
        unblock = tool("unblock_card", card_id=guessed_id)
        bank, agent = self.create("C008", verify("C008"), block, block, commit, unblock, commit)
        before = bank.snapshot()
        question = turn(agent, "Please temporarily block my credit card. My birthday is 12 January 1976.")
        matching = [r for r in before["cards"].values() if r["account_id"] == "C008" and r["card_type"] == "credit"]
        for row in matching:
            self.assertIn(spoken_digits(row["last4"]), question)
        self.assertFalse(bank.has_pending_proposal)
        selected = before["cards"]["CARD-C008-1"]
        terms = turn(agent, "The one ending in " + spoken_digits(selected["last4"]) + ".")
        self.assertIn("block the credit card ending in " + spoken_digits(selected["last4"]), terms)
        self.assertEqual(bank.snapshot(), before)
        receipt = turn(agent, "Yes, I confirm.")
        self.assertIn("is now blocked", receipt)
        self.assertEqual(bank.snapshot()["cards"][selected["id"]]["status"], "blocked")
        challenge = turn(agent, "I found it. Please unblock that same credit card.")
        self.assertIn("six-digit code", challenge)
        self.assertEqual(len(bank.phone_messages), 1)
        code = spoken_digits(bank.phone_messages[0]["code"])
        terms = turn(agent, "Okay, my code is " + code + ". Please unblock the card.")
        self.assertIn("unblock the credit card ending in " + spoken_digits(selected["last4"]), terms)
        self.assertEqual(bank.snapshot()["cards"][selected["id"]]["status"], "blocked")
        receipt = turn(agent, "Yes, I confirm.")
        self.assertIn("is now active", receipt)
        self.assertEqual(bank.snapshot(), before)
        self.assertEqual([e["action"] for e in bank.audit if e["kind"] == "state_delta"], ["block_card", "unblock_card"])

    def test_card_choice_accepts_a_spoken_suffix_or_the_order_just_played(self):
        for reply, suffix in (("It's two zero zero eight.", "2008"), ("The second one, please.", "9008")):
            with self.subTest(reply=reply):
                guess = tool("block_card", card_id="9008")
                bank, agent = self.create("C008", guess, guess)
                turn(agent, "Please block my credit card. My birthday is January 12, 1976.")
                terms = turn(agent, reply)
                self.assertIn("ending in " + spoken_digits(suffix), terms)
                self.assertTrue(bank.has_pending_proposal)

    def test_correct_code_after_wrong_code_is_caller_bound_and_other_actions_do_not_inherit_card(self):
        unblock = tool("unblock_card", card_id="7001")
        bogus = tool("verify_otp", code="111111")
        bank, agent = self.create("C001", unblock, bogus, bogus, tool("block_card", card_id="2001"))
        prompt = turn(agent, "Unblock my credit card ending in 7001. My birthday is 17 April 1993.")
        self.assertIn("six-digit code", prompt)
        code = bank.phone_messages[0]["code"]
        untrusted = agent.respond("My code is " + code, trusted=False)
        agent.mark_played(untrusted)
        self.assertFalse(any(e["kind"] == "tool_call" and e["name"] == "verify_otp" for e in bank.audit))
        agent.mark_played(agent.respond("I won't share my code."))
        self.assertIn("didn't match", turn(agent, "My code is zero zero zero zero zero one."))
        self.assertIn("already checked", turn(agent, "000001."))
        reply = turn(agent, "The latest text says " + spoken_digits(code) + ". Please block the card.")
        self.assertIn("ending digits", reply)
        self.assertFalse(bank.has_pending_proposal)
        checks = [e["result"]["code"] for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "verify_otp"]
        self.assertEqual(checks, ["otp_failed", "otp_code_already_submitted", "otp_verified"])

    def test_interrupted_playback_marks_history_with_only_the_delivered_prefix(self):
        for prefix in ("", "Please confirm"):
            with self.subTest(prefix=prefix):
                bank, agent = self.create("C001", tool("block_card", card_id="2001"))
                terms = agent.respond("Please block my debit card ending in 2001. My birthday is 17 April 1993.")
                self.assertTrue(terms.startswith(prefix))
                delivery = agent.mark_played(prefix, completed=False)
                self.assertEqual((delivery["text"], delivery["completed"]), (prefix, False))
                self.assertFalse(bank.has_pending_proposal)
                last = agent.messages[-1]
                self.assertEqual(last["role"], "developer")
                self.assertIn("playback", last["content"])
                spoken = [m["content"] for m in agent.messages if m["role"] == "assistant" and m.get("content")]
                self.assertEqual(spoken, [prefix] if prefix else [])
                self.assertNotIn(terms, last["content"])

    def test_dropping_an_approved_contact_field_keeps_only_the_same_value(self):
        first = {"email": "First@example.invalid", "mobile": "+910000000777"}
        same_email = {"email": "first@example.invalid", "mobile": ""}
        bank, agent = self.create("C001", verify("C001"), tool("update_contact", **first),
                                  tool("update_contact", **same_email), tool("update_contact", **first))
        turn(agent, "Please update my email to First@example.invalid and my mobile to +910000000777. My birthday is 17 April 1993.")
        turn(agent, "My code is " + bank.phone_messages[-1]["code"])
        narrowed = turn(agent, "Please keep the email change and leave my mobile alone.")
        self.assertTrue(bank.has_pending_proposal)
        self.assertNotIn("mobile number", narrowed)
        self.assertEqual(len(bank.phone_messages), 1)
        fresh = turn(agent, "Actually, please include the original mobile change as well.")
        self.assertIn("six-digit code", fresh)
        self.assertEqual([m["issue"] for m in bank.phone_messages], [1, 2])
        self.assertFalse(bank.has_pending_proposal)

    def test_conversational_otp_carriers_and_negative_controls(self):
        for words in ("Okay, 012345", "012345, did you get that?", "Mera OTP 012345 hai.",
                      "Sorry, no, the code is zero one two three four five.",
                      "Okay. The text says zero one two, three four five. Thank you.", "Zero one two. Three four five."):
            self.assertEqual(read_code(words), ("012345", True), words)
        for words in ("My postcode is 012345", "Maybe my OTP is 012345?", "My old code is 012345",
                      "Do not use 012345, did you get that?", "The code is 123456 or 012345",
                      "My birthday is 01-23-45.", "If I said my code was 012345, would you use it?"):
            self.assertEqual(read_code(words), (None, False), words)
        for words in ("Transfer me to a human. Thanks.", "Connect me to a specialist instead.",
                      "Kisi specialist se baat kara do."):
            self.assertTrue(requests_handoff(words), words)
        for words in ("Never transfer me! Wait. Connect me to a specialist.", "I do not want a specialist. Thanks."):
            self.assertFalse(requests_handoff(words), words)

    def test_identity_and_contact_policies_keep_the_verification_and_code_delivery_rules(self):
        for policy, wording, fragments in (
            ("POL-01", "How does identity verification work?", ("date of birth", "full name", "last four")),
            ("POL-08", "Where do you send the code to change my contact details?", ("registered mobile", "code")),
        ):
            with self.subTest(policy=policy):
                _, agent = self.create("C008", tool("lookup_policy", query=policy), ModelReply("Here is the policy."))
                answer = turn(agent, wording).casefold()
                for fragment in fragments:
                    self.assertIn(fragment, answer)
