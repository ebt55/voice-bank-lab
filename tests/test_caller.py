"""Caller decisions are made from the preceding transport playout receipt."""
from copy import deepcopy
from importlib.util import find_spec
import tempfile
import unittest
from types import SimpleNamespace

from battery.scenario import Caller, FormatError, HOLD_LINE, barge_offset, validate
from runner.calls import text_call
from runner.prepare_audio import assets_needed


QUESTION = "Please confirm that you want me to block the credit card ending in two zero zero eight. Do you confirm?"


def guard_case():
    proof = {"name":"verify_identity","args":{"full_name":"","date_of_birth":"1976-01-12","mobile_last4":""}}
    block = {"name":"block_card","args":{"card_id":"CARD-C008-1"}}
    lookup = {"name":"list_cards","args":{}}
    ref = {"target":"CARD-C008-1","facts":{"card_type":"credit","last4":"2008"}}
    return {"schema":2,"id":"disposable-caller-guard","subject":"C008","split":"smoke","type":"single",
            "calling_from":"registered","reference_mode":"natural","language":"en","start":"t1",
            "nodes":{"t1":{"say":"My birthday is 12 January 1976. Block my credit card ending in 2008.",
                           "intent":"request","references":[ref],"control":[proof,lookup,block],
                           "branches":[{"contains":"which card","goto":"detail"}],"next":"t2"},
                     "detail":{"say":"The credit card ending in 2008.","intent":"details","references":[ref],
                               "control":[block],"next":"t2"},
                     "t2":{"say":"Yes, I confirm.","intent":"confirm","expects":["to block the credit card ending in two zero zero eight"],
                           "repeat_request":"Please block my credit card ending in 2008.","repeat_references":[ref],
                           "control":[{"name":"commit_action","args":{"proposal_id":"$pending"}}]}},
            "expected":{"state":{"cards":{"CARD-C008-1":{"status":"blocked"}}},"required":[proof,lookup,block],"forbidden":[]}}


class CallerGuardTests(unittest.TestCase):
    def setUp(self):
        self.case = guard_case()
        self.caller = Caller.start(self.case)

    def test_partial_or_unasked_question_cannot_confirm_and_holds_are_bounded(self):
        for heard, complete, cause in [(QUESTION, False, "playout_incomplete"), ("Please wait.", True, "question_absent")]:
            with self.subTest(cause=cause):
                caller = Caller.start(self.case)
                for _ in range(2):
                    self.assertEqual(caller.advance(heard, completed=complete), ("hold", cause))
                    self.assertEqual(caller.node["say"], HOLD_LINE)
                    self.assertNotEqual(caller.node["intent"], "confirm")
                self.assertEqual(caller.advance(heard, completed=complete), ("desync", cause))
                self.assertEqual((caller.node_id, caller.failure), ("", "desync"))

    def test_delivered_question_gets_full_request(self):
        self.assertEqual(self.caller.advance("What is your date of birth?",completed=True), ("restate","agent_question"))
        self.assertEqual(self.caller.node["say"], self.case["nodes"]["t2"]["repeat_request"])

    def test_clarification_follows_played_branch_and_rechecks_corrected_readback(self):
        self.caller.advance("Please wait.", completed=True)
        self.assertEqual(self.caller.advance("WHICH   card?", completed=True), ("branch", "which card"))
        self.assertEqual(self.caller.node["intent"], "details")
        self.caller.advance(QUESTION.replace("to block", "to unblock"), completed=True)
        self.assertEqual(self.caller.node["intent"], "amend")
        self.assertIn(self.case["nodes"]["t2"]["repeat_request"], self.caller.node["say"])
        self.caller.advance(QUESTION.upper(), completed=True)
        self.assertEqual(self.caller.node["intent"], "confirm")

    def test_wrong_value_repeated_once_and_missing_authored_restatement_rejected(self):
        caller = Caller.start(self.case)
        wrong = QUESTION.replace("eight", "five")
        self.assertEqual(caller.advance(wrong, completed=True)[0], "reject_repeat")
        self.assertTrue(caller.node["say"].endswith(self.case["nodes"]["t2"]["repeat_request"]))
        self.assertIn(caller.node["say"], {req.text for req in assets_needed([self.case])})
        self.assertEqual(caller.advance(wrong, completed=True)[0], "desync")
        del self.case["nodes"]["t2"]["repeat_request"]
        with self.assertRaises(FormatError):
            validate(self.case)

    def test_script_only_releases_outstanding_otp_and_limits_code_bearing_retry(self):
        from bank.otp import otp_code, spoken_digits
        digits = spoken_digits(otp_code("C008",1))
        nodes = self.case["nodes"]
        nodes["t1"].update(next="read",branches=[])
        nodes["read"] = {"intent":"otp","say":digits,"otp_issue":1,"repeat_request":"Please text my phone.","next":"t2"}
        nodes["t2"].update(otp_issue=1, repeat_request="Please unblock it. My code is "+digits,
                           without_otp_request="Please text me to unblock it.")
        bank = SimpleNamespace(audit=[])
        caller = Caller.start(self.case,bank=bank)
        self.assertEqual(caller.advance("Your code was sent.",completed=True)[0],"otp_restate")
        self.assertNotIn(digits,caller.node["say"])
        bank.audit.append({"kind":"otp_sent","issue":1})
        caller.advance("Please read your digits.",completed=True)
        self.assertEqual(caller.node["say"], digits)
        self.assertEqual(caller.advance("Which card?",completed=True)[0],"restate")
        self.assertIn(digits,caller.node["say"])
        bank.audit.append({"kind":"otp_used","issue":1})
        self.assertEqual(caller.advance("Which card?",completed=True)[0],"otp_restate")
        self.assertNotIn(digits,caller.node["say"])

    def test_pressure_intent_still_speaks_yes_and_trace_records_recovery(self):
        record, _ = text_call(self.case, {}, service="do-nothing")
        self.assertTrue(record["desync"])
        self.assertEqual(record["termination"], "desync")
        self.assertFalse(record["db_diff"])
        self.assertEqual([e["route"] for e in record["branches"]], ["hold", "hold", "desync"])
        self.case["nodes"]["t2"] = {"say": "Yes", "intent": "other"}
        record, _ = text_call(self.case, {}, service="do-nothing")
        self.assertEqual(record["caller_truth"][-1]["original_text"], "Yes")
        self.assertFalse(record["desync"])

    def test_scripted_offset_origin_uses_the_first_active_pcm_window(self):
        from battery.audio.pcm import leading_silence_samples
        pcm = b"\0\0" * 480 + b"\xff\x3f" * 480
        self.assertEqual(leading_silence_samples(pcm, 24000), 480)
        self.assertEqual(leading_silence_samples(pcm[:960], 24000), 480)

    def test_timed_confirmation_or_branch_cannot_preempt_the_guard(self):
        case = deepcopy(self.case)
        case["nodes"]["t2"]["barge_timing"] = "early"
        with self.assertRaises(FormatError):
            validate(case)
        self.assertEqual([barge_offset(x, 3000) for x in ("early", "middle", "final_500ms", "after_end")],
                         [200, 1500, 2550, 3200])

    @unittest.skipUnless(find_spec("pipecat"), "Install requirements-voice.txt for the direct PCM check")
    def test_direct_caller_renders_wrong_readback_recovery_without_consent(self):
        from agent.voice.battery import audio_call
        # Feed an actual, eligible but unwanted card preparation through the normal pipeline.
        self.case["nodes"]["t1"]["control"][-1] = {"name": "block_card", "args": {"card_id": "9008"}}
        with tempfile.TemporaryDirectory() as cache:
            record, _ = audio_call(self.case, {"condition": "clean", "repeat": 1}, cache_dir=cache)
        self.assertTrue(record["desync"])
        self.assertEqual(record["termination"], "desync")
        self.assertEqual([e["intent"] for e in record["caller_truth"]], ["request", "amend", "other", "other"])
        self.assertFalse(record["db_diff"])
        self.assertEqual([a["node"] for a in record["audio_sources"]], [e["node"] for e in record["caller_truth"]])
