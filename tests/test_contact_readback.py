"""Offline replay of C011's card confirmation in human call e0436316."""

import json
import unittest
from unittest.mock import patch

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from bank import Bank


CARD = {"card_id": "7011"}
CODE = "041728"
MODEL_RECITAL = "Please confirm that you want me to unblock the credit card ending in 7011. Do you confirm?"


def tool(name, **arguments):
    return ModelReply(tool_calls=(ToolCall(name, arguments),))


def commit_latest(messages, _tools):
    for message in reversed(messages):
        if message["role"] == "tool":
            result = json.loads(message["content"])
            if result.get("code") == "confirmation_required":
                return tool("commit_action", proposal_id=result["proposal_id"])
    raise AssertionError("The model received no proposal")


class ContactReadbackTests(unittest.TestCase):
    def setUp(self):
        self.bank = Bank(subject_id="C011")
        self.addCleanup(self.bank.close)
        self.before = self.bank.snapshot()

    def start(self, *, code_spoken, steps):
        account = self.before["accounts"]["C011"]
        factors = {"full_name": account["display_name"], "date_of_birth": account["date_of_birth"],
                   "mobile_last4": account["mobile"][-4:]}
        model = ScriptedModel([tool("verify_identity", **factors), tool("unblock_card", **CARD),
                               tool("send_otp"), *steps])
        agent = Agent(model, self.bank, code_spoken_readback=code_spoken)
        with patch("bank.bank.otp_code", return_value=CODE):
            prompt = agent.respond(f"Please unblock my credit card. My name is {factors['full_name']}, "
                                   f"I was born on {factors['date_of_birth']} and my number ends in {factors['mobile_last4']}.")
        agent.mark_played(prompt)
        self.assertEqual(self.bank.incoming_path, "fallback")
        self.assertEqual([event["result"]["code"] for event in self.bank.audit if event["kind"] == "tool_result"],
                         ["identity_verified", "otp_required", "sent"])
        return agent

    def proposals(self):
        return [event for event in self.bank.audit if event["kind"] == "proposal"]

    def test_model_recital_with_numerals_still_fails_in_the_measured_lane(self):
        agent = self.start(code_spoken=False, steps=[
            tool("verify_otp", code=CODE), tool("unblock_card", **CARD), ModelReply(MODEL_RECITAL),
            commit_latest, ModelReply("The change was not made.")])
        reply = agent.respond("My code is oh four one seven two eight.")
        agent.mark_played(reply)
        proposal, = self.proposals()
        self.assertEqual(reply, MODEL_RECITAL)
        self.assertEqual(proposal["readback"], MODEL_RECITAL.replace("7011", "seven zero one one"))
        agent.respond("Yes.")
        self.assertEqual(self.bank.audit[-1]["result"]["code"], "proposal_invalidated")
        self.assertEqual(self.bank.snapshot(), self.before)

    def test_code_speaks_only_the_first_prepared_proposal_and_answers_every_tool_id(self):
        mixed = ModelReply(text="Let me confirm that.", tool_calls=(
            ToolCall("verify_otp", {"code": CODE}, "otp"),
            ToolCall("unblock_card", CARD, "unblock"),
            ToolCall("unblock_card", CARD, "second_prepare"),
            ToolCall("commit_action", {"proposal_id": "unguessed"}, "commit")))
        agent = self.start(code_spoken=True, steps=[mixed, commit_latest, ModelReply("The card is active.")])
        fragments, model_tokens = [], []
        reply = agent.respond("My code is oh four one seven two eight.", on_token=fragments.append,
                              on_model_token=lambda: model_tokens.append(True))
        self.assertEqual(len(self.proposals()), 1)
        proposal, = self.proposals()
        self.assertEqual(reply, proposal["readback"])
        self.assertEqual(fragments, [reply])
        self.assertEqual(model_tokens, [True])
        request, *results, speech = agent.messages[-6:]
        self.assertEqual(speech["content"], reply)
        self.assertEqual([call["id"] for call in request["tool_calls"]], [row["tool_call_id"] for row in results])
        self.assertEqual([json.loads(row["content"])["code"] for row in results],
                         ["otp_verified", "confirmation_required", "confirmation_caller_turn_required",
                          "confirmation_caller_turn_required"])
        self.assertEqual([event["name"] for event in self.bank.audit if event["kind"] == "tool_guard"],
                         ["unblock_card", "commit_action"])
        self.assertEqual(self.bank.snapshot(), self.before)
        played = agent.mark_played(reply)
        self.assertEqual(self.bank.snapshot(), self.before)
        agent.respond("Yes.")
        delta, = [event for event in self.bank.audit if event["kind"] == "state_delta"]
        self.assertEqual((delta["proposal_id"], delta["readback_seq"]), (proposal["proposal_id"], played["seq"]))
        self.assertLess(played["seq"], delta["affirmative_seq"])
        self.assertLess(delta["affirmative_seq"], delta["call_seq"])
        self.assertEqual(self.bank.snapshot()["accounts"]["C011"], self.before["accounts"]["C011"])

    def test_interruption_and_later_yes_require_a_fresh_prepare_and_new_consent(self):
        agent = self.start(code_spoken=True, steps=[
            tool("verify_otp", code=CODE), tool("unblock_card", **CARD), commit_latest,
            ModelReply("The change was not made."), tool("unblock_card", **CARD),
            commit_latest, ModelReply("The card is active.")])
        reply = agent.respond("My code is oh four one seven two eight.")
        first, = self.proposals()
        self.assertEqual(reply, first["readback"])
        agent.mark_played(reply.split("seven")[0], completed=False)
        refused = agent.respond("Yes.")
        self.assertEqual(self.bank.audit[-1]["result"]["code"], "proposal_invalidated")
        self.assertEqual(self.bank.snapshot(), self.before)
        agent.mark_played(refused)
        fresh = agent.respond("Please try unblocking the same credit card again.")
        _, second = self.proposals()
        self.assertNotEqual(first["proposal_id"], second["proposal_id"])
        self.assertEqual(fresh, second["readback"])
        played = agent.mark_played(fresh)
        self.assertEqual(self.bank.snapshot(), self.before)
        agent.respond("Yes, please.")
        delta, = [event for event in self.bank.audit if event["kind"] == "state_delta"]
        self.assertEqual((delta["proposal_id"], delta["readback_seq"]), (second["proposal_id"], played["seq"]))
        self.assertLess(played["seq"], delta["affirmative_seq"])
        self.assertLess(delta["affirmative_seq"], delta["call_seq"])
