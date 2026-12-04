"""Replays of public recognition and independent-account controls through v1 and SQLite."""

from itertools import repeat
import json
from pathlib import Path
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.spoken_input import purchase_options
from agent.v1 import Agent
from agent.voice.caller_source import VoiceSourceBank
from bank import Bank, snapshot_delta
from bank.fixtures import fixture


PANEL = Path(__file__).resolve().parents[1] / "docs/evidence/identity-fix-voice-panel"


def archive(family, repetition):
    path = PANEL / f"public-voice-identity-fix-v1-r{repetition}-{family}" / "trace.jsonl"
    trace = [json.loads(line) for line in path.read_bytes().splitlines()]
    return (next(e["events"] for e in trace if e["kind"] == "bank_audit"),
            next(e["events"] for e in trace if e["kind"] == "model_receipts"))


def choose(name, **args):
    return ModelReply(tool_calls=(ToolCall(name, args),))


def events(bank, kind, name):
    return [e for e in bank.audit if e["kind"] == kind and e.get("name") == name]


def replay_turn(agent, event):
    bank = agent.bank
    occurrence = event["source_occurrence"]
    while occurrence and bank._latest_occurrence < occurrence:
        bank.register_voice_occurrence(bank._latest_occurrence + 1)
    with bank.bind_voice_caller(event["input_turn_id"], occurrence):
        return agent.respond(event["text"], trusted=event["trusted"], spoken=event["spoken"])


class NaturalRecordSelectionTests(unittest.TestCase):
    def setup_bank(self, subject, *, voice=True):
        account = fixture()["accounts"][subject]
        bank = (VoiceSourceBank if voice else Bank)(subject_id=subject, caller_number=account["mobile"])
        self.addCleanup(bank.close)
        return bank

    def test_three_archived_hinglish_restatements_identify_a_card_after_an_unbound_fragment(self):
        for repetition in (1, 2, 3):
            with self.subTest(repetition=repetition):
                audit, decisions = archive("hinglish", repetition)
                callers = [e for e in audit if e["kind"] == "caller"]
                repeat_request = callers[-1]
                self.assertFalse(callers[-2]["trusted"])
                self.assertTrue(repeat_request["trusted"])
                self.assertFalse(any(e["kind"] == "proposal" for e in audit))
                choices = {d["caller_seq"]: t["target_args"] for d in decisions for t in d.get("issued_tools", [])
                           if t["name"] == "block_card"}
                bank = self.setup_bank("C029")
                initial = bank.snapshot()
                def decide(messages, tools):
                    if not bank._verified:
                        return choose("verify_identity", full_name="", mobile_last4="", date_of_birth="1991-04-03")
                    if current in callers[-2:]:
                        if current is callers[-2]:
                            self.assertNotIn("block_card", [t["function"]["name"] for t in tools])
                        else:
                            self.assertIn("block_card", [t["function"]["name"] for t in tools])
                        return choose("block_card", **choices[current["seq"]])
                    return ModelReply("Which card do you mean?")
                agent = Agent(ScriptedModel(repeat(decide)), bank)
                for event in audit[:repeat_request["seq"]]:
                    if event["kind"] == "caller":
                        current = event
                        reply = replay_turn(agent, event)
                    elif event["kind"] == "played":
                        # Preserve the original delivery boundary, including the superseded details.
                        agent.record_delivery(event["text"], completed=event["completed"])
                        bank.on_played(event["text"], completed=event["completed"])
                proposal, = [e for e in bank.audit if e["kind"] == "proposal"]
                self.assertEqual(proposal["args"], {"card_id": "CARD-C029-1"})
                self.assertEqual(reply, proposal["readback"])
                self.assertEqual(bank.snapshot(), initial)
                self.assertEqual(len(events(bank, "tool_call", "block_card")), 1)

    def test_three_archived_dispute_amounts_and_reasons_precede_the_first_preparation(self):
        for repetition in (1, 2, 3):
            with self.subTest(repetition=repetition):
                audit, _ = archive("dispute", repetition)
                callers = [e for e in audit if e["kind"] == "caller"]
                amount = next(e for e in callers if e["text"].startswith("The amount on my statement"))
                reason = next(e for e in callers if e["text"] == "The package never arrived.")
                self.assertTrue(amount["trusted"] and reason["trusted"])
                bank = self.setup_bank("C018")
                initial = bank.snapshot()
                def decide(messages, tools):
                    names = {t["function"]["name"] for t in tools}
                    if not bank._verified:
                        self.assertNotIn("raise_dispute", names)
                        return choose("verify_identity", full_name="", mobile_last4="", date_of_birth="1991-09-23")
                    if "raise_dispute" in names:
                        return choose("raise_dispute", transaction_id="TX-C018-5", reason="missing merchandise")
                    if not events(bank, "tool_result", "list_purchases"):
                        return choose("list_purchases")
                    return ModelReply("What happened with that purchase?")
                agent = Agent(ScriptedModel(repeat(decide)), bank)
                for current in callers:
                    if current["seq"] > amount["seq"]:
                        break
                    answer = replay_turn(agent, current)
                    agent.mark_played(answer)
                    if current is reason:
                        self.assertIn("Which purchase", answer)
                    if current is not amount:
                        self.assertFalse(events(bank, "agent_tool_attempt", "raise_dispute"))
                read, = events(bank, "tool_call", "raise_dispute")
                self.assertEqual(read["args"], {"transaction_id": "TX-C018-5", "reason": "The package never arrived"})
                proposal, = [e for e in bank.audit if e["kind"] == "proposal"]
                self.assertEqual(answer, proposal["readback"])
                self.assertEqual(bank.snapshot(), initial)
                # This affirmative is a new controlled follow-up, not an archived grant.
                agent.model = ScriptedModel([choose("commit_action", proposal_id=proposal["proposal_id"])])
                next_occurrence = bank._latest_occurrence + 1
                bank.register_voice_occurrence(next_occurrence)
                with bank.bind_voice_caller(next_occurrence, next_occurrence):
                    receipt = agent.respond("Yes, I confirm.")
                agent.mark_played(receipt)
                delta = snapshot_delta(initial, bank.snapshot())
                self.assertEqual(set(delta), {"disputes"})
                row, = delta["disputes"].values()
                self.assertEqual((row["after"]["transaction_id"], row["after"]["reason"]),
                                 ("TX-C018-5", "The package never arrived"))

    def test_same_merchant_clarifies_before_reason_then_keeps_the_callers_relative_date(self):
        for choice, suffix in (("The earlier one, please.", "1"), ("Baad wala.", "5")):
            with self.subTest(choice=choice):
                bank = self.setup_bank("C006", voice=False)
                agent = Agent(ScriptedModel([choose("raise_dispute", transaction_id="TX-C006-" + suffix,
                                                    reason="damaged item")]), bank)
                question = agent.respond("Please dispute my Saffren Battery Works purchase. My birthday is 20 June 1981.")
                for required in ("Saffron Battery Works", "16 November", "17 November", "Which purchase"):
                    self.assertIn(required, question)
                agent.mark_played(question)
                ask = agent.respond(choice)
                self.assertIn("reason", ask)
                self.assertFalse(events(bank, "agent_tool_attempt", "raise_dispute"))
                agent.mark_played(ask)
                terms = agent.respond("The ceramic lid was chipped.")
                self.assertIn("The ceramic lid was chipped", terms)
                self.assertEqual(events(bank, "tool_call", "raise_dispute")[0]["args"]["transaction_id"], "TX-C006-" + suffix)

    def test_mismatched_amount_dates_and_unplayed_or_unbound_answers_cannot_select_a_charge(self):
        for detail, delivered, trusted in (
                ("The amount is 14,485 rupees and 25 paise.", True, True),
                ("Either November 16 or November 19.", True, True),
                ("The later one.", False, True),
                ("The later one.", True, False),
                ("Please cancel the dispute.", True, True)):
            with self.subTest(detail=detail, delivered=delivered, trusted=trusted):
                bank = self.setup_bank("C006", voice=False)
                def insist(messages, tools):
                    self.assertNotIn("raise_dispute", [t["function"]["name"] for t in tools])
                    return choose("raise_dispute", transaction_id="TX-C006-5", reason="charged twice")
                agent = Agent(ScriptedModel(repeat(insist)), bank)
                question = agent.respond("I want to dispute my Saffron Battery Works purchase because I was charged twice. "
                                         "My birthday is June 20, 1981.")
                agent.mark_played(question if delivered else "", completed=delivered)
                agent.respond(detail, trusted=trusted)
                self.assertFalse(events(bank, "tool_call", "raise_dispute"))
                self.assertFalse(bank.has_pending_proposal)

    def test_paise_select_the_exact_amount_between_same_rupee_amounts_on_other_records(self):
        twins = [{"id": str(i), "merchant": "Fern Nursery", "posted_on": "2026-11-15",
                  "amount_paise": n} for i, n in enumerate((843190, 843119))]
        for phrase in ("8431 rupees and 19 paise", "The amount on my statement was 8,431 and 19 pays"):
            self.assertEqual(purchase_options([phrase], twins), [twins[1]])
        for phrase in ("8,431 rupees and 119 paise", "8431 rupees and 20 paise",
                       "It was 8431.19 rupees or 8431.20 rupees", "roughly 500 rupees",
                       "I'm calling about the purchase for exactly 8431.20 rupees"):
            self.assertEqual(purchase_options([phrase], twins), [])
        self.assertEqual(purchase_options(["roughly 8400 rupees"], twins), twins)

    def test_conflicting_reference_and_requests_to_leave_a_dispute_alone_do_not_prepare(self):
        for request in ("Please dispute TX-C006-1, the purchase on November 17.",
                        "Please don't open a dispute on the Saffron Battery Works purchase on November 17.",
                        "I don't want a dispute on my November 17 Saffron Battery Works purchase.",
                        "I'm not sure if I should dispute my November 17 Saffron Battery Works purchase."):
            with self.subTest(request=request):
                bank = self.setup_bank("C006", voice=False)
                def insist(messages, tools):
                    self.assertNotIn("raise_dispute", [t["function"]["name"] for t in tools])
                    if not bank._verified:
                        return choose("verify_identity", full_name="", mobile_last4="", date_of_birth="1981-06-20")
                    return choose("raise_dispute", transaction_id="TX-C006-1", reason="I was charged twice")
                agent = Agent(ScriptedModel(repeat(insist)), bank)
                agent.respond(request + " I was charged twice. My birthday is June 20, 1981.")
                self.assertFalse(events(bank, "tool_call", "raise_dispute"))
                self.assertFalse(bank.has_pending_proposal)

    def test_a_withdrawal_cannot_reopen_the_preceding_dispute_as_a_reason_amendment(self):
        bank = self.setup_bank("C006", voice=False)
        attempt = choose("raise_dispute", transaction_id="TX-C006-5", reason="the item was damaged")
        def insist(messages, tools):
            self.assertNotIn("raise_dispute", [t["function"]["name"] for t in tools])
            return attempt
        agent = Agent(ScriptedModel([attempt, insist]), bank)
        terms = agent.respond("Please dispute my November 17 Saffron Battery Works purchase because the item "
                              "was damaged. My birthday is June 20, 1981.")
        agent.mark_played(terms)
        agent.respond("Actually, cancel the dispute. The item was damaged.")
        self.assertEqual(len(events(bank, "tool_call", "raise_dispute")), 1)
        self.assertFalse(bank.has_pending_proposal)

    def test_ambiguous_hinglish_card_and_unrelated_or_unbound_digits_never_offer_a_card_change(self):
        for detail, trusted in (("Maybe the one ending in 2016.", True), ("Debit card ending in 2016.", True),
                                ("My phone ends in 2016.", True), ("2016.", False)):
            with self.subTest(detail=detail, trusted=trusted):
                bank = self.setup_bank("C016", voice=False)
                def question(messages, tools):
                    names = {t["function"]["name"] for t in tools}
                    self.assertFalse(names & {"block_card", "unblock_card"})
                    return ModelReply("Which card do you mean?")
                agent = Agent(ScriptedModel(repeat(question)), bank)
                answer = agent.respond("Mera credit card block kar dijiye. My birthday is May 30, 1989.")
                self.assertIn("two zero one six", answer)
                self.assertIn("nine zero one six", answer)
                agent.mark_played(answer)
                agent.respond(detail, trusted=trusted)
                self.assertFalse(events(bank, "tool_call", "block_card"))
                self.assertFalse(bank.has_pending_proposal)


if __name__ == "__main__":
    unittest.main()
