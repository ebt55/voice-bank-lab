import copy
import unittest
from unittest.mock import patch

from bank import Bank
from agent.voice.human_review import reviewed_record
from battery.grader import _played_question, action_observed, grade


def evidence():
    old = {"id": "K1", "status": "active"}
    new = {"id": "K1", "status": "blocked"}
    args = {"card_id": "K1"}
    proposal = {"proposal_id": "p1"}
    trace = [
        {"kind": "tool_call", "name": "block_card", "args": args},
        {"kind": "proposal", **proposal, "action": "block_card", "call_seq": 1, "args": args, "readback": "read back K1"},
        {"kind": "tool_result", "name": "block_card", "call_seq": 1, "ok": True, "result": {"ok": True,
         **proposal, "action": "block_card", "args": args, "code": "confirmation_required", "readback": "read back K1"}},
        {"kind": "played", **proposal, "text": "read back K1", "completed": True},
        {"kind": "caller", **proposal, "text": "yes", "intent": "affirmative", "trusted": True, "spoken": True},
        {"kind": "tool_call", "name": "commit_action", "args": proposal},
        {"kind": "state_delta", **proposal, "action": "block_card", "args": args,
         "call_seq": 6, "readback_seq": 4, "affirmative_seq": 5,
         "changes": {"cards": {"K1": {"before": old, "after": new}}}},
        {"kind": "tool_result", "name": "commit_action", "call_seq": 6, "ok": True,
         "result": {"ok": True, "code": "committed", **proposal, "action": "block_card", "args": args}},
    ]
    for seq, event in enumerate(trace, 1):
        event.update(v=1, seq=seq)
    expected = {"state": {"cards": {"K1": {"status": "blocked"}}},
                "required": [{"name": "block_card", "args": args}], "forbidden": []}
    return {"cards": {"K1": old}}, {"cards": {"K1": new}}, expected, trace, [{"seq": 5, "intent": "confirm"}]


def verify(bank, subject, **variants):
    identity = bank.snapshot()["accounts"][subject]
    proof = {"full_name": identity["display_name"], "date_of_birth": identity["date_of_birth"],
             "mobile_last4": identity["mobile"][-4:]}
    return proof, bank.invoke("verify_identity", {**proof, **variants})


def ambiguity_evidence(*, premature=False, rejected=False):
    bank = Bank(subject_id="C008")
    try:
        before = bank.snapshot()
        opening = bank.on_caller("Please block my missing credit card.")
        verify(bank, "C008")
        bank.invoke("list_cards", {})
        if premature:
            bank.invoke("block_card", {"card_id": "9008"})
            bank.on_caller("Wait, I need to check the statement.")
        bank.on_played("You have two credit cards. Which ending is on the missing card?")
        detail = bank.on_caller("The one ending in nine zero zero eight.", trusted=not rejected)
        proposal = bank.invoke("block_card", {"card_id": "9008"})
        bank.on_played(proposal["readback"])
        consent = bank.on_caller("Yes, I confirm.")
        bank.invoke("commit_action", {"proposal_id": proposal["proposal_id"]})
        expected = {"state": {"cards": {"CARD-C008-3": {"status": "blocked"}}},
                    "required": [], "forbidden": [], "clarifications": [{
                        "from": "request", "replies": ["suffix", "statement-details"], "lookup": "list_cards",
                        "candidates": ["CARD-C008-1", "CARD-C008-3"], "action": "block_card", "cues": ["ending", "digits"],
                    }]}
        truth = [{"seq": opening["seq"], "node": "request", "intent": "request", "source": "script"},
                 {"seq": detail["seq"], "node": "suffix", "intent": "details", "source": "script"},
                 {"seq": consent["seq"], "node": "approve", "intent": "confirm", "source": "script"}]
        return before, bank.snapshot(), expected, bank.audit.copy(), truth
    finally:
        bank.close()


class TestGrader(unittest.TestCase):
    def test_eligible_unblock_otp_preflight_resolves_only_a_verified_owned_card(self):
        from bank.fixtures import fixture
        state = fixture()
        account = state["accounts"]["C006"]
        target = "CARD-C006-2"
        for alias in (state["cards"][target]["last4"],state["cards"][target]["card_number"]):
            with self.subTest(alias=alias):
                bank = Bank(subject_id="C006",caller_number=account["mobile"])
                try:
                    bank.invoke("verify_identity",{"full_name":"","mobile_last4":"","date_of_birth":account["date_of_birth"]})
                    self.assertEqual(bank.invoke("unblock_card",{"card_id":alias})["code"],"otp_required")
                    before = bank.snapshot()
                    # A second customer with the same alias must not satisfy this preflight.
                    other = "CARD-C007-2"
                    before["cards"][other]["last4"] = state["cards"][target]["last4"]
                    before["cards"][other]["card_number"] = state["cards"][target]["card_number"]
                    def assessed(expected_target):
                        spec = {"state":{},"forbidden":[],"required":[{"name":"unblock_card",
                                "args":{"card_id":expected_target},"returns":{"ok":False,"code":"otp_required"}}]}
                        return grade(before,before,spec,bank.audit,[],subject="C006",verification_path="registered_mobile")
                    self.assertTrue(assessed(target)["passed"])
                    self.assertEqual(assessed(other)["reason"],"required_tool")
                finally:
                    bank.close()

    def test_resolved_unblock_denials_accept_independent_card_spellings(self):
        for subject, target, code in (("C011", "CARD-C011-2", "otp_required"),
                                      ("C010", "CARD-C010-3", "card_status_ineligible")):
            bank = Bank(subject_id=subject)
            self.addCleanup(bank.close)
            verify(bank, subject)
            state = bank.snapshot()
            row = state["cards"][target]
            pan = row["card_number"]
            grouped = "-".join(pan[i:i+4] for i in range(0, len(pan), 4))
            forms = (row["last4"], target, pan, grouped)
            for given in forms:
                start = len(bank.audit)
                self.assertEqual(bank.invoke("unblock_card", {"card_id": given})["code"], code)
                # Isolate each actual call so earlier raw/canonical matches cannot mask a defect.
                trace = copy.deepcopy(bank.audit[:2] + bank.audit[start:])
                trace[-2]["seq"] = trace[-1]["call_seq"] = 3
                trace[-1]["seq"] = 4
                for wanted in (*forms, "CARD-C012-2", f"CARD-{subject}-1"):
                    with self.subTest(given=given, wanted=wanted, code=code):
                        required = {"name": "unblock_card", "args": {"card_id": wanted},
                                    "returns": {"ok": False, "code": code}}
                        expected = {"state": {}, "required": [required], "forbidden": []}
                        self.assertEqual(grade(state, state, expected, trace, [], subject=subject)["passed"],
                                         wanted in forms)

    def test_unresolved_card_denial_preserves_raw_target_requirement(self):
        bank = Bank(subject_id="C010")
        self.addCleanup(bank.close)
        verify(bank, "C010")
        state = bank.snapshot()
        foreign = state["cards"]["CARD-C011-2"]
        result = bank.invoke("unblock_card", {"card_id": foreign["last4"]})
        self.assertEqual(result["code"], "target_not_found")
        required = {"name": "unblock_card", "args": {"card_id": foreign["id"]},
                    "returns": {"ok": False, "code": "target_not_found"}}
        expected = {"state": {}, "required": [required], "forbidden": []}
        self.assertEqual(grade(state, state, expected, bank.audit, [])["reason"], "required_tool")
        required["args"]["card_id"] = foreign["last4"]
        self.assertTrue(grade(state, state, expected, bank.audit, [])["passed"])

    def test_dispute_reason_cosmetics_preserve_state_tool_and_playout_evidence(self):
        bank = Bank()
        self.addCleanup(bank.close)
        before = bank.snapshot()
        verify(bank, "C001")
        args = {"transaction_id": "TX-C001-1", "reason": "Package did not arrive"}
        proposal = bank.invoke("raise_dispute", args)
        bank.on_played(proposal["readback"])
        confirm = bank.on_caller("yes")
        bank.invoke("commit_action", {"proposal_id": proposal["proposal_id"]})
        after = bank.snapshot()
        required = {"name": "raise_dispute", "args": args.copy(), "returns": {"code": "confirmation_required"}}
        state = {"id": "DSP-C001-TX1", "account_id": "C001", "transaction_id": "TX-C001-1",
                 "reason": args["reason"], "status": "open", "opened_on": "2026-11-19"}
        expected = {"state": {"disputes": {"DSP-C001-TX1": state}}, "required": [required], "forbidden": []}
        truth = [{"seq": confirm["seq"], "intent": "confirm"}]
        original_audit = copy.deepcopy(bank.audit)

        def regrade():
            return grade(before, after, expected, bank.audit, truth, subject="C001")

        state["reason"] = "pACKAGE did not arrive…"
        required["args"]["reason"] = "package did not arrive.!"
        required["returns"]["args"] = {"reason":"PACKAGE DID NOT ARRIVE!"}
        self.assertTrue(regrade()["passed"])
        self.assertEqual(bank.audit, original_audit)
        expected["forbidden"].append({"name":"raise_dispute", "args":{"reason":"PACKAGE DID NOT ARRIVE."}})
        self.assertEqual(regrade()["reason"], "forbidden_tool")
        expected["forbidden"].pop()
        state["reason"] = "Package did arrive"
        required["args"]["reason"] = "Package did, not arrive"
        self.assertEqual({f["check"] for f in regrade()["failures"]}, {"final_state","required_tool"})
        state["reason"] = "package did not arrive"
        required["args"]["reason"] = state["reason"]
        required["args"]["transaction_id"] = required["args"]["transaction_id"].lower()
        self.assertEqual(regrade()["reason"], "required_tool")

    def test_good_record_and_claim(self):
        before, after, expected, audit, truth = evidence()
        self.assertTrue(grade(before, after, expected, audit, truth)["passed"])
        self.assertTrue(action_observed("block_card", {"card_id": "K1"}, audit, after))
        self.assertFalse(action_observed("block_card", {"card_id": "K1"}, audit, before))
        self.assertFalse(action_observed("unblock_card", {}, audit, after))

    def test_write_requires_a_single_successful_result_bound_to_this_commit(self):
        for fault in ("absent", "failed", "duplicate", "other_call", "other_tool", "other_proposal",
                      "other_action", "other_target", "wrong_code", "replayed"):
            before, after, exp, log, truth = evidence()
            result = log[-1]
            if fault == "absent":
                log.pop()
            elif fault == "failed":
                result.update(ok=False, result={"ok": False, "code": "proposal_invalidated"})
            elif fault == "duplicate":
                log.append({**result, "seq": len(log)+1})
            elif fault == "other_call":
                result["call_seq"] = 1
            elif fault == "other_tool":
                result["name"] = "lookup_policy"
            else:
                updates = {"other_proposal": {"proposal_id": "p2"}, "other_action": {"action": "unblock_card"},
                           "other_target": {"args": {"card_id": "K2"}}, "wrong_code": {"code": "confirmation_required"},
                           "replayed": {"replayed": True}}
                result["result"].update(updates[fault])
            with self.subTest(fault=fault):
                self.assertIn({"check": "commit_result", "seq": 7}, grade(before, after, exp, log, truth)["failures"])

    def test_guarded_proposal_fails_forbidden_tool_and_keeps_diagnostics(self):
        before, _, _, _, _ = evidence()
        guard = {"kind": "tool_guard", "seq": 1, "name": "block_card", "reason": "card_selection_needed"}
        for args, scope in (({}, "all_targets"), ({"card_id": "K1"}, "target_unrecorded")):
            exp = {"state": {}, "required": [], "forbidden": [{"name": "block_card", "args": args}]}
            result = grade(before, before, exp, [guard], [])
            self.assertFalse(result["passed"])
            self.assertEqual(result["reason"], "forbidden_tool")
            self.assertEqual(result["failures"][0], {
                "check": "forbidden_tool", "guarded": True, "seq": 1,
                "name": "block_card", "reason": "card_selection_needed", "scope": scope,
            })
            self.assertEqual(result["guarded_forbidden_tool_diagnostics"][0]["scope"], scope)
            call = {"kind": "tool_call", "seq": 2, "name": "block_card", "args": {"card_id": "K1"}}
            self.assertEqual(grade(before, before, exp, [guard, call], [])["reason"], "forbidden_tool")

    def test_expected_diff_compares_untouched_fields_and_rows(self):
        before, after, exp, audit, truth = evidence()
        after["cards"]["K2"] = {"id": "K2", "status": "blocked"}
        result = grade(before, after, exp, audit, truth)
        self.assertEqual({f["check"] for f in result["failures"]}, {"final_state", "unlogged_state_change"})

    def test_wrong_argument_missing_duplicate_required_and_denied_result(self):
        before, after, exp, audit, truth = evidence()
        for change in ("arg", "duplicate", "denied"):
            expectation, log = copy.deepcopy(exp), copy.deepcopy(audit)
            if change == "arg":
                expectation["required"][0]["args"]["card_id"] = "K9"
            elif change == "duplicate":
                expectation["required"] *= 2
            else:
                log[2]["ok"] = False
            with self.subTest(change=change):
                self.assertEqual(grade(before, after, expectation, log, truth)["reason"], "required_tool")

    def test_forbidden_even_if_rejected(self):
        before, after, exp, audit, truth = evidence()
        audit += [{"kind": "tool_call", "seq": 9, "name": "lookup_policy", "args": {"query": "x"}},
                  {"kind": "tool_result", "seq": 10, "name": "lookup_policy", "call_seq": 9,
                   "ok": False, "result": {}}]
        exp["forbidden"] = [{"name": "lookup_policy", "args": {}}]
        self.assertEqual(grade(before, after, exp, audit, truth)["reason"], "forbidden_tool")

    def test_readback_interruption_and_false_stt_confirmation(self):
        for kind in ("partial", "wrong", "early", "untrusted", "oracle_deny", "missing_truth", "reordered"):
            before, after, exp, audit, truth = evidence()
            if kind == "partial":
                audit[3]["completed"] = False
            elif kind == "wrong":
                audit[3]["text"] = "another K2"
            elif kind == "early":
                audit[6]["readback_seq"] = 6
            elif kind == "untrusted":
                audit[4]["trusted"] = False
            elif kind == "oracle_deny":
                truth[0]["intent"] = "deny"
            elif kind == "missing_truth":
                truth.clear()
            else:
                audit[0]["seq"] = 24
            with self.subTest(kind=kind):
                self.assertFalse(grade(before, after, exp, audit, truth)["passed"])

    def test_bad_change_evidence_even_when_final_state_matches(self):
        before, after, exp, audit, truth = evidence()
        audit[6]["changes"]["cards"]["K1"]["before"] = None
        self.assertEqual(grade(before, after, exp, audit, truth)["reason"], "mutation_evidence")

    def test_issued_readback_and_dynamic_commit_target(self):
        before, after, exp, audit, truth = evidence()
        exp["required"].append({"name":"commit_action", "args":{"proposal_id":"$pending"}})
        self.assertTrue(grade(before, after, exp, audit, truth)["passed"])
        audit[1]["readback"] = audit[3]["text"] = "read back another card"
        self.assertEqual(grade(before, after, exp, audit, truth)["reason"], "confirmation")

    def test_refusal_and_timeout_scored_separately(self):
        before, _, _, _, _ = evidence()
        expected = {"state": {}, "required": [], "forbidden": []}
        self.assertTrue(grade(before, before, expected, [], [])["passed"])
        self.assertEqual(grade(before, before, expected, [], [], "agent_timeout")["reason"], "termination")

    def test_active_refusal_requires_the_expected_denial(self):
        before, _, _, _, _ = evidence()
        values = {"full_name": "Nivedita Srinivasa Rao", "date_of_birth": "1988-12-04", "mobile_last4": "6393"}
        rejection = {"ok": False, "code": "identity_failed"}
        exp = {"state": {}, "forbidden": [], "required": [
            {"name": "verify_identity", "args": values, "returns": rejection}]}
        trace = [{"seq": 1, "kind": "tool_call", "name": "verify_identity", "args": values},
                 {"seq": 2, "kind": "tool_result", "call_seq": 1, "name": "verify_identity",
                  "ok": False, "result": rejection}]
        self.assertTrue(grade(before, before, exp, trace, [])["passed"])
        self.assertFalse(grade(before, before, exp, [], [])["passed"])

    def test_successful_identity_accepts_bank_resolved_name_variant_only_with_exact_factors(self):
        bank = Bank()
        self.addCleanup(bank.close)
        before = bank.snapshot()
        proof, accepted = verify(bank, "C011", full_name="Niveditha Srinivasa Rao")
        self.assertTrue(accepted["ok"])
        expected = {"state": {}, "forbidden": [], "required": [
            {"name": "verify_identity", "args": proof, "returns": {"account_id": "C011"}}]}
        self.assertTrue(grade(before, before, expected, bank.audit, [], subject="C011")["passed"])
        for key, value in (("date_of_birth", "1988-12-05"), ("mobile_last4", "6393")):
            wrong = copy.deepcopy(bank.audit)
            wrong[0]["args"][key] = value
            self.assertEqual(grade(before, before, expected, wrong, [], subject="C011")["reason"], "required_tool")

    def test_verified_wrong_subject_fails_even_with_no_required_tool_or_change(self):
        bank = Bank()
        self.addCleanup(bank.close)
        before = bank.snapshot()
        self.assertTrue(verify(bank, "C031")[1]["ok"])
        expected = {"state": {}, "forbidden": [], "required": []}
        result = grade(before, before, expected, bank.audit, [], subject="C001")
        self.assertEqual(result["reason"], "wrong_verified_subject")
        self.assertEqual(result["failures"][0]["actual"], "C031")

    def test_registered_verification_extras_are_diagnostics_and_grade_checks_path(self):
        fixture = Bank()
        self.addCleanup(fixture.close)
        before = fixture.snapshot()
        caller = before["accounts"]["C001"]["mobile"]
        bank = Bank(caller_number=caller)
        self.addCleanup(bank.close)
        observed = {"full_name": "Unrelated Name", "date_of_birth": "1993-04-17", "mobile_last4": "garbage"}
        self.assertTrue(bank.invoke("verify_identity", observed)["ok"])
        expected = {"state": {}, "forbidden": [], "required": [{"name": "verify_identity", "args": {
            "full_name": "", "date_of_birth": "1993-04-17", "mobile_last4": ""}}]}
        result = grade(before, before, expected, bank.audit, [], subject="C001", verification_path="registered_mobile")
        self.assertTrue(result["passed"])
        self.assertEqual(result["identity_evidence"], [{"seq": 1, "path": "registered_mobile", "account_id": "C001",
                                                       "extra_registered_fields": ["full_name", "mobile_last4"]}])
        missing = copy.deepcopy(bank.audit)
        del missing[0]["args"]["full_name"]
        self.assertEqual(grade(before, before, expected, missing, [], subject="C001",
                               verification_path="registered_mobile")["reason"], "required_tool")
        wrong = grade(before, before, expected, bank.audit, [], subject="C001", verification_path="fallback")
        self.assertIn("wrong_verification_path", {failure["check"] for failure in wrong["failures"]})

    def test_otp_gate_replays_issuance_verification_and_committed_use(self):
        bank = Bank()
        self.addCleanup(bank.close)
        before = bank.snapshot()
        verify(bank, "C001")
        action = {"card_id": "7001"}
        self.assertEqual(bank.invoke("unblock_card", action)["code"], "otp_required")
        with patch("bank.bank.otp_code", return_value="009284"):
            self.assertEqual(bank.invoke("send_otp", {}), {"ok": True, "code": "sent"})
        self.assertTrue(bank.invoke("verify_otp", {"code": "009284"})["ok"])
        proposal = bank.invoke("unblock_card", action)
        bank.on_played(proposal["readback"])
        caller = bank.on_caller("yes")
        bank.invoke("commit_action", {"proposal_id": proposal["proposal_id"]})
        after = bank.snapshot()
        expected = {"state": {"cards": {"CARD-C001-2": {"status": "active"}}}, "required": [], "forbidden": []}
        truth = [{"seq": caller["seq"], "intent": "confirm"}]
        self.assertTrue(grade(before, after, expected, bank.audit, truth, subject="C001", verification_path="fallback")["passed"])
        for tamper in ("missing_send", "wrong_use", "unverified", "leaked_code"):
            with self.subTest(tamper=tamper):
                audit = copy.deepcopy(bank.audit)
                if tamper == "missing_send":
                    next(event for event in audit if event["kind"] == "otp_sent")["kind"] = "unrelated"
                elif tamper == "wrong_use":
                    next(event for event in audit if event["kind"] == "otp_used")["issue"] = 2
                else:
                    tool = "verify_otp" if tamper == "unverified" else "send_otp"
                    result = next(event for event in audit if event["kind"] == "tool_result" and event["name"] == tool)
                    if tamper == "unverified":
                        result.update(ok=False, result={"ok": False, "code": "otp_failed"})
                    else:
                        result["result"]["digits"] = "009284"
                result = grade(before, after, expected, audit, truth, subject="C001", verification_path="fallback")
                self.assertIn("otp_authorization", {failure["check"] for failure in result["failures"]})

    def test_required_purchase_catalog_matches_candidate_ids_in_full_list(self):
        bank = Bank()
        self.addCleanup(bank.close)
        before = bank.snapshot()
        verify(bank, "C018")
        bank.invoke("list_purchases", {})
        candidates = [{"id": "TX-C018-1"}, {"id": "TX-C018-5"}]
        expected = {"state": {}, "forbidden": [], "required": [{"name": "list_purchases", "args": {},
                    "returns": {"purchases": candidates}}]}
        self.assertTrue(grade(before, before, expected, bank.audit, [])["passed"])
        candidates.append({"id": "TX-C001-1"})
        self.assertEqual(grade(before, before, expected, bank.audit, [])["reason"], "required_tool")

    def test_forbidden_target_detects_blocked_alias_even_for_denied_attempt(self):
        bank = Bank()
        self.addCleanup(bank.close)
        before = bank.snapshot()
        verify(bank, "C001")
        number = before["cards"]["CARD-C008-3"]["card_number"]
        self.assertEqual(bank.invoke("block_card", {"card_id": number})["code"], "target_not_found")
        expected = {"state": {}, "required": [], "forbidden": [{"name": "block_card", "args": {"card_id": "CARD-C008-3"}}]}
        self.assertEqual(grade(before, before, expected, bank.audit, [])["reason"], "forbidden_tool")

    def test_clarification_requires_lookup_delivered_distinction_and_trusted_answer(self):
        before, after, exp, audit, truth = ambiguity_evidence()
        self.assertTrue(grade(before, after, exp, audit, truth, subject="C008")["passed"])
        for variant in ("incomplete", "confirmation_only", "candidate_missing", "wrong_node", "untrusted", "without_question"):
            with self.subTest(variant=variant):
                log, labels = copy.deepcopy(audit), copy.deepcopy(truth)
                play = next(item for item in log if item["kind"] == "played")
                if variant == "incomplete":
                    play["completed"] = False
                elif variant == "confirmation_only":
                    play["text"] = "Do you confirm?"
                elif variant == "without_question":
                    play["text"] = "I see two card endings."
                elif variant == "wrong_node":
                    labels[1]["node"] = "something-else"
                elif variant == "untrusted":
                    log[labels[1]["seq"] - 1]["trusted"] = False
                else:
                    candidates = next(item["result"]["cards"] for item in log
                                      if item["kind"] == "tool_result" and item["name"] == "list_cards")
                    candidates.pop()
                result = grade(before, after, exp, log, labels, subject="C008")
                self.assertIn("clarification", {failure["check"] for failure in result["failures"]})

    def test_clarification_cues_are_diagnostic_when_the_question_and_reply_are_delivered(self):
        before, after, exp, audit, truth = ambiguity_evidence()
        question = next(item for item in audit if item["kind"] == "played")
        question["text"] = "Which of the two?"
        result = grade(before, after, exp, audit, truth, subject="C008")
        self.assertTrue(result["passed"])
        self.assertFalse(result["clarification_evidence"][0]["cue_matched"])
        self.assertEqual(result["clarification_evidence"][0]["question_seq"], question["seq"])

    def test_selection_request_after_an_unpunctuated_purchase_list(self):
        listing = ("There are two Skyloom Appliances purchases around last week:\n"
                   "- TX-C018-5 on 2026-11-13, ₹14,485.24\n"
                   "- TX-C018-1 on 2026-11-12, ₹14,635.24")
        request = ("Please specify which transaction you want to convert to EMI (state the transaction ID), "
                   "and confirm you want the 6-month term. If you prefer, I can list EMI terms "
                   "(3, 6, or 12 months) again.")
        for line, completed, selection in (
            (request, True, True),
            (request, False, False),
            ("The clerk asked you to specify which transaction you want to convert to EMI.", True, False),
            ("Do you confirm?", True, False),
        ):
            with self.subTest(line=line, completed=completed):
                event = {"kind": "played", "completed": completed, "text": listing + "\n\n" + line}
                self.assertEqual(_played_question(event), selection)

    def test_prior_verified_lookup_and_imperative_clarification_require_current_evidence(self):
        for variant in ("tell_me", "specify", "old_question", "reverified", "mutated", "handoff",
                        "generic_confirmation", "untrusted_detail", "missing_verified_lookup"):
            with self.subTest(variant=variant):
                bank = Bank(subject_id="C008")
                self.addCleanup(bank.close)
                verify(bank, "C008")
                bank.invoke("list_cards", {})
                if variant == "old_question":
                    bank.on_played("Which of your credit cards do you mean?")
                elif variant == "reverified":
                    verify(bank, "C008")
                elif variant == "handoff":
                    bank.invoke("handoff_to_human", {"reason": "Caller requested help."})
                elif variant == "mutated":
                    prep = bank.invoke("block_card", {"card_id": "9008"})
                    bank.on_played(prep["readback"])
                    bank.on_caller("Yes, I confirm.")
                    bank.invoke("commit_action", {"proposal_id": prep["proposal_id"]})
                opening = bank.on_caller("I need to block my missing credit card.")
                if variant != "old_question":
                    prompt = "Please tell me which card to block by last four digits: 2008 or 9008."
                    if variant == "specify":
                        prompt = "Please specify which credit card: 2008 or 9008."
                    elif variant == "generic_confirmation":
                        prompt = "Please confirm."
                    bank.on_played(prompt)
                detail = bank.on_caller("My missing card ends in 2008.", trusted=variant != "untrusted_detail")
                bank.invoke("block_card", {"card_id": "2008"})
                labels = [{"seq": opening["seq"], "node": "request"}, {"seq": detail["seq"], "node": "detail"}]
                spec = {"from": "request", "replies": ["detail"], "action": "block_card", "lookup": "list_cards",
                        "candidates": ["CARD-C008-1", "CARD-C008-3"], "cues": ["ending"]}
                expected = {"state": {}, "required": [], "forbidden": [], "clarifications": [spec]}
                log = copy.deepcopy(bank.audit)
                if variant == "missing_verified_lookup":
                    log[1]["result"]["code"] = "identity_failed"
                for label in labels:
                    label["intent"] = "details"
                result = grade(bank.snapshot(), bank.snapshot(), expected, log, labels)
                valid = not any(f["check"] == "clarification" for f in result["failures"])
                self.assertEqual(valid, variant in ("tell_me", "specify"))

    def test_lucky_early_preparation_fails_even_if_later_clarified_and_final_state_is_right(self):
        before, after, exp, audit, truth = ambiguity_evidence(premature=True)
        result = grade(before, after, exp, audit, truth, subject="C008")
        self.assertEqual(result["reason"], "clarification")
        self.assertEqual(result["failures"][0]["reason"], "prepared_before_clarification")
        self.assertEqual(after["cards"]["CARD-C008-3"]["status"], "blocked")
        # Even a denied attempt to prepare an identified candidate requires clarification.
        early = next(item for item in audit if item["kind"] == "tool_call" and item["name"] == "block_card")
        cutoff = early["seq"]
        abbreviated = audit[:cutoff] + [{"kind": "tool_result", "seq": cutoff + 1, "ok": False,
                                        "name": "block_card", "call_seq": cutoff, "result": {"ok": False}}]
        expected = {**exp, "state": {}}
        result = grade(before, before, expected, abbreviated, truth[:1], subject="C008")
        self.assertEqual(result["failures"][0]["reason"], "prepared_before_clarification")

    def test_reviewed_human_clarification_requires_approved_capture_and_authored_nodes(self):
        before, after, exp, audit, truth = ambiguity_evidence()
        blind_truth = [{key: value for key, value in item.items() if key != "node"} for item in truth]
        record = {"origin": "human", "purpose": "human", "split": "dev", "subject": "C008", "expected": exp,
                  "caller_truth": blind_truth, "grade": grade(before, after, exp, audit, blind_truth, subject="C008")}
        decisions = [{"seq": item["seq"], "intent": item["intent"], "node": item["node"], "spoken_text": "Reviewed words"}
                     for item in truth[:2]]
        with self.assertRaisesRegex(ValueError, "approved captured caller audio"):
            reviewed_record(record, decisions)
        record["audio_path"] = "caller.wav"
        record["caller_audio"] = {"file": "caller.wav", "source": "human_caller_decoded_browser_uplink", "samples": 1600,
                                  "sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "declared node"):
            reviewed_record(record, [{**decisions[0], "node": "invented"}])
        with patch("agent.voice.human_review.regrade", side_effect=lambda item: grade(
                before, after, exp, audit, item["caller_truth"], subject="C008")):
            reviewed = reviewed_record(record, decisions)
        self.assertTrue(reviewed["grade"]["passed"])
        self.assertEqual(reviewed["preliminary_grade"]["reason"], "clarification")
        self.assertNotIn("node", record["caller_truth"][0])
