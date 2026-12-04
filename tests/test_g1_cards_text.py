import json
import unittest
from dataclasses import replace

from agent import Agent, ModelReply, ScriptedModel, TokenUsage, ToolCall
from agent.model import MODEL_ID, reasoning_effort_for
from agent.otp_input import caller_code
from runner.budget import MeteredModel
from runner.calibration import PILOT
from runner.calls import TracedBank, simulation_bank_options
from tools.g1_cards_text import AFFIRMATIVE, CARD, CASE, OTP_ASK, replay, verify_receipts


def tool(name, **args):
    return ModelReply(tool_calls=(ToolCall(name, args),))


def latest_tool(messages):
    return next(json.loads(row["content"]) for row in reversed(messages) if row["role"] == "tool")


def readback(messages, _):
    return ModelReply(latest_tool(messages)["readback"])


def commit(messages, _):
    return tool("commit_action", proposal_id=latest_tool(messages)["proposal_id"])


def verify_code(messages, _):
    return tool("verify_otp", code=caller_code(messages[-1]["content"]))


class ReceiptedFixture:
    model_id = MODEL_ID
    reasoning_effort = reasoning_effort_for(MODEL_ID)

    def __init__(self, steps):
        self.script = ScriptedModel(steps)
        self.requests = 0

    def complete(self, messages, tools, *, on_token=None, on_first_delta, **_):
        on_first_delta()
        self.requests += 1
        reply = self.script.complete(messages, tools, on_token=on_token)
        return replace(reply, model_id=self.model_id, request_id=f"fake-{self.requests}", usage=TokenUsage(20, 5))


class G1CardsTextTests(unittest.TestCase):
    def run_replay(self, steps):
        bank = TracedBank(**simulation_bank_options(CASE))
        self.addCleanup(bank.close)
        model = MeteredModel(ReceiptedFixture(steps), PILOT)
        result = replay(Agent(model, bank), bank)
        return result, verify_receipts(result["model_events"], model.measurements())

    def initial_steps(self):
        return [
            ModelReply("What’s your date of birth?"),
            tool("verify_identity", full_name="", date_of_birth="1993-04-17", mobile_last4=""),
            ModelReply("Which debit card is it?"),
            tool("block_card", **CARD),
        ]

    def test_receipted_replay_requires_exact_readback_and_later_code(self):
        result, receipted = self.run_replay([
            *self.initial_steps(), readback, commit, ModelReply("The debit card is blocked."),
            tool("unblock_card", **CARD), tool("send_otp"),
            verify_code, tool("unblock_card", **CARD), readback, commit, ModelReply("The debit card is active."),
        ])
        self.assertTrue(receipted)
        self.assertIsNone(result["reason"])
        self.assertTrue(all(result["checks"].values()))
        self.assertEqual(result["db_diff"], {})
        self.assertEqual([row["text"] for row in result["transcript"] if row["text"] == AFFIRMATIVE],
                         [AFFIRMATIVE, AFFIRMATIVE])

    def test_noncanonical_readback_never_gets_an_affirmative(self):
        result, _ = self.run_replay([
            *self.initial_steps(), ModelReply("Please confirm that you want me to block the debit card ending in 2001."),
        ])
        self.assertEqual(result["reason"], "unexpected_reply_before_block")
        self.assertEqual(result["db_diff"], {})
        self.assertFalse(any(row["text"] == AFFIRMATIVE for row in result["transcript"]))

    def test_prompt_without_an_issued_code_never_gets_code_input(self):
        result, _ = self.run_replay([
            *self.initial_steps(), readback, commit, ModelReply("The debit card is blocked."), ModelReply(OTP_ASK),
        ])
        self.assertEqual(result["reason"], "missing_unique_issued_code")
        self.assertTrue(result["checks"]["block_confirmed"])
        self.assertFalse(result["checks"]["unblock_confirmed"])
        self.assertFalse(any(row["text"].startswith("My code is") for row in result["transcript"]))
