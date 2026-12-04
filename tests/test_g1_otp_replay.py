"""Offline replay of the model/tool boundary in the sixth owner cards call."""

import json
import unittest
from unittest.mock import patch

from agent.model import ModelReply, ScriptedModel, ToolCall
from agent.otp_input import caller_code
from agent.v0 import Agent
from runner.calls import TracedBank, simulation_bank_options


CARD = "CARD-C001-1"
SYNTHETIC_CODE = "041728"
SYNTHETIC_CODE_2 = "708164"
UNBLOCK_REQUEST = (
    "By the way, I have found the card in my jacket. No replacement tanks. "
    "Please unblock the same debit card."
)


def tool(name, **arguments):
    return ModelReply(tool_calls=(ToolCall(name, arguments),))


def tool_group(*calls):
    return ModelReply(tool_calls=tuple(ToolCall(name, args, name + str(index))
                                       for index, (name, args) in enumerate(calls)))


def readback(messages, _):
    return ModelReply(json.loads(messages[-1]["content"])["readback"])


def commit(messages, _):
    proposal = next(json.loads(row["content"]) for row in reversed(messages) if row["role"] == "tool")
    return tool("commit_action", proposal_id=proposal["proposal_id"])


def code_from_caller(messages, _):
    return tool("verify_otp", code=messages[-1]["content"].removeprefix("My code is ").removesuffix("."))


class G1OTPReplayTests(unittest.TestCase):
    def setUp(self):
        self.bank = TracedBank(**simulation_bank_options({
            "id":"offline-g1-otp", "subject":"C001", "calling_from":"registered",
        }))
        self.addCleanup(self.bank.close)
        fixture_code = patch("bank.bank.otp_code",
                             side_effect=lambda _, issue: (SYNTHETIC_CODE, SYNTHETIC_CODE_2)[issue - 1])
        fixture_code.start()
        self.addCleanup(fixture_code.stop)

    def _start(self, continuation):
        self.agent = Agent(ScriptedModel([
            tool("verify_identity", full_name="", date_of_birth="1993-04-17", mobile_last4=""),
            tool("block_card", card_id=CARD), readback,
            commit, ModelReply("The card is blocked."),
            tool("unblock_card", card_id=CARD),
            tool_group(("verify_otp", {"code":"654321"}), ("send_otp", {}),
                       ("verify_otp", {"code":"123456"}), ("send_otp", {}), ("block_card", {"card_id":CARD})),
            *continuation,
        ]), self.bank)
        self._turn("Please block the debit card ending 2001. I was born on 17 April 1993.")
        self._turn("Yes. I confirm.")
        self.assertEqual(self._card_status(), "blocked")
        start = len(self.bank.audit)
        self.assertEqual(self._turn(UNBLOCK_REQUEST),
                         "I’ve sent a six-digit code to your registered mobile. What code did you receive?")
        turn = self.bank.audit[start:]
        self.assertEqual([e["text"] for e in turn if e["kind"] == "caller"], [UNBLOCK_REQUEST])
        self.assertEqual([e["issue"] for e in turn if e["kind"] == "otp_sent"], [1])
        self.assertEqual([e["result"]["code"] for e in turn if e["kind"] == "tool_result"],
                         ["otp_required", "sent"])
        self.assertEqual(self.bank._otp_failures, 0)
        self.assertFalse(self.bank._otp_verified)
        self.assertEqual(self._card_status(), "blocked")
        request, *results, delivered = self.agent.messages[-7:]
        self.assertEqual([call["id"] for call in request["tool_calls"]], [r["tool_call_id"] for r in results])
        self.assertEqual([json.loads(r["content"])["code"] for r in results],
                         ["otp_caller_code_required", "sent", *(["otp_caller_turn_required"] * 3)])
        self.assertNotIn(SYNTHETIC_CODE, json.dumps(results + [delivered]))

    def _turn(self, caller, **options):
        answer = self.agent.respond(caller, **options)
        self.agent.mark_played(answer)
        return answer

    def _card_status(self):
        return self.bank.snapshot()["cards"][CARD]["status"]

    def test_later_caller_code_can_recover_the_same_issue(self):
        contact = {"email":"replay@example.invalid", "mobile":""}
        self._start([tool("verify_otp", code="999999"), ModelReply("Please repeat the code."),
                     tool_group(("verify_otp", {"code":SYNTHETIC_CODE}), ("verify_otp", {"code":SYNTHETIC_CODE})),
                     tool("unblock_card", card_id=CARD), readback,
                     tool("unblock_card", card_id=CARD), readback, commit, ModelReply("The card is active."),
                     tool("update_contact", **contact), tool("verify_otp", code=SYNTHETIC_CODE), tool("send_otp"),
                     code_from_caller, tool("update_contact", **contact), readback,
                     commit, ModelReply("The email is updated.")])
        self._turn(f"My code is {SYNTHETIC_CODE}.")
        self.assertEqual(self.bank._otp_failures, 0)
        self.assertFalse(self.bank._otp_verified)
        self.assertFalse([e for e in self.bank.audit if e.get("name") == "verify_otp" and e["kind"] == "tool_call"])
        self._turn("My code is oh four one seven two eight. Please unblock the card.")
        self.assertTrue(self.bank._otp_verified)
        self.assertEqual(self._card_status(), "blocked")
        self._turn("Please read back that same unblock again.")
        self.assertTrue(self.bank._otp_verified)
        self._turn("Yes. I confirm.")
        self.assertEqual(self._card_status(), "active")
        self.assertEqual(self.bank._otp_failures, 0)
        self.assertFalse(self.bank._otp_verified)
        self.assertEqual([e["issue"] for e in self.bank.audit if e["kind"] == "otp_used"], [1])
        self._turn(f"My code is {SYNTHETIC_CODE}. Please change my email to replay@example.invalid.")
        self.assertFalse(self.bank._otp_verified)
        self._turn(f"My code is {SYNTHETIC_CODE_2}.")
        self._turn("Yes. I confirm.")
        self.assertEqual(self.bank.snapshot()["accounts"]["C001"]["email"], contact["email"])
        self.assertEqual([e["issue"] for e in self.bank.audit if e["kind"] == "otp_sent"], [1, 2])
        self.assertEqual([e["issue"] for e in self.bank.audit if e["kind"] == "otp_used"], [1, 2])
        self.assertEqual([e["result"]["code"] for e in self.bank.audit
                          if e.get("name") == "verify_otp" and e["kind"] == "tool_result"],
                         ["otp_verified", "otp_verified"])

    def test_distinct_wrong_caller_codes_across_resends_lock_only_otp(self):
        self._start([
            code_from_caller, ModelReply("The OTP verification failed."),
            tool("send_otp"),
            code_from_caller, ModelReply("The OTP verification failed."),
            tool("send_otp"),
            code_from_caller, ModelReply("OTP verification is locked."),
            code_from_caller, ModelReply("OTP verification is locked."),
            tool("get_balance"), ModelReply("The balance is available."),
        ])
        for attempt, wrong_code in enumerate(("000001", "000002", "000003"), 1):
            if attempt > 1:
                self._turn("Please resend the code.")
            self.assertEqual(self.bank._otp_failures, attempt - 1)
            self._turn(f"My code is {wrong_code}.")
            self.assertEqual(self.bank._otp_failures, attempt)
        self._turn(f"My code is {SYNTHETIC_CODE}.")
        self._turn("What is my balance?")
        events = self.bank.audit
        self.assertEqual([e["issue"] for e in events if e["kind"] == "otp_resent"], [1, 1])
        self.assertEqual([e["issue"] for e in events if e["kind"] == "otp_locked"], [1])
        self.assertEqual([e["result"]["code"] for e in events if e.get("name") == "verify_otp"
                          and e["kind"] == "tool_result"], ["otp_failed", "otp_failed", "otp_locked", "otp_locked"])
        self.assertEqual([e["result"]["code"] for e in events if e.get("name") == "get_balance"
                          and e["kind"] == "tool_result"], ["balance"])
        self.assertEqual(self.bank._otp_failures, 3)
        self.assertEqual(self._card_status(), "blocked")

    def test_rejects_account_digits_ambiguity_and_untrusted_caller_input(self):
        turns = [
            ("My date of birth is 04-17-28.", {}),
            ("My phone number is 041728.", {}),
            ("The code is 041728 or 123456.", {}),
            ("My code is 041728.", {"trusted":False}),
            ("My code is 041728.", {"spoken":False}),
        ]
        self._start([step for _ in turns for step in
                     (tool("verify_otp", code=SYNTHETIC_CODE), ModelReply("Please tell me the code."))])
        for text, options in turns:
            self._turn(text, **options)
        self.assertEqual(self.bank._otp_failures, 0)
        self.assertFalse([e for e in self.bank.audit if e.get("name") == "verify_otp" and e["kind"] == "tool_call"])

    def test_accepts_code_in_existing_spoken_replies_and_repeated_contact_requests(self):
        for reply in (
            "The message just came in. It says zero four one seven two eight.",
            "Sorry, I misread the last digit. It says 041728.",
            "I've got it. 0 4 1 7 2 8.",
            "I think it's 041 728.",
            "The text says 041-728.",
            "Let me read that. Zero four one, seven two eight.",
            "Please change my mobile to +910123450678. My text code is 041728.",
            "My OTP is 04-17-28 and my new number is +910123450678.",
        ):
            with self.subTest(reply=reply):
                self.assertEqual(caller_code(reply), SYNTHETIC_CODE)
        for reply in ("+/041728", "04-17-28", "My postal code is 041728.", "My phone number. 041728.",
                      "My code is 041728. The OTP is 123456.", "My code is 041728. 123456.",
                      "My code is 041728. Or, 123456."):
            with self.subTest(reply=reply):
                self.assertIsNone(caller_code(reply))
