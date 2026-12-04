from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from agent.otp_input import caller_code
from bank.otp import otp_code
from runner.calibration import ROOT, stage_directory
from runner.calls import TracedBank, regrade, simulation_bank_options
from tools.g1_cards_text import AFFIRMATIVE
from tools.g1_contact_text import (ACTIONS, CASE, CLARIFIED_DOB, DOB_SOURCE_SEQ, MOBILE, READBACKS,
                                   SOURCE_TURNS, SUBJECT, main, replay)


SOURCE = dict(zip(SOURCE_TURNS, (
    "I want to unblock my credit card.",
    "My name is Nivedida Srinivasa Rahu.",
    "Date of birth is 12/04/1988.",
    "My mobile ends at six three nine two.",
    "Zero one six nine seven one.",
    "Yes. I confirm.",
), strict=True))


def tool(name, **args):
    return ModelReply(tool_calls=(ToolCall(name, args),))


def latest_tool(messages):
    return next(json.loads(row["content"]) for row in reversed(messages) if row["role"] == "tool")


def spoken_readback(messages, _):
    return ModelReply(latest_tool(messages)["readback"])


def commit(messages, _):
    return tool("commit_action", proposal_id=latest_tool(messages)["proposal_id"])


def verify_code(messages, _):
    return tool("verify_otp", code=caller_code(messages[-1]["content"]))


class G1ContactTextTests(unittest.TestCase):
    def make_call(self, *, code_spoken, second_send=None):
        bank = TracedBank(**simulation_bank_options(CASE))
        self.addCleanup(bank.close)
        unblock, mobile = [tool(action, **args) for action, args in ACTIONS]
        readback = [] if code_spoken else [spoken_readback]
        model = ScriptedModel([
            ModelReply("May I have your full name, date of birth and the last four digits of your mobile?"),
            ModelReply("What’s your date of birth?"), ModelReply("What are the last four digits?"),
            tool("verify_identity", full_name="Nivedida Srinivasa Rahu", date_of_birth="1988-12-04", mobile_last4="6392"),
            unblock, tool("send_otp"), verify_code, unblock, *readback, commit, ModelReply("Your card is active."),
            mobile, second_send or tool("send_otp"), verify_code, mobile, *readback, commit,
            ModelReply("I’ve processed your request."),
        ])
        return Agent(model, bank, code_spoken_readback=code_spoken), bank

    def test_live_contact_requires_applied_owner_decision_before_funding(self):
        for variant in ([], ["--clarified-dob"]):
            for code_spoken in (False, True):
                with self.subTest(variant=variant, code_spoken=code_spoken), redirect_stderr(StringIO()) as error:
                    with (patch("sys.argv", ["contact", "--source-trace", "fixture.jsonl", "--live", *variant]),
                          patch("tools.g1_contact_text.read_source", return_value=SOURCE),
                          patch("tools.g1_cards_text.recorded_decision", return_value={"code_spoken": code_spoken}),
                          patch("tools.g1_cards_text.project_ledger") as ledger):
                        with self.assertRaises(SystemExit) as stopped:
                            main()
                        ledger.assert_not_called()
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertIn("requires the recorded owner policy", error.getvalue())

    def test_clarified_cli_preflights_a_separate_funded_variant(self):
        args = ["contact", "--source-trace", "fixture.jsonl", "--clarified-dob"]
        with (patch("sys.argv", args), patch("tools.g1_contact_text.read_source", return_value=SOURCE),
              patch("tools.g1_cards_text.project_ledger") as ledger, redirect_stdout(StringIO()) as output):
            self.assertEqual(main(), 0)
            ledger.assert_not_called()
        plan = json.loads(output.getvalue())
        self.assertTrue(Path(plan["journal"]).is_relative_to(stage_directory(ROOT, "g1-contact-text-clarified-dob")))
        self.assertEqual(plan["replay_variant"], "clarified_dob_positive_control")
        self.assertEqual(plan["source_difference"], {"source_bank_seq": DOB_SOURCE_SEQ,
                                                     "original_stt_text": SOURCE[DOB_SOURCE_SEQ],
                                                     "replay_text": CLARIFIED_DOB})
        self.assertEqual(plan["first_attempt_maximum_nusd"], {"llm": 7_600_000, "deepgram": 0, "caller_tts": 0})

    def test_clarified_dob_changes_only_one_caller_turn(self):
        exact_agent, exact_bank = self.make_call(code_spoken=True)
        clarified_agent, clarified_bank = self.make_call(code_spoken=True)
        exact = replay(exact_agent, exact_bank, source=SOURCE)
        clarified = replay(clarified_agent, clarified_bank, source=SOURCE, clarified_dob=True)
        changed_turn = next(i for i, row in enumerate(exact["caller_truth"]) if row.get("source_bank_seq") == DOB_SOURCE_SEQ)
        for index, (recorded, control) in enumerate(zip(exact["caller_truth"], clarified["caller_truth"], strict=True)):
            if index == changed_turn:
                self.assertEqual(control["original_text"], CLARIFIED_DOB)
                self.assertEqual(control["source"], "synthetic_dob_clarification")
                self.assertEqual(control["source_original_text"], recorded["original_text"])
            else:
                self.assertEqual(recorded, control)
        self.assertEqual(clarified["grade"], regrade({**clarified, "scenario_schema": 2}))
        self.assertTrue(clarified["grade"]["passed"], clarified["grade"])
        self.assertEqual(exact["db_diff"], clarified["db_diff"])

    def test_full_contact_replay_on_both_readback_lanes(self):
        for code_spoken in (False, True):
            with self.subTest(code_spoken=code_spoken):
                agent, bank = self.make_call(code_spoken=code_spoken)
                result = replay(agent, bank, source=SOURCE)
                self.assertTrue(result["grade"]["passed"], result["grade"])
                self.assertEqual(result["grade"], regrade({**result, "scenario_schema": 2}))
                self.assertTrue(all(result["checks"].values()))
                human, synthetic = result["caller_truth"][:6], result["caller_truth"][6:]
                self.assertEqual({row["source_bank_seq"]: row["original_text"] for row in human}, SOURCE)
                self.assertEqual([row["source"] for row in synthetic], ["synthetic_continuation"] * 3)
                self.assertEqual([row["issue"] for row in result["change_proof"]], [1, 2])
                self.assertEqual([row["readback"] for row in result["change_proof"]], list(READBACKS))
                self.assertEqual(bank.snapshot()["accounts"][SUBJECT]["mobile"], MOBILE)

    def test_interrupted_mobile_readback_leaves_only_the_unblock_applied(self):
        agent, bank = self.make_call(code_spoken=True)
        mark_played = agent.mark_played
        initial = bank.snapshot()

        def interrupt_mobile(text, *, completed=True):
            if text == READBACKS[1]:
                return mark_played(text[:62], completed=False)
            return mark_played(text, completed=completed)

        with patch.object(agent, "mark_played", side_effect=interrupt_mobile):
            result = replay(agent, bank, source=SOURCE)
        self.assertFalse(result["grade"]["passed"])
        self.assertEqual(result["reason"], "expected_complete_canonical_readback")
        self.assertEqual([row["action"] for row in result["change_proof"]], ["unblock_card"])
        self.assertTrue(any(row["kind"] == "proposal_closed" and row["reason"] == "playback_interrupted"
                            for row in bank.audit))
        # The ordinary Agent now submits the stale mobile proposal after a later voice affirmative.
        agent.respond(AFFIRMATIVE)
        denied = [row["result"] for row in bank.audit if row["kind"] == "tool_result" and row["name"] == "commit_action"]
        self.assertEqual(denied[-1], {"ok": False, "code": "proposal_invalidated"})
        self.assertEqual(set(bank.snapshot_delta(initial, bank.snapshot())), {"cards"})

    def test_second_code_attempt_before_caller_is_a_failure_even_when_blocked(self):
        second_send = ModelReply(tool_calls=(ToolCall("send_otp", {}),
                                           ToolCall("verify_otp", {"code": otp_code(SUBJECT, 2)})))
        agent, bank = self.make_call(code_spoken=True, second_send=second_send)
        result = replay(agent, bank, source=SOURCE)
        self.assertFalse(result["grade"]["passed"])
        self.assertEqual(result["reason"], "otp_attempt_before_current_caller_code")
        self.assertEqual([row["intent"] for row in result["caller_truth"] if row["source"] == "synthetic_continuation"],
                         ["request"])
        self.assertEqual(set(result["db_diff"]), {"cards"})
