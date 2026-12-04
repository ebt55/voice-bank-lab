"""One-case pilot qualification with temporary ledgers and synthetic provider receipts."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent.model import ModelReply, TokenUsage, ToolCall, reasoning_effort_for
from runner.budget import Ledger
from tools import card_selection_recheck as recheck


class RetiredCardProvider:
    count = 0

    def __init__(self, *, api_key, model_id):
        self.model_id = model_id
        self.reasoning_effort = reasoning_effort_for(model_id)

    def complete(self, messages, tools, *, on_first_delta, **kwargs):
        type(self).count += 1
        on_first_delta()
        call = (ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1997-05-09", "mobile_last4": ""})
                if messages[-1]["role"] == "user" else ToolCall("unblock_card", {"card_id": "9010"}))
        return ModelReply(tool_calls=(call,), model_id=self.model_id, request_id=f"local-fixture-{self.count}",
                          usage=TokenUsage(10, 8))


class OneCardRecheckTests(unittest.TestCase):
    def test_preview_keeps_the_original_ten_and_opens_no_ledger(self):
        with patch.object(recheck, "shared_ledger", side_effect=AssertionError("Unfunded dry run")), \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(recheck.main([]), 0)
        plan = json.loads(out.getvalue())
        self.assertEqual((plan["assignments"], plan["max_attempts"], plan["maximum_nusd_including_retries"],
                          plan["speech_nusd"]), (1, 1, 7_600_000, 0))
        self.assertNotEqual(plan["candidate_sha256"], plan["parent_sha256"])

    def test_completion_can_be_reprinted_without_another_model_request_or_charge(self):
        case, config, bound = recheck.plan()
        with TemporaryDirectory() as tmp, patch("runner.calls.OpenAIChatModel", RetiredCardProvider):
            ledger = Ledger(Path(tmp) / "ledger", calibration=True)
            RetiredCardProvider.count = 0
            first = recheck.run(case, config, bound, ledger, "test-fixture")
            self.assertEqual(RetiredCardProvider.count, 1)
            replay = recheck.run(case, config, bound, ledger, "test-fixture")
            self.assertEqual(first, replay)
            self.assertEqual(RetiredCardProvider.count, 1)
            self.assertTrue(first["grade"])
            self.assertEqual(first["charge_state"], "settled")
            self.assertEqual(first["observed_bank_calls"], ["verify_identity", "list_cards", "unblock_card", "handoff_to_human"])

    def test_process_loss_retains_unknown_liability_and_cannot_start_a_second_attempt(self):
        case, config, bound = recheck.plan()
        with TemporaryDirectory() as tmp, patch.object(recheck, "text_call", side_effect=OSError("fixture interrupted")) as adapter:
            ledger = Ledger(Path(tmp) / "ledger", calibration=True)
            with self.assertRaises(OSError):
                recheck.run(case, config, bound, ledger, "test-fixture")
            with self.assertRaisesRegex(ValueError, "already reserved"):
                recheck.run(case, config, bound, ledger, "test-fixture")
            self.assertEqual(adapter.call_count, 1)
            exposure, = ledger.exposure()
            self.assertEqual((exposure["scope"], exposure["state"], exposure["llm_nusd"]),
                             ("calibration", "reserved", bound.llm))
