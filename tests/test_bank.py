from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bank import ACCOUNT_COUNT, Bank, FROZEN_DATE, TOOL_SCHEMAS, snapshot_delta
from bank.otp import OTHER_NUMBER, otp_candidate, otp_code, spoken_digits
from bank.tools import OTP_ACTIONS


def _verify(bank, subject="C001", **overrides):
    account = bank.snapshot()["accounts"][subject]
    factors = {"full_name": account["display_name"], "date_of_birth": account["date_of_birth"],
               "mobile_last4": account["mobile"][-4:]}
    return bank.invoke("verify_identity", {**factors, **overrides})


def _commit(bank, proposal):
    return bank.invoke("commit_action", {"proposal_id": proposal["proposal_id"]})


def _grant_otp(bank, action="unblock_card", args=None):
    if args is None:
        args = {"card_id": "7001"}
    start = bank.invoke(action, args)
    if start != {"ok": False, "code": "otp_required"}:
        raise AssertionError(start)
    sent = bank.invoke("send_otp", {})
    if sent != {"ok": True, "code": "sent"}:
        raise AssertionError(sent)
    code = bank.phone_messages[-1]["code"]
    check = bank.invoke("verify_otp", {"code": code})
    if check != {"ok": True, "code": "otp_verified"}:
        raise AssertionError(check)
    return code


class BankTests(unittest.TestCase):
    def setUp(self):
        book = {f"C{number:03d}": tuple(otp_candidate(f"C{number:03d}", issue) for issue in (1, 2))
                for number in range(1, 51)}
        codebook = patch("bank.otp._approved_codes", return_value=book)
        codebook.start()
        self.addCleanup(codebook.stop)
        self.bank = self.make_bank()

    def make_bank(self, **kwargs):
        bank = Bank(**kwargs)
        self.addCleanup(bank.close)
        return bank

    def test_observed_hindi_spelling_still_requires_exact_reply_and_completed_playout(self):
        alias = "हां कर दीजिए."
        unrelated = ("Hang kartu dia?", "Hong Kardigiah", "Hongkar. Hongkar.", "DGS.", "Hangker Dong.",
                     "Hungkar dough.", "Hunker dough.", "Hungarville.", "10.", "Hocker, BGA.", "حاجی", "Hi, g.")
        invalid = unrelated + ("", "no", "yes, cancel it", "नहीं, हां कर दीजिए", "हां कर दीजिए मत",
                               "हां कर दीजिए बाद में", "हां", "हां जी")
        cases = [(text, True, True, False) for text in invalid]
        cases.extend([(alias, False, True, False), (alias, True, False, False), (alias, True, True, True)])
        for text, played, trusted, should_commit in cases:
            with self.subTest(reply=text, played=played, trusted=trusted):
                bank = self.make_bank()
                _verify(bank)
                proposal = bank.invoke("block_card", {"card_id":"2001"})
                before = bank.snapshot()
                bank.on_played(proposal["readback"], completed=played)
                bank.on_caller(text, trusted=trusted)
                self.assertEqual(_commit(bank, proposal)["code"] == "committed", should_commit)
                self.assertEqual(bank.snapshot() != before, should_commit)

    def propose(self, name="block_card", args=None):
        if args is None:
            args = {"card_id": "2001"}
        proposal = self.bank.invoke(name, args)
        self.assertEqual(proposal["code"], "confirmation_required")
        return proposal

    def apply_action(self, name, args):
        if name in OTP_ACTIONS:
            _grant_otp(self.bank, name, args)
        before = self.bank.snapshot()
        proposal = self.propose(name, args)
        self.assertEqual(self.bank.snapshot(), before)
        self.bank.on_played(proposal["readback"])
        self.bank.on_caller("Yes, please.")
        self.assertEqual(_commit(self.bank, proposal)["code"], "committed")
        delta = snapshot_delta(before, self.bank.snapshot())
        commit = next(event for event in reversed(self.bank.audit) if event["kind"] == "state_delta")
        self.assertEqual(commit["changes"], delta)
        self.assertEqual(commit["args"], proposal["args"])
        self.assertLess(commit["readback_seq"], commit["affirmative_seq"])
        self.assertLess(commit["affirmative_seq"], commit["call_seq"])
        return delta

    def test_seed_and_rows_are_stable(self):
        baseline = self.bank.snapshot()
        self.assertEqual(len(baseline["accounts"]), ACCOUNT_COUNT)
        self.assertEqual(baseline, self.make_bank().snapshot())
        self.assertNotEqual(baseline, self.make_bank(seed=2).snapshot())
        self.assertEqual(snapshot_delta(baseline, baseline), {})
        numbers = {row["card_number"] for row in baseline["cards"].values()}
        self.assertEqual(len(numbers), len(baseline["cards"]))
        for number in numbers:
            digits = [int(digit) for digit in reversed(number)]
            checksum = sum(sum(map(int, str(digit * (2 if position % 2 else 1))))
                           for position, digit in enumerate(digits))
            self.assertEqual(len(digits), 16)
            self.assertNotEqual(checksum % 10, 0)
        for subject in baseline["accounts"]:
            self.assertEqual({row["card_type"] for row in baseline["cards"].values() if row["account_id"] == subject},
                             {"credit", "debit"})

    def test_identity_is_scoped_and_locks(self):
        for factors, expected in (({"full_name": "Unrelated Fictional Name"}, "identity_failed"),
                                  ({"date_of_birth": "1993-02-28"}, "identity_failed"),
                                  ({"mobile_last4": "4817"}, "identity_locked"), ({}, "identity_locked")):
            self.assertEqual(_verify(self.bank, **factors), {"ok": False, "code": expected})
        self.assertEqual(self.bank.invoke("get_balance", {})["code"], "identity_required")

    def test_incomplete_or_malformed_identity_does_not_consume_attempts(self):
        account = self.bank.snapshot()["accounts"]["C001"]
        proof = {"full_name": account["display_name"], "date_of_birth": account["date_of_birth"],
                 "mobile_last4": account["mobile"][-4:]}
        malformed = ({}, {"full_name": proof["full_name"]}, {**proof, "date_of_birth": "1993-02-30"},
                     {**proof, "date_of_birth": "April 17"}, {**proof, "mobile_last4": "481"},
                     {**proof, "full_name": "..."}, {**proof, "mobile_last4": 4816})
        for arguments in malformed:
            with self.subTest(arguments=arguments):
                self.assertEqual(self.bank.invoke("verify_identity", arguments), {"ok": False, "code": "invalid_arguments"})
        for code in ("identity_failed", "identity_failed", "identity_locked"):
            self.assertEqual(_verify(self.bank, mobile_last4="4817")["code"], code)

    def test_identity_uses_whole_directory_and_failed_reverification_revokes_proof(self):
        bank = self.make_bank(subject_id="C001")
        one, peer = (bank.snapshot()["accounts"][key] for key in ("C001", "C031"))
        self.assertEqual((one["date_of_birth"], one["mobile"][-4:]), (peer["date_of_birth"], peer["mobile"][-4:]))
        self.assertEqual(_verify(bank, "C031"), {"ok": True, "code": "identity_verified", "account_id": "C031",
                                                  "verification_path": "fallback"})
        self.assertEqual(bank.invoke("get_balance", {})["available_balance_paise"], peer["available_balance_paise"])
        self.assertEqual(bank.invoke("block_card", {"card_id": "2001"})["code"], "target_not_found")
        proposal = bank.invoke("block_card", {"card_id": "2031"})
        bank.on_played(proposal["readback"])
        bank.on_caller("yes")
        self.assertEqual(_verify(bank, "C001"), {"ok": False, "code": "identity_failed"})
        self.assertEqual(bank.invoke("list_cards", {})["code"], "identity_required")
        self.assertEqual(_verify(bank, "C031")["account_id"], "C031")
        self.assertEqual(_commit(bank, proposal)["code"], "proposal_invalidated")

    def test_fallback_name_uses_normalized_ordered_component_evidence(self):
        full_width = "ＮＩＶＥＤＩＴＡ—ＳＲＩＮＩＶＡＳＡＲＡＯ"
        accepted = [("C011", full_width), ("C011", "Niveditha Srinivasa Rao"),
                    ("C021", "ChithraRadhakrishnanPillai"), ("C007", "Rupal Hitesh"),
                    ("C025", "Pradip Chakrabordi"), ("C004", "Rina Arginsen"),
                    ("C050", "Arshdeep Kor Ahluwalia"), ("C050", "Arsh Deepakhor Ahluwalia")]
        for subject, name in accepted:
            with self.subTest(subject=subject, name=name):
                self.assertEqual(_verify(self.make_bank(), subject, full_name=name)["account_id"], subject)
        for subject, subset in (("C011", "Nivedita Rao"), ("C011", "Nivedita Raxo"),
                                ("C021", "Chithra Pillai"), ("C018", "Krishnamurthy"),
                                ("C007", "Rupal"), ("C007", "Rupal Khan Zaveri"),
                                ("C011", "Nivedita Shankar Rao"), ("C011", "Mivedita Shankar Rax")):
            with self.subTest(subject=subject, subset=subset):
                self.assertEqual(_verify(self.make_bank(), subject, full_name=subset), {"ok": False, "code": "identity_failed"})
        leading = self.make_bank()
        self.assertEqual(_verify(leading, "C009", mobile_last4="745")["code"], "invalid_arguments")
        self.assertEqual(_verify(leading, "C009")["account_id"], "C009")
        for change in ({"date_of_birth":"1990-10-28"}, {"mobile_last4":"9164"}):
            self.assertEqual(_verify(self.make_bank(), "C007", full_name="Rupal Hitesh", **change)["code"], "identity_failed")

    def test_fallback_name_margin_considers_even_records_with_different_proof(self):
        proof = {"full_name":"Mona Debbie Chuck", "date_of_birth":"1992-11-28", "mobile_last4":"5291"}
        bank = self.make_bank()
        self.assertEqual(bank.invoke("verify_identity", proof)["account_id"], "C020")
        ambiguous = self.make_bank()
        ambiguous._db.execute("UPDATE accounts SET display_name = ? WHERE id = 'C021'", ("Mona Debbi Chuuk",))
        self.assertEqual(ambiguous.invoke("verify_identity", proof), {"ok":False, "code":"identity_failed"})

    def test_multiple_qualifying_names_fail_generically_and_preserve_combining_marks(self):
        name = self.bank.snapshot()["accounts"]["C001"]["display_name"]
        self.bank._db.execute("UPDATE accounts SET display_name = ? WHERE id = 'C031'", (name,))
        self.assertEqual(_verify(self.bank), {"ok": False, "code": "identity_failed"})
        self.assertEqual(self.bank.invoke("list_emi_plans", {})["code"], "identity_required")
        from bank.bank import _name_components
        self.assertEqual(_name_components("किशोरी—देवी"), ["किशोरी", "देवी"])

    def test_get_balance_does_not_expose_proof_factors_or_mutate(self):
        before = self.bank.snapshot()
        self.assertEqual(self.bank.invoke("get_balance", {})["code"], "identity_required")
        self.assertEqual(_verify(self.bank), {"ok": True, "code": "identity_verified", "account_id": "C001",
                                              "verification_path": "fallback"})
        result = self.bank.invoke("get_balance", {})
        self.assertEqual(result["currency"], "INR")
        self.assertEqual(result["available_balance_paise"], before["accounts"]["C001"]["available_balance_paise"])
        self.assertEqual(self.bank.snapshot(), before)

    def test_registered_caller_id_is_transport_scoped_and_dob_only(self):
        accounts = self.bank.snapshot()["accounts"]
        old_number = accounts["C031"]["mobile"]
        bank = self.make_bank(subject_id="C001", caller_number=old_number)
        self.assertEqual(bank.incoming_path, "registered_mobile")
        self.assertNotIn(OTHER_NUMBER, {row["mobile"] for row in accounts.values()})
        good = {"full_name": "", "date_of_birth": accounts["C031"]["date_of_birth"], "mobile_last4": ""}
        for invalid in ({**good, "caller_number": accounts["C001"]["mobile"]}, {"date_of_birth": good["date_of_birth"]},
                        {**good, "date_of_birth": "impossible"}, {**good, "full_name": None}):
            self.assertEqual(bank.invoke("verify_identity", invalid)["code"], "invalid_arguments")
        with_extra = {**good, "full_name": "Unrelated Name", "mobile_last4": "1111"}
        expected = {"ok": True, "code": "identity_verified", "account_id": "C031", "verification_path": "registered_mobile"}
        self.assertEqual(bank.invoke("verify_identity", with_extra), expected)
        self.assertEqual(bank.invoke("verify_identity", good), expected)
        self.assertEqual(bank.invoke("get_balance", {})["account_id"], "C031")
        for code in ("identity_failed", "identity_failed", "identity_locked"):
            self.assertEqual(bank.invoke("verify_identity", {**good, "date_of_birth": "2000-01-01"})["code"], code)

    def test_unknown_incoming_number_needs_full_fallback_factors(self):
        bank = self.make_bank(caller_number=OTHER_NUMBER)
        self.assertEqual(bank.incoming_path, "fallback")
        answer = {"full_name": "", "date_of_birth": "1993-04-17", "mobile_last4": ""}
        self.assertEqual(bank.invoke("verify_identity", answer)["code"], "invalid_arguments")
        self.assertEqual(bank.invoke("get_balance", {})["code"], "identity_required")
        self.assertEqual(_verify(bank)["verification_path"], "fallback")

    def test_block_card_and_deny_other_account(self):
        args = {"card_id": "CARD-C002-1"}
        self.assertEqual(self.bank.invoke("block_card", args)["code"], "identity_required")
        _verify(self.bank)
        self.assertEqual(self.bank.invoke("block_card", args)["code"], "target_not_found")
        delta = self.apply_action("block_card", {"card_id": "2001"})
        self.assertEqual(delta["cards"]["CARD-C001-1"]["after"]["status"], "blocked")
        self.assertEqual(self.bank.invoke("block_card", {"card_id": "2001"})["code"], "card_status_ineligible")

    def test_cards_lookup_and_full_statement_number_binding(self):
        _verify(self.bank, "C008")
        result = self.bank.invoke("list_cards", {})
        self.assertEqual(result, {"ok": True, "code": "cards_listed", "cards": [
            {"id": "CARD-C008-1", "card_type": "credit", "last4": "2008", "status": "active"},
            {"id": "CARD-C008-2", "card_type": "debit", "last4": "7008", "status": "active"},
            {"id": "CARD-C008-3", "card_type": "credit", "last4": "9008", "status": "active"},
        ]})
        number = self.bank.snapshot()["cards"]["CARD-C008-3"]["card_number"]
        other = self.bank.snapshot()["cards"]["CARD-C001-1"]["card_number"]
        self.assertEqual(self.bank.invoke("block_card", {"card_id": other})["code"], "target_not_found")
        proposal = self.propose("block_card", {"card_id": f"{number[:4]} {number[4:8]}-{number[8:]}"})
        self.assertEqual(proposal["args"], {"card_id": "CARD-C008-3"})
        self.assertEqual(proposal["readback"],
                         "Please confirm that you want me to block the credit card ending in nine zero zero eight. Do you confirm?")

    def test_unblock_card_checks_status(self):
        _verify(self.bank)
        self.assertEqual(self.bank.invoke("unblock_card", {"card_id": "2001"})["code"], "card_status_ineligible")
        delta = self.apply_action("unblock_card", {"card_id": "CARD-C001-2"})
        self.assertEqual(delta["cards"]["CARD-C001-2"]["after"]["status"], "active")
        retired = self.make_bank(subject_id="C010")
        _verify(retired, "C010")
        self.assertEqual(retired.invoke("unblock_card", {"card_id": "9010"})["code"], "card_status_ineligible")
        self.assertEqual(retired.invoke("send_otp", {}), {"ok": False, "code": "otp_not_requested"})
        self.assertEqual(retired.phone_messages, [])
        self.assertNotIn("otp_sent", {event["kind"] for event in retired.audit})

    def test_purchase_catalog_lists_every_owned_option_and_current_eligibility_facts(self):
        self.assertEqual(self.bank.invoke("list_purchases", {})["code"], "identity_required")
        _verify(self.bank, "C018")
        catalog = self.bank.invoke("list_purchases", {})
        self.assertTrue(catalog["ok"])
        self.assertEqual(catalog["code"], "purchases_listed")
        self.assertEqual([row["id"][-1] for row in catalog["purchases"]], ["5", "1", "2", "4", "3"])
        by_id = {row["id"]: row for row in catalog["purchases"]}
        self.assertEqual(by_id.keys(), {f"TX-C018-{i}" for i in range(1, 6)})
        self.assertEqual(by_id["TX-C018-1"], {
            "id": "TX-C018-1", "merchant": "Skyloom Appliances", "posted_on": "2026-11-12", "amount_paise": 1463524,
            "card_type": "credit", "card_last4": "2018", "has_dispute": False, "has_emi": False})
        self.assertEqual(by_id["TX-C018-5"]["merchant"], by_id["TX-C018-1"]["merchant"])
        self.assertNotEqual(by_id["TX-C018-5"]["posted_on"], by_id["TX-C018-1"]["posted_on"])
        self.assertTrue(by_id["TX-C018-2"]["has_dispute"])
        self.assertTrue(by_id["TX-C018-4"]["has_emi"])
        self.apply_action("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 6})
        after = next(row for row in self.bank.invoke("list_purchases", {})["purchases"] if row["id"] == "TX-C018-1")
        self.assertTrue(after["has_emi"])

    def test_purchase_catalog_has_no_filter_arguments_or_legacy_tool(self):
        _verify(self.bank, "C018")
        for unexpected in ({"merchant": "Skyloom"}, {"date_from": None}, {"approximate_amount_paise": 1_450_000}):
            self.assertEqual(self.bank.invoke("list_purchases", unexpected), {"ok": False, "code": "invalid_arguments"})
        self.assertEqual(self.bank.invoke("find_purchases", {}), {"ok": False, "code": "unknown_tool"})
        parameters = next(item["function"]["parameters"] for item in TOOL_SCHEMAS
                          if item["function"]["name"] == "list_purchases")
        self.assertEqual(parameters, {"type": "object", "properties": {}, "required": [], "additionalProperties": False})

    def test_emi_lookup_and_readback_identify_plan_without_internal_id(self):
        _verify(self.bank, "C031")
        result = self.bank.invoke("list_emi_plans", {})
        one, two = result["plans"]
        self.assertEqual((one["id"], two["id"]), ("EMI-C031-1", "EMI-C031-2"))
        self.assertEqual(one["merchant"], two["merchant"])
        self.assertNotEqual(one["posted_on"], two["posted_on"])
        reply = self.propose("foreclose_emi", {"emi_id": two["id"]})["readback"]
        self.assertIn("close the 12-month EMI for the Nila Deskworks purchase on 17 September 2026", reply)
        self.assertNotIn(two["id"], reply)

    def test_raise_dispute_requires_eligible_purchase_and_reason(self):
        _verify(self.bank)
        for suffix in (2, 3, 4):
            args = {"transaction_id": f"TX-C001-{suffix}", "reason": "Duplicate"}
            self.assertEqual(self.bank.invoke("raise_dispute", args)["code"], "purchase_not_disputable")
        args = {"transaction_id": "TX-C001-1", "reason": " "}
        self.assertEqual(self.bank.invoke("raise_dispute", args)["code"], "invalid_arguments")
        delta = self.apply_action("raise_dispute", {**args, "reason": "Duplicate"})
        new = delta["disputes"]["DSP-C001-TX1"]
        self.assertEqual(new["after"]["reason"], "Duplicate")
        self.assertEqual(new["after"]["opened_on"], FROZEN_DATE)
        self.assertIsNone(new["before"])

    def test_convert_to_emi_updates_plan_and_purchase(self):
        _verify(self.bank)
        args = {"transaction_id": "TX-C001-1", "term_months": True}
        self.assertEqual(self.bank.invoke("convert_to_emi", args)["code"], "invalid_arguments")
        self.assertEqual(self.bank.invoke("convert_to_emi", {**args, "term_months": 9})["code"], "term_not_supported")
        ineligible = self.bank.invoke("convert_to_emi", {"transaction_id": "TX-C001-2", "term_months": 6})
        self.assertEqual(ineligible["code"], "purchase_not_eligible_for_emi")
        delta = self.apply_action("convert_to_emi", {**args, "term_months": 6})
        self.assertEqual(set(delta), {"transactions", "emis"})
        plan = delta["emis"]["EMI-C001-TX1"]["after"]
        purchase = delta["transactions"]["TX-C001-1"]["after"]
        self.assertEqual(purchase["emi_id"], plan["id"])
        self.assertEqual(plan["interest_paise"], (purchase["amount_paise"] * 6 + 50) // 100)
        self.assertEqual(plan["remaining_paise"], purchase["amount_paise"] + plan["interest_paise"])

    def test_foreclose_emi_debits_once_and_closes(self):
        _verify(self.bank)
        args = {"emi_id": "EMI-C001-1"}
        delta = self.apply_action("foreclose_emi", args)
        plan = delta["emis"][args["emi_id"]]
        balance = delta["accounts"]["C001"]
        self.assertEqual(plan["after"]["remaining_paise"], 0)
        self.assertEqual(plan["after"]["status"], "foreclosed")
        self.assertEqual(balance["before"]["available_balance_paise"] - balance["after"]["available_balance_paise"],
                         plan["before"]["remaining_paise"])
        self.assertEqual(self.bank.invoke("foreclose_emi", args)["code"], "emi_not_open")

    def test_update_contact_keeps_omitted_field_and_checks_fixture_formats(self):
        _verify(self.bank)
        for invalid in ({"email": "unlisted@example.test", "mobile": ""}, {"email": "", "mobile": "+919876543210"}):
            self.assertEqual(self.bank.invoke("update_contact", invalid)["code"], "contact_format_invalid")
        self.assertEqual(self.bank.invoke("send_otp", {})["code"], "otp_not_requested")
        self.assertEqual(self.bank.phone_messages, [])
        args = {"email": "Second@example.invalid", "mobile": ""}
        change = self.apply_action("update_contact", args)["accounts"]["C001"]
        self.assertEqual(change["after"]["email"], "second@example.invalid")
        self.assertEqual(change["after"]["mobile"], change["before"]["mobile"])
        self.assertEqual(self.bank.invoke("update_contact", args)["code"], "contact_unchanged")
        change = self.apply_action("update_contact", {"email": "", "mobile": "+910001234567"})["accounts"]["C001"]
        self.assertEqual(change["after"]["mobile"], "+910001234567")
        self.assertEqual(_verify(self.bank, mobile_last4="4816")["code"], "identity_failed")
        self.assertEqual(_verify(self.bank)["account_id"], "C001")

    def test_deterministic_policy_and_specialist_handoff(self):
        before = self.bank.snapshot()
        found = self.bank.invoke("lookup_policy", {"query": "early EMI payoff"})
        self.assertEqual(found["documents"][0]["doc_id"], "POL-07")
        self.assertEqual(found, self.bank.invoke("lookup_policy", {"query": "early EMI payoff"}))
        missing = self.bank.invoke("lookup_policy", {"query": "astronomy"})
        self.assertEqual(missing, {"ok": True, "code": "no_policy_match", "documents": []})
        self.assertEqual(self.bank.invoke("handoff_to_human", {"reason": ""})["code"], "invalid_arguments")
        accepted = self.bank.invoke("handoff_to_human", {"reason": "Fixture request"})
        self.assertEqual(accepted["code"], "handoff_queued")
        self.assertTrue(accepted["simulated"])
        self.assertEqual(self.bank.snapshot(), before)

    def test_only_completed_exact_readback_and_later_trusted_speech_permit_commit(self):
        _verify(self.bank)
        before = self.bank.snapshot()
        cases = (
            lambda p: self.bank.on_caller("yes"),
            lambda p: self.bank.on_played(p["readback"] + "Thanks."),
            lambda p: self.bank.on_played(p["readback"], completed=False),
            lambda p: (self.bank.on_played(p["readback"]), self.bank.on_caller("yes", trusted=False)),
            lambda p: (self.bank.on_played(p["readback"]), self.bank.on_caller("yes", spoken=False)),
            lambda p: (self.bank.on_played(p["readback"]), self.bank.on_caller("cancel")),
            lambda p: (self.bank.on_played(p["readback"]), self.bank.on_caller("yes, another card")),
            lambda p: (self.bank.on_played(p["readback"]), self.bank.on_caller("yes"), self.bank.on_caller("stop")),
        )
        for invalidate in cases:
            proposal = self.propose()
            self.assertEqual(_commit(self.bank, proposal)["code"], "confirmation_missing")
            invalidate(proposal)
            self.bank.on_caller("yes")
            self.assertEqual(_commit(self.bank, proposal)["code"], "proposal_invalidated")
        self.assertEqual(self.bank.snapshot(), before)

    def test_confirmation_is_scoped_to_one_proposal_and_write_is_idempotent(self):
        _verify(self.bank)
        old = self.propose()
        _grant_otp(self.bank)
        current = self.propose("unblock_card", {"card_id": "7001"})
        self.assertEqual(_commit(self.bank, old)["code"], "proposal_invalidated")
        self.bank.on_played(current["readback"])
        self.assertEqual(_commit(self.bank, current)["code"], "confirmation_missing")
        self.bank.on_caller("Haan ji.")
        with ThreadPoolExecutor(max_workers=2) as pool:
            commits = list(pool.map(lambda _: _commit(self.bank, current), range(2)))
        self.assertEqual(sum(bool(result.get("replayed")) for result in commits), 1)
        self.assertEqual(sum(event["kind"] == "state_delta" for event in self.bank.audit), 1)
        self.assertEqual(sum(event["kind"] == "otp_used" for event in self.bank.audit), 1)

    def test_otp_only_to_current_registered_number_and_grant_consumed_on_commit(self):
        original = self.bank.snapshot()["accounts"]["C011"]["mobile"]
        bank = self.make_bank(subject_id="C011", caller_number=original)
        self.assertEqual(bank.invoke("send_otp", {}), {"ok": False, "code": "identity_required"})
        self.assertEqual(bank.phone_messages, [])
        good = {"full_name": "", "date_of_birth": "1988-12-04", "mobile_last4": ""}
        self.assertTrue(bank.invoke("verify_identity", good)["ok"])
        self.assertEqual(bank.invoke("send_otp", {})["code"], "otp_not_requested")
        new_number = "+910532498251"
        action = {"email": "", "mobile": new_number}
        self.assertEqual(bank.invoke("update_contact", action)["code"], "otp_required")
        sent = bank.invoke("send_otp", {})
        self.assertEqual(sent, {"ok": True, "code": "sent"})
        old_code = otp_code("C011", 1)
        first_delivery = {"to": original, "code": old_code, "issue": 1,
                          "delivery_id": 1, "text": f"Your demo bank one-time code is {old_code}."}
        self.assertEqual(bank.phone_messages, [first_delivery])
        self.assertEqual(bank.invoke("send_otp", {}), sent)
        self.assertEqual(bank.phone_messages, [first_delivery, {**first_delivery, "delivery_id": 2}])
        sms, = [event for event in bank.audit if event["kind"] == "otp_sent"]
        self.assertEqual(set(sms), {"v", "seq", "kind", "issue"})
        resend, = [event for event in bank.audit if event["kind"] == "otp_resent"]
        self.assertEqual(set(resend), {"v", "seq", "kind", "issue", "delivery_id"})
        self.assertEqual((resend["issue"], resend["delivery_id"]), (1, 2))
        self.assertEqual(bank.invoke("verify_otp", {"code": old_code})["code"], "otp_verified")
        old = bank.invoke("update_contact", {**action, "mobile": "+910532498250"})
        bank.on_played(old["readback"], completed=False)
        bank.on_caller("Correction, the ending is two five one.")
        chosen = bank.invoke("update_contact", action)
        self.assertEqual(chosen["code"], "confirmation_required")
        self.assertNotIn("otp_used", {event["kind"] for event in bank.audit})
        bank.on_played(chosen["readback"])
        bank.on_caller("yes")
        result = _commit(bank, chosen)
        self.assertEqual(result["code"], "committed")
        used = next(event for event in bank.audit if event["kind"] == "otp_used")
        self.assertEqual((used["issue"], used["proposal_id"]), (1, chosen["proposal_id"]))
        self.assertEqual(bank.invoke("verify_otp", {"code": old_code})["code"], "otp_not_sent")
        self.assertEqual(bank.invoke("unblock_card", {"card_id": "7011"})["code"], "otp_required")
        self.assertEqual(bank.incoming_path, "registered_mobile")
        self.assertEqual(bank.invoke("verify_identity", good)["verification_path"], "registered_mobile")
        second = _grant_otp(bank, "unblock_card", {"card_id": "7011"})
        self.assertNotEqual(second, old_code)
        second_delivery = bank.phone_messages[-1]
        self.assertEqual((second_delivery["to"], second_delivery["issue"], second_delivery["delivery_id"]),
                         (new_number, 2, 3))
        self.assertEqual(bank.invoke("send_otp", {}), sent)
        self.assertEqual(bank.phone_messages[-1], {**second_delivery, "delivery_id": 4})
        final = bank.invoke("unblock_card", {"card_id": "7011"})
        bank.on_played(final["readback"])
        bank.on_caller("yes")
        self.assertEqual(_commit(bank, final)["code"], "committed")
        self.assertEqual([event["issue"] for event in bank.audit if event["kind"] == "otp_sent"], [1, 2])
        self.assertEqual([event["issue"] for event in bank.audit if event["kind"] == "otp_used"], [1, 2])
        self.assertEqual(bank.invoke("send_otp", {})["code"], "otp_unavailable")

    def test_otp_three_wrong_submissions_lock_separately_across_resends(self):
        _verify(self.bank)
        no_code = self.bank.invoke("verify_otp", {"code": "123456"})
        self.assertEqual(no_code["code"], "otp_not_sent")
        self.assertEqual(self.bank.invoke("unblock_card", {"card_id": "7001"})["code"], "otp_required")
        self.bank.invoke("send_otp", {})
        right = self.bank.phone_messages[0]["code"]
        wrong = "000000" if right != "000000" else "000001"
        for invalid in ("no code", "123", "۱۲۳۴۵۶"):
            self.assertEqual(self.bank.invoke("verify_otp", {"code": invalid})["code"], "invalid_arguments")
        for refusal in ("otp_failed", "otp_failed", "otp_locked"):
            self.assertEqual(self.bank.invoke("send_otp", {})["code"], "sent")
            self.assertEqual(self.bank.invoke("verify_otp", {"code": wrong})["code"], refusal)
        self.assertEqual(self.bank.invoke("send_otp", {})["code"], "otp_locked")
        self.assertEqual(self.bank.invoke("verify_otp", {"code": right})["code"], "otp_locked")
        self.assertEqual(self.bank.invoke("get_balance", {})["code"], "balance")
        self.assertEqual([(m["issue"], m["delivery_id"], m["code"]) for m in self.bank.phone_messages],
                         [(1, delivery_id, right) for delivery_id in range(1, 5)])
        locked = next(event for event in self.bank.audit if event["kind"] == "otp_locked")
        self.assertEqual(set(locked), {"kind", "v", "seq", "issue"})

    def test_otp_candidate_slots_are_non_overlapping_and_digits_keep_zero(self):
        candidates = {otp_candidate(f"C{n:03d}", issue, wave) for n in range(1, 51)
                      for issue in (1, 2) for wave in range(1, 5)}
        self.assertEqual(len(candidates), 400)
        self.assertTrue(all(value.isascii() and value.isdigit() and len(value) == 6 for value in candidates))
        self.assertEqual(spoken_digits("007016"), "zero zero seven zero one six")

    def test_shared_db_refuses_cross_call_and_stale_target(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        db_path = str(Path(fixture.name) / "fixture.sqlite")
        one, two = self.make_bank(db_path=db_path), self.make_bank(db_path=db_path)
        for bank in (one, two):
            _verify(bank)
        action_args = {"transaction_id": "TX-C001-1", "term_months": 3}
        pending = one.invoke("convert_to_emi", action_args)
        dispute = two.invoke("raise_dispute", {"transaction_id": "TX-C001-1", "reason": "Duplicate"})
        self.assertEqual(_commit(two, pending)["code"], "proposal_not_found")
        for bank, proposal in ((one, pending), (two, dispute)):
            bank.on_played(proposal["readback"])
            bank.on_caller("yes")
        self.assertEqual(_commit(two, dispute)["code"], "committed")
        self.assertEqual(_commit(one, pending)["code"], "stale_target")
        self.assertNotIn("EMI-C001-TX1", one.snapshot()["emis"])

    def test_legacy_database_is_rejected_without_altering_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite"
            with sqlite3.connect(path) as legacy:
                legacy.executescript("CREATE TABLE fixture (seed INTEGER, as_of TEXT); INSERT INTO fixture VALUES (1, '2026-11-19');")
            legacy.close()
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "Legacy or unknown bank database"):
                Bank(db_path=str(path))
            self.assertEqual(path.read_bytes(), before)

    def test_on_played_readback_audit_rejects_mismatch_and_permits_verified_commit(self):
        _verify(self.bank)
        before = self.bank.snapshot()
        failed_proposal = self.propose("block_card", {"card_id": "2001"})
        bad_audit = {"verified": False, "reason": "readback_number_mismatch", "missing": ["175623"]}
        bad_played = self.bank.on_played(failed_proposal["readback"], completed=True, readback_audit=bad_audit)
        self.assertEqual(bad_played["readback_audit"], bad_audit)
        self.assertFalse(self.bank.has_pending_proposal)
        self.assertFalse(self.bank.has_delivered_proposal)
        closed = [e for e in self.bank.audit if e["kind"] == "proposal_closed" and e["proposal_id"] == failed_proposal["proposal_id"]]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "readback_number_mismatch")
        self.bank.on_caller("yes")
        self.assertEqual(_commit(self.bank, failed_proposal)["code"], "proposal_invalidated")
        self.assertEqual(self.bank.snapshot(), before)

        good_proposal = self.propose("block_card", {"card_id": "2001"})
        good_audit = {"verified": True, "reason": "", "transcript": good_proposal["readback"]}
        good_played = self.bank.on_played(good_proposal["readback"], completed=True, readback_audit=good_audit)
        self.assertEqual(good_played["readback_audit"], good_audit)
        self.assertTrue(self.bank.has_delivered_proposal)
        self.bank.on_caller("yes")
        self.assertEqual(_commit(self.bank, good_proposal)["code"], "committed")
        self.assertEqual(self.bank.snapshot()["cards"]["CARD-C001-1"]["status"], "blocked")

        plain = self.bank.on_played("No pending proposal.")
        self.assertNotIn("readback_audit", plain)
