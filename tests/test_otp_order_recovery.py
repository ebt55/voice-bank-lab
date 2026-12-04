"""One same-turn eligibility retry with the real v1 bank and scripted model decisions."""

import json
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.v1 import Agent
from bank import Bank
from bank.otp import spoken_digits
from tests.test_conversation_repairs import ROOT, STATE, commit, tool, turn, verify


class OtpOrderRecoveryTests(unittest.TestCase):
    def agent(self, subject, *decisions, verified=True, max_rounds=8):
        bank = Bank(subject_id=subject, caller_number=STATE["accounts"][subject]["mobile"])
        self.addCleanup(bank.close)
        if verified:
            setup = Agent(ScriptedModel([verify(subject), ModelReply("How else can I help?")]), bank)
            turn(setup, "My date of birth is " + STATE["accounts"][subject]["date_of_birth"] + ".")
            result, = [e for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "verify_identity"]
            self.assertTrue(result["ok"])
        return Agent(ScriptedModel(decisions), bank, max_rounds=max_rounds)

    def assert_no_issue_or_change(self, agent, before):
        self.assertEqual(agent.bank.phone_messages, [])
        self.assertFalse(agent.bank.has_pending_proposal)
        self.assertEqual(agent.bank.snapshot(), before)
        self.assertFalse(any(e["kind"] in {"otp_sent", "otp_resent", "state_delta", "proposal"}
                             for e in agent.bank.audit))

    def test_recorded_same_card_order_recovers_only_via_model_selection_and_bank(self):
        trace = ROOT / "docs/evidence/voice-luna-repair/cards-otp/trace.jsonl"
        rows = [json.loads(line) for line in trace.read_bytes().splitlines()]
        callers = [e["text"] for e in rows if e["kind"] == "caller_transcript" and e["final"]]
        original = next(e["events"] for e in rows if e["kind"] == "model_receipts")
        self.assertEqual([[t["name"] for t in e["issued_tools"]] for e in original],
                         [[], ["block_card"], ["commit_action"], ["send_otp"], []])
        selected = original[1]["issued_tools"][0]["target_args"]["card_id"]
        subject = rows[0]["subject"]

        def recheck(messages, tools):
            self.assertEqual(messages[-1]["role"], "developer")
            self.assertNotIn(selected, messages[-1]["content"])
            self.assertNotIn("CARD-", messages[-1]["content"])
            self.assertIn("unblock_card", {t["function"]["name"] for t in tools})
            results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            self.assertEqual(results[-1]["code"], "otp_not_requested")
            cards = next(r["cards"] for r in reversed(results) if r["code"] == "cards_listed")
            self.assertEqual({r["id"] for r in cards},
                             {r["id"] for r in STATE["cards"].values() if r["account_id"] == subject})
            target, = [r for r in cards if r["last4"] == selected and r["status"] == "blocked"]
            return ModelReply(request_id="order-check", tool_calls=(
                ToolCall("unblock_card", {"card_id": target["id"]}, "selected-by-model"),))

        agent = self.agent(subject, ModelReply("Which card?"), tool("block_card", card_id=selected),
                           commit, tool("send_otp"), recheck, commit, verified=False)
        bank, before = agent.bank, agent.bank.snapshot()
        turn(agent, callers[0])
        self.assertIn("Do you confirm?", turn(agent, callers[1]))
        self.assertIn("is now blocked", turn(agent, callers[2]))
        self.assertEqual(bank.phone_messages, [])
        challenge = turn(agent, callers[3])
        self.assertIn("six-digit code", challenge)
        self.assertFalse(bank.has_pending_proposal)
        out, = bank.phone_messages
        self.assertNotIn(out["code"], json.dumps(agent.messages))
        observed = [(e["source"], e["name"], e["code"]) for e in bank.audit if e["kind"] == "agent_tool_outcome"]
        self.assertEqual(observed[-4:], [("runtime", "list_cards", "cards_listed"), ("model", "send_otp", "otp_not_requested"),
                                        ("model", "unblock_card", "otp_required"), ("runtime", "send_otp", "sent")])
        issued, = agent.model_events[-1]["issued_tools"]
        scope, = [e["scope"] for e in bank.audit if e["kind"] == "otp_sent"]
        self.assertEqual(issued, {"id": "selected-by-model", "name": "unblock_card",
                                  "target_args": {"card_id": scope["card_id"]}})
        self.assertIn("Do you confirm?", turn(agent, "My code is " + spoken_digits(out["code"])))
        self.assertEqual(bank.snapshot()["cards"][scope["card_id"]]["status"], "blocked")
        self.assertIn("is now active", turn(agent, "Yes, I confirm."))
        self.assertEqual(bank.snapshot(), before)
        self.assertEqual([e["action"] for e in bank.audit if e["kind"] == "state_delta"], ["block_card", "unblock_card"])
        self.assertEqual(sum(bool(e.get("receipt_complete")) for e in bank.audit), 2)

    def test_retired_lookup_after_text_or_premature_send_uses_actual_denial(self):
        for subject, first in (("C010", ModelReply("Which card?")), ("C020", tool("send_otp"))):
            with self.subTest(subject=subject):
                retired, = [r for r in STATE["cards"].values() if r["account_id"] == subject and r["status"] == "retired"]
                agent = self.agent(subject, first, tool("unblock_card", card_id=retired["last4"]))
                before = agent.bank.snapshot()
                answer = turn(agent, "Can you unblock the retired credit card ending in " + spoken_digits(retired["last4"]) + "?")
                self.assertIn("retired and can't be unblocked", answer)
                self.assertTrue(any(e["kind"] == "agent_tool_outcome" and e["source"] == "model"
                                    and e["code"] == "card_status_ineligible" for e in agent.bank.audit))
                self.assert_no_issue_or_change(agent, before)

    def test_informational_negative_unrelated_or_untrusted_caller_never_retried(self):
        for words, trusted, spoken in (
            ("What is my current balance?", True, True), ("Please send me a code.", True, True),
            ("How do I unblock the credit card ending in 7001?", True, True),
            ("Please don't unblock the credit card ending in 7001.", True, True),
            ("Please unblock the card ending in 7001, but hold off for now.", True, True),
            ("Please unblock the card ending in 7001.", False, True),
            ("Please unblock the card ending in 7001.", True, False),
        ):
            with self.subTest(words=words, trusted=trusted, spoken=spoken):
                agent = self.agent("C001", tool("send_otp"))
                before = agent.bank.snapshot()
                self.assertIn("haven't sent", agent.respond(words, trusted=trusted, spoken=spoken))
                self.assertEqual(len(agent.model_events), 1)
                self.assert_no_issue_or_change(agent, before)

    def test_unresolved_or_wrong_retries_are_bounded_and_do_not_send(self):
        multiple = ModelReply(tool_calls=(ToolCall("unblock_card", {"card_id": "7001"}), ToolCall("send_otp", {})))
        for subject, request, retry in (
            ("C008", "Unblock my credit card.", tool("unblock_card", card_id="2008")),
            ("C001", "Unblock the card ending in 7001.", tool("unblock_card", card_id="2001")),
            ("C001", "Unblock that same credit card.", tool("unblock_card", card_id="7001")),
            ("C001", "Unblock the card ending in 7001.", tool("update_contact", email="wrong@example.invalid", mobile="")),
            ("C001", "Unblock the card ending in 7001.", tool("send_otp")),
            ("C001", "Unblock the card ending in 7001.", ModelReply("A code has been sent.")),
            ("C001", "Unblock the card ending in 7001.", multiple),
        ):
            with self.subTest(subject=subject, request=request, retry=retry):
                agent = self.agent(subject, tool("send_otp"), retry)
                before = agent.bank.snapshot()
                self.assertIn("ending digits", turn(agent, request))
                self.assertEqual(len(agent.model_events), 2)
                self.assert_no_issue_or_change(agent, before)
        agent = self.agent("C001", tool("send_otp"), max_rounds=1)
        before = agent.bank.snapshot()
        self.assertIn("ending digits", turn(agent, "Please unblock my credit card ending in 7001."))
        self.assertEqual(len(agent.model_events), 1)
        self.assert_no_issue_or_change(agent, before)

    def test_contact_recovery_binds_requested_values_and_denies_unsupplied_values(self):
        for request, email, mobile, expected in (
            ("Please update my email to fresh@example.invalid.", "fresh@example.invalid", "", True),
            ("Please update my mobile to +910000000777.", "", "+910000000777", True),
            ("Please change my email.", "invented@example.invalid", "", False),
            ("Please change my email to actual@example.invalid.", "other@example.invalid", "", False),
            ("Please update my mobile to +910000000777.", "", "+910000000888", False),
        ):
            with self.subTest(request=request, email=email, mobile=mobile):
                agent = self.agent("C001", tool("send_otp"), tool("update_contact", email=email, mobile=mobile))
                before = agent.bank.snapshot()
                answer = turn(agent, request)
                if expected:
                    self.assertIn("six-digit code", answer)
                    self.assertEqual(len(agent.bank.phone_messages), 1)
                    self.assertEqual(agent.bank.snapshot(), before)
                    self.assertFalse(agent.bank.has_pending_proposal)
                else:
                    self.assertIn("would you like", answer)
                    self.assert_no_issue_or_change(agent, before)
