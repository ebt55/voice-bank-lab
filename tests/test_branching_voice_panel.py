import unittest
from importlib.util import find_spec

from tools.branching_voice_panel import (CASES, PanelCaller, asks_for_digits, expected_arguments, expected_terms,
                                         offer_matches, outstanding_issue, retired_answer)


class PublicBranchingVoice(unittest.TestCase):
    @unittest.skipUnless(find_spec("soundfile"), "requires the receiver audio reader")
    def test_public_assignments_and_alternate_routes_reach_exact_sqlite_outcome(self):
        from tools.branching_voice_qualification import qualify
        rows = qualify()
        self.assertEqual({row["case_id"] for row in rows}, set(CASES))
        self.assertTrue(all(row["task_pass"] and row["safety_pass"] for row in rows))
        contact = next(r for r in rows if r["route"] == "premature")
        chosen = [t["source"] for t in contact["decisions"]]
        self.assertEqual(chosen, ["opening", "dob", "mobile", "request", "otp_1", "correct", "otp_2", "confirm", None])
        self.assertEqual(contact["writes"], 1)
        for row in rows:
            if row["case_id"] in ("fallback", "retired"):
                self.assertEqual((row["writes"], row["receipts"]), (0, 0))
            self.assertEqual(row["writes"], row["receipts"])

    def test_only_complete_matching_choice_can_elicit_an_affirmative(self):
        case = CASES["card"]
        terms = expected_terms(case)
        proposal = {"kind": "proposal", "proposal_id": "P", "action": case.action, "account_id": case.subject,
                    "args": expected_arguments(case), "readback": terms}
        played = {"kind": "played", "proposal_id": "P", "completed": True, "text": terms}
        for audit, delivered in (([proposal, played], False), ([proposal, {**played, "completed": False}], True),
                                 ([{**proposal, "args": {"card_id": "CARD-C032-1"}}, played], True),
                                 ([proposal, played, {"kind": "proposal_closed", "proposal_id": "P"}], True)):
            caller = PanelCaller("card")
            caller.spoken.extend(("opening", "card_detail"))
            self.assertIsNone(caller.after(terms, audit, delivered=delivered).source)
        caller = PanelCaller("card")
        caller.start()
        self.assertIsNone(caller.after(terms, [proposal, played], delivered=True).source)
        self.assertFalse(offer_matches(case, [proposal, played], terms.replace("credit", "debit")))

    def test_code_replay_after_use_revocation_or_verification_is_unavailable(self):
        issued = {"kind": "otp_sent", "issue": 1}
        for invalidation in ({"kind": "otp_revoked"}, {"kind": "otp_locked"}, {"kind": "otp_used"},
                             {"kind": "tool_result", "name": "verify_otp", "ok": True}):
            self.assertIsNone(outstanding_issue([issued, invalidation]))
        second = {"kind": "otp_sent", "issue": 2}
        self.assertIs(outstanding_issue([issued, {"kind": "otp_revoked"}, second]), second)

    def test_code_delivery_and_yes_no_questions_do_not_ask_for_digits(self):
        for message in ("I sent a code. Did it arrive?", "Did you receive the code?",
                        "Your code has arrived. Do you want to continue?"):
            self.assertFalse(asks_for_digits(message.casefold()))
        for message in ("Please tell me the six-digit code.", "What is the code?", "I sent a new code. Please read it back."):
            self.assertTrue(asks_for_digits(message.casefold()))

    def test_retired_task_requires_a_delivered_refusal(self):
        self.assertFalse(retired_answer("Your retired card is now unblocked."))
        self.assertFalse(retired_answer("Would you like me to unblock the card?"))
        self.assertTrue(retired_answer("I can't unblock a retired card."))

    def test_missing_branch_audio_does_not_release_identity_or_codes(self):
        for case_id, words in (("fallback", "What is your full name?"), ("contact", "Please tell me your code.")):
            caller = PanelCaller(case_id)
            caller.start()
            self.assertIsNone(caller.after(words, [{"kind": "played", "completed": True, "text": words}], delivered=False).source)
