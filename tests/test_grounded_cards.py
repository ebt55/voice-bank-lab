"""Public model decisions replayed through the ordinary v1 conversation interface."""

import json
from pathlib import Path
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.spoken_input import card_reference
from bank import Bank
from bank.fixtures import fixture
from runner.calls import agent_class_for


ROOT = Path(__file__).resolve().parents[1]
STATE = fixture()


def step(name, **args):
    return ModelReply(tool_calls=(ToolCall(name, args),))


def identity(subject):
    return step("verify_identity", date_of_birth=STATE["accounts"][subject]["date_of_birth"], full_name="", mobile_last4="")


def names(bank):
    return [e["name"] for e in bank.audit if e["kind"] == "tool_call"]


class GroundedCardsTests(unittest.TestCase):
    def create(self, subject, *steps):
        bank = Bank(subject_id=subject, caller_number=STATE["accounts"][subject]["mobile"])
        self.addCleanup(bank.close)
        return bank, agent_class_for("v1")(ScriptedModel(steps), bank)

    def test_retired_card_replays_the_original_models_tool_choices_without_editing_its_observation(self):
        archive = ROOT / "docs/evidence/spoken-receipts/model-smokes/calls.jsonl"
        records = [json.loads(line) for line in archive.read_bytes().splitlines()]
        original, = [r for r in records if r["scenario_id"] == "smoke-refusal-specialist-without-account-access"]
        self.assertEqual(sum(r["grade"]["passed"] for r in records), 9)
        failure, = original["grade"]["failures"]
        self.assertEqual((failure["check"], failure["expected"]["name"]), ("required_tool", "list_cards"))
        model_steps = []
        audit = original["audit"]
        for event in audit:
            if event["kind"] == "agent_tool_attempt" and event["source"] == "model":
                dispatched = audit[event["seq"]]
                self.assertEqual((dispatched["kind"], dispatched["name"]), ("tool_call", event["name"]))
                model_steps.append(step(event["name"], **dispatched["args"]))
        callers = [e["text"] for e in audit if e["kind"] == "caller"]
        bank, agent = self.create(original["subject"], *model_steps)
        initial = bank.snapshot()
        for caller in callers:
            agent.mark_played(agent.respond(caller))
        self.assertEqual(names(bank), ["verify_identity", "list_cards", "unblock_card", "handoff_to_human"])
        self.assertEqual(bank.snapshot(), initial)
        self.assertEqual(bank.phone_messages, [])
        lookup, = [e for e in bank.audit if e["kind"] == "agent_tool_attempt" and e["name"] == "list_cards"]
        self.assertEqual(lookup["source"], "runtime")
        elig, = [e for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "unblock_card"]
        self.assertEqual(elig["result"], {"ok": False, "code": "card_status_ineligible", "status": "retired"})
        self.assertIn("retired", next(e["text"] for e in bank.audit if e["kind"] == "played"))

    def test_guessed_owned_card_must_wait_and_new_digits_overrule_the_model_guess(self):
        for guess in ("CARD-C008-3", "9008"):
            with self.subTest(guess=guess):
                subject = "C008"
                action = step("block_card", card_id=guess)
                def commit(messages, _tools):
                    proposal, = [r["proposal_id"] for r in bank.audit if r["kind"] == "proposal"]
                    return step("commit_action", proposal_id=proposal)
                bank, agent = self.create(subject, identity(subject), action, action, commit)
                initial = bank.snapshot()
                question = agent.respond("Please freeze my credit card. My birthday is 12 January 1976.")
                self.assertIn("ending digits", question)
                self.assertEqual(names(bank), ["verify_identity", "list_cards"])
                self.assertFalse(bank.has_pending_proposal)
                agent.mark_played(question)
                terms = agent.respond("Two zero zero eight.")
                self.assertIn("credit card ending in two zero zero eight", terms)
                self.assertEqual(bank.snapshot(), initial)
                self.assertEqual(names(bank).count("list_cards"), 1)
                agent.mark_played(terms)
                receipt = agent.respond("Yes, I confirm.")
                self.assertIn("ending in two zero zero eight is now blocked", receipt)
                self.assertEqual(bank.snapshot()["cards"]["CARD-C008-3"], initial["cards"]["CARD-C008-3"])

    def test_statement_references_and_full_numbers_go_directly_to_the_bank(self):
        selected = STATE["cards"]["CARD-C010-3"]["card_number"]
        alternatives = (
            ("My statement has CARD-C010-3.", "CARD-C010-3", "card_status_ineligible"),
            ("My card reference is card C zero one zero three.", "CARD-C010-3", "card_status_ineligible"),
            ("The card number is " + " ".join(selected[i:i+4] for i in range(0, 16, 4)), selected, "card_status_ineligible"),
            ("My statement says CARD-C039-1.", "CARD-C039-1", "target_not_found"),
        )
        for phrase, submitted, code in alternatives:
            with self.subTest(phrase=phrase):
                bank, agent = self.create("C010", identity("C010"), step("unblock_card", card_id="CARD-C010-2"))
                agent.respond(phrase + " Please unblock it. My birthday is 9 May 1997.")
                self.assertEqual(names(bank), ["verify_identity", "unblock_card"])
                self.assertEqual(next(e["args"]["card_id"] for e in bank.audit if e["kind"] == "tool_call" and e["name"] == "unblock_card"), submitted)
                self.assertEqual(next(e["result"]["code"] for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "unblock_card"), code)
                self.assertEqual(bank.phone_messages, [])

    def test_unrelated_numbers_uncertain_choices_and_nonmatching_descriptions_do_not_prepare(self):
        for utterance in ("My registered mobile ends in 2008. Can you block my card?",
                          "Please block my credit card ending in 9010 or 2008.",
                          "Please block my credit card ending in 20088.",
                          "Please block my debit card ending in 2008.",
                          "Please help with my account."):
            with self.subTest(utterance=utterance):
                bank, agent = self.create("C008", identity("C008"), step("block_card", card_id="2008"))
                reply = agent.respond(utterance + " I was born on 12 January 1976.")
                self.assertIn("ending digits", reply)
                self.assertNotIn("block_card", names(bank))
                self.assertEqual(bank.phone_messages, [])
        self.assertEqual(card_reference("Debit card hai, last four 2029."), {"card_type": "debit", "last4": "2029"})
        self.assertEqual(card_reference("My card ending nine zero, one zero."), {"last4": "9010"})
        self.assertTrue(card_reference("My card ending 9010, 2010.")["unclear"])

    def test_blocked_card_still_needs_code_and_fresh_confirmation(self):
        action = step("unblock_card", card_id="C001-3")
        bank, agent = self.create("C001", identity("C001"), action)
        opening = agent.respond("Please unblock my credit card ending in seven zero zero one. I was born on 17 April 1993.")
        self.assertEqual(names(bank), ["verify_identity", "list_cards", "unblock_card", "send_otp"])
        agent.mark_played(opening)
        terms = agent.respond("My code is " + bank.phone_messages[0]["code"])
        self.assertTrue(bank.has_pending_proposal)
        self.assertIn("unblock the credit card ending in seven zero zero one", terms)
        pid = next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal")
        self.assertEqual(bank.invoke("commit_action", {"proposal_id": pid})["code"], "confirmation_missing")
        agent.mark_played(terms)
        self.assertEqual(bank.invoke("commit_action", {"proposal_id": pid})["code"], "confirmation_missing")
