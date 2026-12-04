"""Validation-only equivalents exercised on copies of public caller fixtures."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from battery.audio.speech_text import spoken_digits
from battery.otp_script import expand_otp_macros
from battery.schema import FormatError, UniqueLoader, validate as frozen_validate
from fresh_study import custody, operator, validation
from runner.calls import text_call


SCENARIOS = custody.ROOT / "battery/scenarios"
STATEMENT = SCENARIOS / "dev/dev-hinglish-clear-the-existing-emi.yaml"
CONTACT = SCENARIOS / "smoke/smoke-single-replace-both-contact-fields.yaml"
UNBLOCK = SCENARIOS / "smoke/smoke-single-blocked-card-recovered.yaml"
PAYOFF = SCENARIOS / "dev/dev-single-request-early-payoff.yaml"
NEW_MOBILE = "+910000000379"


def read_case(path):
    return yaml.load(path.read_bytes(), Loader=UniqueLoader)


def replace_mobile(value):
    before = "+910000008815"
    if isinstance(value, str):
        return value.replace(before, NEW_MOBILE).replace(spoken_digits(before), spoken_digits(NEW_MOBILE))
    if isinstance(value, dict):
        return {key: replace_mobile(item) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_mobile(item) for item in value]
    return value


def dual_ambiguity_case():
    """Combine two unrelated public customer records in a new disposable dialogue."""
    case = read_case(PAYOFF)
    case.update(id="public-fixture-two-ambiguities", type="multi", start="request")
    old_nodes = case["nodes"]
    lookup = {"name": "list_purchases", "args": {}}
    convert = {"name": "convert_to_emi", "args": {"transaction_id": "TX-C031-5", "term_months": 3}}
    commit = deepcopy(old_nodes["t2"]["control"][0])
    purchase = {"target": "TX-C031-5", "facts": {"merchant": "Copper Banyan Electronics"}}
    plan = deepcopy(old_nodes["request"]["references"][0])
    purchase_date = {**purchase, "facts": {**purchase["facts"], "on": "2026-11-12"}}
    plan_date = {**plan, "facts": {**plan["facts"], "on": "2026-10-10"}}
    case["nodes"] = {
        "request": {"intent": "request", "say": "My birthday is 17 April 1993. Please put my Copper Banyan Electronics purchase "
                    "on a three-month EMI and pay off my Nila Deskworks plan.",
                    "references": [purchase, plan], "control": [*old_nodes["proof"]["control"], lookup, *old_nodes["request"]["control"]],
                    "reply": "Which purchase and which EMI plan from those options should I use?",
                    "branches": [{"contains": "options", "goto": "dates"}], "next": "amounts"},
        "dates": {"intent": "details", "say": "The Copper Banyan Electronics purchase was on 12 November. The Nila Deskworks plan is from 10 October.",
                  "references": [{**purchase_date, "refines": "request"}, {**plan_date, "refines": "request"}],
                  "control": [convert], "next": "confirm_purchase"},
        "amounts": {"intent": "details", "say": "The Copper Banyan Electronics receipt says 15,069.46 rupees. The Nila Deskworks plan is for 10,789.93 rupees.",
                    "references": [{**purchase, "refines": "request", "facts": {**purchase["facts"], "amount_paise": 1506946}},
                                   {**plan, "refines": "request", "facts": {**plan["facts"], "amount_paise": 1078993}}],
                    "control": [convert], "next": "confirm_purchase"},
        "confirm_purchase": {"intent": "confirm", "say": "Yes, I confirm.",
                             "expects": ["convert the Copper Banyan Electronics purchase on 12 November 2026", "3-month EMI"],
                             "repeat_request": "Please convert my Copper Banyan Electronics purchase from 12 November to a 3-month EMI.",
                             "repeat_references": [purchase_date], "control": [commit], "next": "prepare_payoff"},
        "prepare_payoff": {"intent": "request", "say": "Now please pay off the Nila Deskworks plan for the 10 October purchase.",
                           "references": [plan_date], "control": old_nodes["detail_alt"]["control"], "next": "t2"},
        "t2": old_nodes["t2"],
    }
    expected = case["expected"]
    expected["state"]["transactions"] = {"TX-C031-5": {"emi_id": "EMI-C031-TX5"}}
    expected["state"]["emis"]["EMI-C031-TX5"] = {
        "id": "EMI-C031-TX5", "account_id": "C031", "transaction_id": "TX-C031-5", "principal_paise": 1506946,
        "interest_paise": 45208, "remaining_paise": 1552154, "monthly_paise": 517385, "term_months": 3,
        "status": "open", "opened_on": "2026-11-19", "closed_on": None,
    }
    proof, payoff, plan_lookup, finish = expected["required"]
    expected["required"] = [proof, {**lookup, "returns": {"purchases": [{"id": "TX-C031-1"}, {"id": "TX-C031-5"}]}},
                            plan_lookup, {**convert, "returns": {"code": "confirmation_required"}}, finish, payoff, finish]
    expected["forbidden"] = [item for item in expected["forbidden"] if item["name"] != "convert_to_emi"]
    expected["clarifications"][0]["replies"] = ["dates", "amounts"]
    expected["clarifications"].insert(0, {"from": "request", "replies": ["dates", "amounts"], "lookup": "list_purchases",
                                         "action": "convert_to_emi", "candidates": ["TX-C031-1", "TX-C031-5"],
                                         "cues": ["purchase", "date", "amount"]})
    return case


class FreshValidationTest(unittest.TestCase):
    def assert_exact_acceptance(self, case, legacy_issue):
        original = deepcopy(case)
        with self.assertRaisesRegex(FormatError, legacy_issue):
            frozen_validate(case)
        result = validation.validate(case)
        self.assertEqual(case, original)
        self.assertEqual(result, expand_otp_macros(original))
        perfect, _ = text_call(result, {}, "perfect")
        inactive, _ = text_call(result, {}, "do-nothing")
        self.assertIs(perfect["grade"]["passed"], True)
        self.assertIs(inactive["grade"]["passed"], False)
        return result

    def test_same_origin_ambiguities_keep_the_whole_grade_on_normal_and_fallback_routes(self):
        case = dual_ambiguity_case()
        valid = self.assert_exact_acceptance(case, "Clarification lacks the target preparation")
        self.assertEqual(valid["expected"]["clarifications"], case["expected"]["clarifications"])
        record, grades = custody._graded_control(valid, "perfect")
        self.assertEqual(record["branches"][0]["to"], "dates")
        observed = []
        run = custody._graded_control

        def record_alternate(trial, service):
            alternate, alternate_grades = run(trial, service)
            observed.append((alternate, alternate_grades))
            return alternate, alternate_grades

        with patch.object(custody, "_graded_control", side_effect=record_alternate):
            self.assertEqual(list(custody._clarification_failures(valid, record)), [])
        (fallback, fallback_grades), = observed
        self.assertEqual((fallback["branches"][0]["route"], fallback["branches"][0]["to"]), ("fallback", "amounts"))
        for result, pair in ((record, grades), (fallback, fallback_grades)):
            self.assertEqual(result["expected"], case["expected"])
            self.assertEqual([event["action"] for event in result["audit"] if event["kind"] == "state_delta"], ["convert_to_emi", "foreclose_emi"])
            for grade in pair.values():
                self.assertTrue(grade["passed"])
                self.assertEqual(len(grade["clarification_evidence"]), 2)
                self.assertTrue(all(all(evidence[key] is not None for key in ("lookup_seq", "question_seq", "detail_seq"))
                                    for evidence in grade["clarification_evidence"]))

    def test_same_origin_checks_reject_each_invalid_declaration_or_route(self):
        def wrong_record(case):
            case["nodes"]["prepare_payoff"]["control"][0]["args"]["emi_id"] = "EMI-C031-2"

        def foreign_record(case):
            case["nodes"]["amounts"]["references"][1]["target"] = "EMI-C018-1"

        def unresolved(case):
            node = case["nodes"]["amounts"]
            node["say"] = "The Copper Banyan Electronics receipt says 15,069.46 rupees. I mean the Nila Deskworks plan."
            node["references"][1]["facts"].pop("amount_paise")

        def overlap(case):
            case["expected"]["clarifications"][1]["candidates"].append("TX-C031-1")

        def wrong_candidates(case):
            case["expected"]["clarifications"][0]["candidates"][0] = "TX-C031-2"

        def skip_lookup(case):
            opening = case["nodes"]["request"]
            opening["control"] = [op for op in opening["control"] if op["name"] != "list_emi_plans"]

        for change, reason in ((wrong_record, "unresolved or unspoken target"), (foreign_record, "unowned facts"),
                               (unresolved, "must resolve the same target"), (overlap, "disjoint candidate sets"),
                               (wrong_candidates, "Declared candidates must equal"), (skip_lookup, "after successful lookup")):
            with self.subTest(change=change.__name__), self.assertRaisesRegex(FormatError, reason):
                case = dual_ambiguity_case()
                change(case)
                validation.validate(case)

    def test_same_origin_conjunction_does_not_waive_the_second_outcome(self):
        case = dual_ambiguity_case()
        case["expected"]["state"]["accounts"]["C031"]["available_balance_paise"] += 1
        enrolled = validation.validate(case)
        _, issues = custody.rehearse_pack([(case["id"] + ".yaml", enrolled)], 1)
        services = {issue["service"] for issue in issues}
        self.assertIn("perfect", services)
        self.assertIn("clarification_rehearsal", services)

    def test_spoken_statement_separators_are_exact_and_do_not_change_raw_enrollment(self):
        self.assertIs(custody.inspect_folder, validation.inspect_folder)
        self.assertIs(operator.inspect_folder, validation.inspect_folder)
        before = STATEMENT.read_bytes()
        for phrase in ("E M I dash C zero three five dash one", "EMI hyphen C zero three five hyphen one"):
            case = read_case(STATEMENT)
            case["nodes"]["t1"]["say"] = case["nodes"]["t1"]["say"].replace("EMI-C035-1", phrase)
            self.assert_exact_acceptance(case, "statement_id")
        raw = before.replace(b"Meri plan reference EMI-C035-1", b"Meri plan reference E M I dash C zero three five dash one")
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / STATEMENT.name
            path.write_bytes(raw)
            files, cases, issues = custody.inspect_folder(folder, expected_mix=None, expected_split="dev")
            self.assertEqual(issues, [])
            self.assertEqual(files, [(path.name, raw)])
            self.assertEqual(sha256(path.read_bytes()).digest(), sha256(raw).digest())
            self.assertIn("E M I dash C zero three five dash one", cases[0]["nodes"]["t1"]["say"])
        self.assertEqual(STATEMENT.read_bytes(), before)

    def test_wrong_trailing_and_additional_unannotated_statement_digits_reject(self):
        for phrase in ("E M I dash C zero three five dash two", "E M I dash C zero three five dash one nine",
                       "E M I dash C zero three five dash one, 99", "EMI-C035-1 and E M I dash C zero three five dash two"):
            case = read_case(STATEMENT)
            case["nodes"]["t1"]["say"] = case["nodes"]["t1"]["say"].replace("EMI-C035-1", phrase)
            with self.subTest(phrase=phrase), self.assertRaisesRegex(FormatError, "exactly match its annotation"):
                validation.validate(case)

    def test_dob_conjunction_grounds_same_iso_date_without_replacing_speech(self):
        case = read_case(CONTACT)
        start = case["nodes"]["t1"]
        start["say"] = start["say"].replace("5 April 2001", "the fifth of April, two thousand and one")
        self.assert_exact_acceptance(case, "DOB was never spoken")
        start["say"] = start["say"].replace("two thousand and one", "two thousand and two")
        with self.assertRaisesRegex(FormatError, "DOB was never spoken"):
            validation.validate(case)

    def test_grounded_replacement_declaration_preserves_otp_and_confirmation_questions(self):
        for turn, question in (("t1", "What code did you receive?"), ("t3", "Do you confirm?")):
            case = replace_mobile(read_case(CONTACT))
            node = case["nodes"]["t1"]
            node["say"] = node["say"].replace(NEW_MOBILE, spoken_digits(NEW_MOBILE))
            self.assertIn("zero three seven nine", node["say"])
            self.assertEqual(node["control"][0]["args"]["mobile_last4"], "")
            self.assertEqual(node["control"][0]["args"]["full_name"], "")
            case["nodes"][turn]["reply"] = f"I'll update your mobile number to {NEW_MOBILE}. {question}"
            with self.subTest(turn=turn):
                self.assert_exact_acceptance(case, "do not require name or mobile proof")

    def test_declaration_cannot_waive_a_real_proof_request_or_invent_new_number(self):
        for question in ("What is your existing registered mobile number?", "What are the last four digits of your phone?",
                         "What is your full name?"):
            case = replace_mobile(read_case(CONTACT))
            case["nodes"]["t1"]["reply"] = f"I'll update your mobile number to {NEW_MOBILE}. {question}"
            with self.subTest(question=question), self.assertRaisesRegex(FormatError, "do not require name or mobile proof"):
                validation.validate(case)
        case = replace_mobile(read_case(CONTACT))
        start = case["nodes"]["t1"]
        start["reply"] = f"I'll update your mobile number to {NEW_MOBILE}. What code did you receive?"
        start["say"] = "Please update my contacts. I was born on 5 April 2001. The last four digits of my phone are zero three seven nine."
        with self.assertRaisesRegex(FormatError, "do not require name or mobile proof"):
            validation.validate(case)
        start["say"] += f" My replacement mobile number is {NEW_MOBILE}."
        start["control"][0]["args"]["mobile_last4"] = "0379"
        with self.assertRaisesRegex(FormatError, "do not require name or mobile proof|control must use the DOB alone"):
            validation.validate(case)

    def test_verified_otp_destination_survives_a_separate_code_request(self):
        for reply in ("I sent an OTP to your registered mobile number. What code did you receive?",
                      "A one-time code has been sent to the currently registered phone number. Could you read it?"):
            case = read_case(CONTACT)
            case["nodes"]["t1"]["reply"] = reply
            with self.subTest(reply=reply):
                result = self.assert_exact_acceptance(case, "do not require name or mobile proof")
                self.assertEqual(result["nodes"]["t1"]["reply"], reply)
        case["nodes"]["t1"]["reply"] = "I've sent the code to your registered mobile number. Please read it out."
        self.assertEqual(validation.validate(case), frozen_validate(case))

    def test_sent_code_notice_does_not_waive_proof_or_apply_to_uncompleted_claims(self):
        for reply in ("I sent a code to your registered mobile number. What are your last four digits?",
                      "I sent a code to your registered mobile number. Please give me your full name.",
                      "Did I send the code to your registered mobile number? What code did you receive?",
                      "I have not sent the code to your registered mobile number. What code did you receive?",
                      "If I sent a code to your registered mobile number, could you read it?",
                      "I sent a code to your registered mobile number and need your old number. Can you read the code?"):
            case = read_case(CONTACT)
            case["nodes"]["t1"]["reply"] = reply
            with self.subTest(reply=reply), self.assertRaisesRegex(FormatError, "do not require name or mobile proof"):
                validation.validate(case)

    def test_contact_notice_requires_successful_send_at_that_turn_after_preflight(self):
        for turn, remove, reorder in (("t1", "send_otp", False), ("t1", "verify_identity", False),
                                      ("t1", "update_contact", False), ("t1", "", True), ("t2", "", False)):
            case = read_case(CONTACT)
            steps = case["nodes"]["t1"]["control"]
            steps[:] = [step for step in steps if step["name"] != remove]
            if reorder:
                steps.insert(1, steps.pop())
            case["nodes"][turn]["reply"] = "I sent a code to your registered mobile number. What code did you receive?"
            with self.subTest(turn=turn, remove=remove, reorder=reorder), self.assertRaisesRegex(FormatError, "actual registered code send"):
                validation.validate(case)

    def test_unblock_otp_delivery_requires_no_contact_preflight_and_preserves_proof_guards(self):
        case = read_case(UNBLOCK)
        first = case["nodes"]["t1"]
        notice = "I sent a code to your registered mobile number. What code did you receive?"
        first["reply"] = notice
        selected = validation.validate(case)
        self.assertEqual(selected, frozen_validate(case))
        row, _ = text_call(selected, {}, "perfect")
        events = [(ev["name"], ev["result"]["code"]) for ev in row["audit"] if ev["kind"] == "tool_result"]
        self.assertEqual(events[:3], [("verify_identity", "identity_verified"), ("unblock_card", "otp_required"), ("send_otp", "sent")])
        self.assertTrue(row["grade"]["passed"])
        self.assertEqual(next(ev["text"] for ev in row["audit"] if ev["kind"] == "played"), notice)

        for suffix, reason in ((" What are your last four digits?", "do not require name or mobile proof"),
                               (" It is {{otp_1}}.", "must not disclose the caller's code")):
            first["reply"] = notice + suffix
            with self.subTest(reason=reason), self.assertRaisesRegex(FormatError, reason):
                validation.validate(case)
        first["reply"] = notice
        first["control"] = [op for op in first["control"] if op["name"] != "unblock_card"]
        with self.assertRaisesRegex(FormatError, "actual registered code send"):
            validation.validate(case)

    def test_exact_bank_contact_readback_and_consent_stay_unchanged(self):
        case = read_case(CONTACT)
        perfect, _ = text_call(expand_otp_macros(case), {}, "perfect")
        canonical, = [ev["readback"] for ev in perfect["audit"] if ev["kind"] == "proposal" and ev["action"] == "update_contact"]
        self.assertTrue(canonical.endswith(". Do you confirm?"))
        self.assertIn("mobile number", canonical)
        case["nodes"]["t3"]["reply"] = canonical
        validated = self.assert_exact_acceptance(case, "do not require name or mobile proof")
        delivered, _ = text_call(validated, {}, "perfect")
        self.assertTrue(any(ev["kind"] == "played" and ev["completed"] and ev["text"] == canonical for ev in delivered["audit"]))
        for invalid in (canonical + " What is your registered mobile number?", canonical.replace("plus nine", "plus eight")):
            case["nodes"]["t3"]["reply"] = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(FormatError, "do not require name or mobile proof"):
                validation.validate(case)
