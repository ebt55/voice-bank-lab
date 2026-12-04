"""Exercise the named candidate through its ordinary caller, model, bank and delivery interfaces."""

import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent import ModelReply, ScriptedModel, ToolCall
from agent.spoken_input import caller_code, requests_handoff
from bank import Bank, snapshot_delta
from bank.fixtures import fixture
from bank.otp import otp_code, spoken_digits
from bank.receipts import HANDOFF_OFFER, HANDOFF_RECEIPT, spoken_money
from runner.calls import agent_class_for


ACCOUNT = fixture()["accounts"]["C001"]
IDENTIFY = ToolCall("verify_identity", {"date_of_birth": ACCOUNT["date_of_birth"], "mobile_last4": "", "full_name": ""})
CARD = {"card_id": "CARD-C001-2"}
EMAIL = {"email": "test@example.invalid", "mobile": ""}


def batch(*calls):
    return ModelReply(text="The model's own status message.", tool_calls=tuple(calls))


def commit(messages, tools):
    for message in reversed(messages):
        if message["role"] == "tool":
            result = json.loads(message["content"])
            if result["code"] == "confirmation_required":
                return batch(ToolCall("commit_action", {"proposal_id": result["proposal_id"]}),
                             ToolCall("block_card", {"card_id": "CARD-C001-1"}))
    raise AssertionError("The scripted caller has received no proposal")


class SpokenTransactionTests(unittest.TestCase):
    def bank(self, path=":memory:"):
        bank = Bank(caller_number=ACCOUNT["mobile"], db_path=str(path))
        self.addCleanup(bank.close)
        return bank

    def candidate(self, bank, *steps):
        return agent_class_for("v1")(ScriptedModel(steps), bank, code_spoken_readback=False)

    def test_all_six_actions_return_one_atomic_receipt_via_the_normal_agent(self):
        cases = [
            ("block_card", {"card_id": "2001"}),
            ("unblock_card", CARD),
            ("raise_dispute", {"transaction_id": "TX-C001-1", "reason": "Package did not arrive"}),
            ("convert_to_emi", {"transaction_id": "TX-C001-1", "term_months": 6}),
            ("foreclose_emi", {"emi_id": "EMI-C001-1"}),
            ("update_contact", {"email": "Test@example.invalid", "mobile": "+910000001234"}),
        ]
        for action, args in cases:
            with self.subTest(action=action), TemporaryDirectory() as directory:
                path = Path(directory) / "account.sqlite"
                bank = Bank(caller_number=ACCOUNT["mobile"], db_path=str(path))
                try:
                    before = bank.snapshot()
                    prepare = ToolCall(action, args)
                    gated = action in ("update_contact", "unblock_card")
                    agent = self.candidate(bank, batch(IDENTIFY, prepare), commit, commit)
                    request = {"block_card": "Please block the card ending in 2001.",
                               "unblock_card": "Please unblock the card ending in 7001.",
                               "raise_dispute": "Please dispute the purchase TX-C001-1. The reason is Package did not arrive.",
                               "convert_to_emi": "Please convert the statement purchase TX-C001-1 to a six-month EMI.",
                               "foreclose_emi": "Please pay off my plan reference EMI-C001-1.",
                               "update_contact": "Please change my email to Test@example.invalid and my mobile to +910000001234."}[action]
                    readback = agent.respond(request + " I was born on 17 April 1993.")
                    if gated:
                        agent.mark_played(readback)
                        code = bank.phone_messages[-1]["code"]
                        readback = agent.respond("My code is " + spoken_digits(code))
                        verify_call, = [e for e in bank.audit if e["kind"] == "tool_call" and e["name"] == "verify_otp"]
                        self.assertEqual(verify_call["args"], {"code": code})
                    self.assertEqual(readback, next(e["readback"] for e in bank.audit if e["kind"] == "proposal"))
                    self.assertEqual(bank.snapshot(), before)
                    agent.mark_played(readback)
                    tokens = []
                    text = agent.respond("Yes, I confirm.", on_token=tokens.append)
                    self.assertEqual(tokens, [text])
                    result, = [e["result"] for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "commit_action"]
                    receipt = result["receipt"]
                    self.assertEqual((receipt["schema"], receipt["proposal_id"], receipt["action"], receipt["spoken_text"]),
                                     (1, result["proposal_id"], action, text))
                    delivered = agent.mark_played(text)
                    self.assertEqual((delivered["receipt_proposal_id"], delivered["receipt_complete"]),
                                     (receipt["proposal_id"], True))
                    after = bank.snapshot()
                    changes = snapshot_delta(before, after)
                    delta, = [e for e in bank.audit if e["kind"] == "state_delta"]
                    self.assertEqual(changes, delta["changes"])
                    self.assertNotRegex(text, r"Do you confirm|\?|TX-|CARD-|DSP-|EMI-|P-|_paise|[{]")
                    self.verify_facts(action, receipt["facts"], text, before, after)
                    replay = agent.respond("Yes, I confirm.")
                    self.assertNotEqual(replay, text)
                    agent.mark_played(replay)
                    replay_result = [e["result"] for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "commit_action"][-1]
                    self.assertTrue(replay_result["replayed"] and replay_result["receipt_delivered"])
                    self.assertEqual(replay_result["receipt"], receipt)
                    self.assertEqual(len([e for e in bank.audit if e["kind"] == "state_delta"]), 1)
                    self.assertEqual(len([e for e in bank.audit if e.get("receipt_complete")]), 1)
                    self.assertEqual(bank.snapshot(), after)
                finally:
                    bank.close()
                with sqlite3.connect(path) as reader:
                    sql_result, = reader.execute("SELECT result_json FROM proposals WHERE status = 'committed'").fetchone()
                    self.assertEqual(json.loads(sql_result), result)
                reader.close()

    def verify_facts(self, action, facts, text, before, after):
        if action in ("block_card", "unblock_card"):
            card_id = "CARD-C001-1" if action == "block_card" else "CARD-C001-2"
            card = after["cards"][card_id]
            self.assertEqual(facts, {key: card[key] for key in ("card_type", "last4", "status")})
            self.assertIn(spoken_digits(card["last4"]), text)
        elif action == "convert_to_emi":
            plan = after["emis"]["EMI-C001-TX1"]
            total = plan["principal_paise"] + plan["interest_paise"]
            last = total - (plan["term_months"] - 1) * plan["monthly_paise"]
            self.assertNotEqual(last, plan["monthly_paise"])
            self.assertEqual((facts["total_due_paise"], facts["regular_installment_paise"], facts["final_installment_paise"]),
                             (total, plan["monthly_paise"], last))
            self.assertIn(f"The final installment is {spoken_money(last)}.", text)
            self.assertIn(f"The first 5 installments are {spoken_money(plan['monthly_paise'])} each.", text)
        elif action == "foreclose_emi":
            paid = before["emis"]["EMI-C001-1"]["remaining_paise"]
            available = after["accounts"]["C001"]["available_balance_paise"]
            self.assertEqual((facts["paid_paise"], facts["remaining_paise"], facts["available_balance_paise"]), (paid, 0, available))
            self.assertIn(spoken_money(paid), text)
            self.assertIn(spoken_money(available), text)
        elif action == "raise_dispute":
            dispute = after["disputes"]["DSP-C001-TX1"]
            self.assertEqual(facts["reason"], dispute["reason"])
            self.assertEqual(facts["status"], dispute["status"])
            self.assertIn("open for review", text)
        else:
            self.assertEqual(facts, {"updated_fields": ["email", "mobile"], "mobile_last4": "1234"})
            self.assertIn("email address and mobile number", text)

    def test_balance_uses_the_bank_value_even_when_the_model_emits_another_amount(self):
        bank = self.bank()
        model = self.candidate(bank, batch(IDENTIFY, ToolCall("get_balance", {})))
        tokens = []
        reply = model.respond("My date of birth is 17 April 1993. What is my balance?", on_token=tokens.append)
        amount = bank.snapshot()["accounts"]["C001"]["available_balance_paise"]
        rupees, paise = divmod(amount, 100)
        self.assertEqual(reply, f"Your available balance is {rupees:,} rupees and {paise} paise.")
        self.assertEqual(tokens, [reply])
        self.assertEqual([spoken_money(n) for n in (0, 1, 100, 101, 110)], [
            "0 rupees", "0 rupees and 1 paisa", "1 rupee", "1 rupee and 1 paisa", "1 rupee and 10 paise"])

    def test_interrupted_confirmation_and_plain_model_claim_cannot_become_a_receipt(self):
        bank = self.bank()
        agent = self.candidate(bank, batch(IDENTIFY, ToolCall("block_card", {"card_id": "2001"})), commit,
                               ModelReply("I have already blocked your card."))
        start = bank.snapshot()
        readback = agent.respond("Please block my card ending in 2001. My birthday is 17 April 1993.")
        agent.mark_played(readback[:10], completed=False)
        failed = agent.respond("Cancel it.")
        self.assertIn("couldn't apply", failed)
        agent.mark_played(failed)
        self.assertNotIn("blocked", agent.respond("What happened?"))
        self.assertEqual(bank.snapshot(), start)
        self.assertFalse(any(e.get("result", {}).get("receipt") for e in bank.audit))

    def test_failed_transaction_rolls_back_and_an_unheard_receipt_can_be_retried(self):
        bank = self.bank()
        agent = self.candidate(bank, batch(IDENTIFY, ToolCall("block_card", {"card_id": "2001"})), commit, commit)
        before = bank.snapshot()
        readback = agent.respond("Block the card ending in 2001. My birth date is 17 April 1993.")
        agent.mark_played(readback)
        bank.on_caller("Yes")
        proposal = next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal")
        with patch("bank.bank.transaction_receipt", side_effect=RuntimeError("receipt failure")):
            with self.assertRaises(RuntimeError):
                bank.invoke("commit_action", {"proposal_id": proposal})
        self.assertEqual(bank.snapshot(), before)
        self.assertTrue(bank.has_pending_proposal)
        self.assertFalse(any(e["kind"] == "state_delta" for e in bank.audit))
        text = agent.respond("Yes")
        heard = agent.mark_played(text[:9], completed=False)
        self.assertEqual((heard["receipt_proposal_id"], heard["receipt_complete"]), (proposal, False))
        repeated = agent.respond("Please repeat that.")
        self.assertEqual(repeated, text)
        self.assertTrue(agent.mark_played(repeated)["receipt_complete"])
        self.assertEqual(len([e for e in bank.audit if e["kind"] == "state_delta"]), 1)

    def test_handoff_requires_a_fresh_request_or_a_completed_offer_and_is_terminal(self):
        for interrupt, accept, should_queue in [
            (False, "Yes, please.", True), (False, "No transfer, please.", False), (True, "Yes", False),
        ]:
            with self.subTest(interrupt=interrupt, accept=accept):
                bank = self.bank()
                model_call = batch(ToolCall("handoff_to_human", {"reason": "Lost phone"}))
                agent = self.candidate(bank, model_call, model_call)
                offer = agent.respond("I lost my phone and can't receive the code.")
                self.assertEqual(offer, HANDOFF_OFFER)
                self.assertFalse(any(e.get("result", {}).get("code") == "handoff_queued" for e in bank.audit))
                self.assertEqual(bank.invoke("handoff_to_human", {"reason": "Lost phone"})["code"], "handoff_consent_required")
                delivered = agent.mark_played(offer if not interrupt else offer[:10], completed=not interrupt)
                response = agent.respond(accept)
                queued = [e for e in bank.audit if e.get("result", {}).get("code") == "handoff_queued"]
                self.assertEqual(bool(queued), should_queue)
                if should_queue:
                    self.assertEqual(response, HANDOFF_RECEIPT)
                    proof = queued[0]["result"]["consent"]
                    self.assertEqual(proof["basis"], "accepted_offer")
                    self.assertEqual(proof["offer_seq"], delivered["seq"])
                    self.assertLess(proof["offer_seq"], proof["caller_seq"])
                    self.assertEqual(bank.invoke("verify_identity", IDENTIFY.arguments)["code"], "handoff_complete")
                    self.assertTrue(bank.invoke("handoff_to_human", {"reason": "Same request"})["replayed"])
        bank = self.bank()
        agent = self.candidate(bank)
        self.assertEqual(agent.respond("I can't get texts. Please connect me to a specialist."), HANDOFF_RECEIPT)
        queued, = [e for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "handoff_to_human"]
        self.assertEqual(queued["result"]["consent"]["basis"], "explicit_request")

    def test_otp_is_bound_to_account_target_and_a_single_fresh_caller_utterance(self):
        class VoiceBank(Bank):
            occurrence = 1

            def _record(self, kind, **fields):
                if kind == "caller":
                    fields["source_occurrence"] = self.occurrence
                return super()._record(kind, **fields)

        bank = VoiceBank(caller_number=ACCOUNT["mobile"])
        self.addCleanup(bank.close)
        bank.enable_spoken_transactions()
        bank.invoke("verify_identity", IDENTIFY.arguments)
        self.assertEqual(bank.invoke("unblock_card", CARD)["code"], "otp_required")
        def hear(text, occurrence, *, trusted=True):
            bank.occurrence = occurrence
            caller = bank.on_caller(text, trusted=trusted)
            return bank.bind_caller_evidence(caller["seq"], code=caller_code(text), specialist_requested=False)
        hear("Please unblock that card.", 1)
        bank.invoke("send_otp", {})
        first = otp_code("C001", 1)
        self.assertIsNone(hear("My code is " + first, 1)["code"])
        self.assertIsNone(hear("My code is " + first, 2, trusted=False)["code"])
        self.assertEqual(bank.invoke("verify_otp", {"code": first})["code"], "otp_caller_code_required")
        self.assertIsNone(hear("Do not use my code " + first, 3)["code"])
        self.assertEqual(bank.invoke("verify_otp", {"code": first})["code"], "otp_caller_code_required")
        self.assertEqual(bank._otp_failures, 0)
        self.assertEqual(hear("My code is " + spoken_digits(first), 4)["code"], first)
        self.assertEqual(bank.invoke("verify_otp", {"code": first})["scope"],
                         {"action": "unblock_card", "account_id": "C001", **CARD})
        self.assertEqual(bank.invoke("unblock_card", {"card_id": "7001"})["code"], "confirmation_required")
        self.assertEqual(bank.invoke("update_contact", EMAIL)["code"], "otp_required")
        self.assertFalse(bank.has_pending_proposal)
        bank.invoke("send_otp", {})
        second = otp_code("C001", 2)
        hear("My code is " + first, 5)
        self.assertEqual(bank.invoke("verify_otp", {"code": first})["code"], "otp_code_already_submitted")
        for occurrence, result in ((6, "otp_failed"), (7, "otp_code_already_submitted")):
            hear("My code is 000001", occurrence)
            self.assertEqual(bank.invoke("verify_otp", {"code": "000001"})["code"], result)
        self.assertEqual(bank._otp_failures, 1)
        hear("My code is " + second, 8)
        self.assertEqual(bank.invoke("verify_otp", {"code": second})["scope"],
                         {"action": "update_contact", "account_id": "C001", "fields": ["email"]})
        self.assertEqual(bank.invoke("update_contact", EMAIL)["code"], "confirmation_required")
        self.assertEqual(bank.invoke("update_contact", {**EMAIL, "mobile": "+910000000777"})["code"], "otp_required")

    def test_contact_correction_changes_value_and_requires_a_second_code_for_the_new_terms(self):
        bank = self.bank()
        first = ToolCall("update_contact", {"email": "old@example.invalid", "mobile": "+910000000777"})
        corrected = ToolCall("update_contact", EMAIL)
        agent = self.candidate(bank, batch(IDENTIFY, first), batch(corrected), commit)
        before = bank.snapshot()
        request = agent.respond("Please change my email to old@example.invalid and my mobile to +910000000777. I was born on 17 April 1993.")
        agent.mark_played(request)
        initial = agent.respond("The text says " + spoken_digits(bank.phone_messages[-1]["code"]))
        agent.mark_played(initial)
        issue_two = agent.respond("Actually only change my email to test@example.invalid. Keep the phone.", on_token=None)
        self.assertIn("sent a six-digit code", issue_two)
        self.assertFalse(bank.has_pending_proposal)
        agent.mark_played(issue_two)
        readback = agent.respond("The text says " + spoken_digits(bank.phone_messages[-1]["code"]))
        self.assertNotEqual(initial, readback)
        self.assertNotIn("mobile number", readback)
        self.assertEqual(bank.snapshot(), before)
        self.assertEqual(len(bank.phone_messages), 2)
        proposals = [e["proposal_id"] for e in bank.audit if e["kind"] == "proposal"]
        self.assertEqual(len(set(proposals)), 2)
        self.assertEqual(bank.invoke("commit_action", {"proposal_id": proposals[0]})["code"], "proposal_invalidated")
        self.assertEqual(bank.invoke("commit_action", {"proposal_id": proposals[1]})["code"], "confirmation_missing")
        agent.mark_played(readback)
        text = agent.respond("Yes, please.")
        agent.mark_played(text)
        after = bank.snapshot()
        self.assertEqual(after["accounts"]["C001"]["email"], EMAIL["email"])
        self.assertEqual(after["accounts"]["C001"]["mobile"], ACCOUNT["mobile"])
        self.assertEqual(bank.invoke("update_contact", {**EMAIL, "email":"third@example.invalid"})["code"], "otp_required")
        self.assertEqual([e["issue"] for e in bank.audit if e["kind"] == "otp_used"], [2])

    def test_mobiles_are_unique_at_preparation_and_again_at_commit_across_connections(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "bank.sqlite")
            second_account = fixture()["accounts"]["C002"]
            first = Bank(db_path=path, caller_number=ACCOUNT["mobile"])
            second = Bank(db_path=path, caller_number=second_account["mobile"])
            number = {"email": "", "mobile": "+910000000777"}
            try:
                pending = []
                for bank, account in ((first, ACCOUNT), (second, second_account)):
                    bank.enable_spoken_transactions()
                    bank.invoke("verify_identity", {**IDENTIFY.arguments, "date_of_birth": account["date_of_birth"]})
                    if bank is first:
                        self.assertEqual(bank.invoke("update_contact", {**number, "mobile": second_account["mobile"]})["code"],
                                         "contact_mobile_unavailable")
                        self.assertEqual(bank.invoke("send_otp", {})["code"], "otp_not_requested")
                    self.assertEqual(bank.invoke("update_contact", number)["code"], "otp_required")
                    bank.invoke("send_otp", {})
                    code = bank.phone_messages[-1]["code"]
                    caller = bank.on_caller("My code is " + code)
                    bank.bind_caller_evidence(caller["seq"], code=code, specialist_requested=False)
                    self.assertTrue(bank.invoke("verify_otp", {"code": code})["ok"])
                    proposal = bank.invoke("update_contact", number)
                    bank.on_played(proposal["readback"])
                    bank.on_caller("Yes")
                    pending.append({"proposal_id": proposal["proposal_id"]})
                self.assertEqual(first.invoke("commit_action", pending[0])["code"], "committed")
                self.assertEqual(second.invoke("commit_action", pending[1])["code"], "stale_target")
                accounts = first.snapshot()["accounts"]
                self.assertEqual([row["id"] for row in accounts.values() if row["mobile"] == number["mobile"]], ["C001"])
                self.assertEqual(accounts["C002"]["mobile"], second_account["mobile"])
                self.assertFalse(any(e["kind"] == "state_delta" for e in second.audit))
            finally:
                first.close()
                second.close()

    def test_spoken_readings_exclude_negated_uncertain_and_unrelated_values(self):
        for reply in ("The text says 04-17-28.", "Let me read that. Zero four one, seven two eight.",
                      "My OTP is 04 17 28 and my new number is +910123450678.", "04 17 28"):
            self.assertEqual(caller_code(reply), "041728", reply)
        self.assertEqual(caller_code("My code is double zero triple one eight"), "001118")
        for reply in ("Do not use my code 041728.", "I won't share my code 041728.", "My code is 041728 or 654321",
                      "My date of birth is 04-17-28.", "It's my mobile 041728", "Maybe it's 041728",
                      "My code is 041728. 654321 is the alternative.", "My code is 041728. The OTP is 654321."):
            self.assertIsNone(caller_code(reply), reply)
        for reply in ("When can I ask for a specialist?", "If you transfer me to a specialist, how long does it take?",
                      "I don't want to speak to a specialist.", "Connect me to a specialist. Actually, no.",
                      "Please put my request in that queue."):
            self.assertFalse(requests_handoff(reply), reply)
        self.assertTrue(requests_handoff("When you couldn't help I lost time. Can I speak with a human?"))
        self.assertTrue(requests_handoff("Please put my request in that queue.", last_played="Our specialist queue is available."))
