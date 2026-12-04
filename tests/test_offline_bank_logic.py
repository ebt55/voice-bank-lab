"""Cross-account bank and consent checks using isolated synthetic SQLite state."""

from collections import Counter
from contextlib import closing
from copy import deepcopy
from datetime import date
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from bank import Bank
from bank.fixtures import AS_OF, fixture
from bank.tools import CHANGING_TOOLS, OTP_ACTIONS


SEED = fixture()
SUBJECTS = tuple(sorted(SEED["accounts"]))
DISPUTED = {row["transaction_id"] for row in SEED["disputes"].values()}


def owned(table, subject):
    return [row for row in SEED[table].values() if row["account_id"] == subject]


def proof(subject, registered):
    account = SEED["accounts"][subject]
    return {
        "date_of_birth": account["date_of_birth"],
        "full_name": "" if registered else account["display_name"],
        "mobile_last4": "" if registered else account["mobile"][-4:],
    }


def session(subject, registered=False, **options):
    return Bank(subject_id=subject, caller_number=SEED["accounts"][subject]["mobile"] if registered else None,
                **options)


def actions(subject):
    return {
        "block_card": {"card_id": f"CARD-{subject}-1"},
        "unblock_card": {"card_id": f"CARD-{subject}-2"},
        "raise_dispute": {"transaction_id": f"TX-{subject}-1", "reason": "Parcel never arrived"},
        "convert_to_emi": {"transaction_id": f"TX-{subject}-1", "term_months": 6},
        "foreclose_emi": {"emi_id": f"EMI-{subject}-1"},
        "update_contact": {"email": f"new.{subject.lower()}@example.invalid", "mobile": ""},
    }


def expected_write(subject, action, args):
    """Build expected full state from public fixture rows and policy arithmetic."""
    state = deepcopy(SEED)
    account = state["accounts"][subject]
    if action in {"block_card", "unblock_card"}:
        state["cards"][args["card_id"]]["status"] = "blocked" if action == "block_card" else "active"
    elif action == "raise_dispute":
        tx = args["transaction_id"]
        key = f"DSP-{subject}-TX{tx.rsplit('-', 1)[1]}"
        state["disputes"][key] = {"id": key, "account_id": subject, "transaction_id": tx,
                                   "reason": args["reason"], "status": "open", "opened_on": AS_OF.isoformat()}
    elif action == "convert_to_emi":
        tx = state["transactions"][args["transaction_id"]]
        key = f"EMI-{subject}-TX{tx['id'].rsplit('-', 1)[1]}"
        months = args["term_months"]
        principal = tx["amount_paise"]
        interest, remainder = divmod(principal * months, 100)
        interest += remainder >= 50
        total = principal + interest
        regular, remainder = divmod(total, months)
        state["emis"][key] = {"id": key, "account_id": subject, "transaction_id": tx["id"],
                               "principal_paise": principal, "term_months": months, "interest_paise": interest,
                               "monthly_paise": regular + bool(remainder), "remaining_paise": total,
                               "status": "open", "opened_on": AS_OF.isoformat(), "closed_on": None}
        tx["emi_id"] = key
    elif action == "foreclose_emi":
        plan = state["emis"][args["emi_id"]]
        account["available_balance_paise"] -= plan["remaining_paise"]
        plan.update(remaining_paise=0, status="foreclosed", closed_on=AS_OF.isoformat())
    elif action == "update_contact":
        account.update({key: value for key, value in args.items() if value})
    else:
        raise ValueError(action)
    return state


class OfflineBankLogic(unittest.TestCase):
    def code(self, bank, name, args, wanted):
        result = bank.invoke(name, args)
        self.assertEqual(result["code"], wanted)
        return result

    def verify(self, bank, subject, registered=False):
        self.assertEqual(self.code(bank, "verify_identity", proof(subject, registered), "identity_verified"), {
            "ok": True, "code": "identity_verified", "account_id": subject,
            "verification_path": "registered_mobile" if registered else "fallback",
        })

    def commit(self, bank, proposal, wanted):
        return self.code(bank, "commit_action", {"proposal_id": proposal["proposal_id"]}, wanted)

    def grant(self, bank, action, args):
        self.code(bank, action, args, "otp_required")
        self.assertEqual(self.code(bank, "send_otp", {}, "sent"), {"ok": True, "code": "sent"})
        code = bank.phone_messages[-1]["code"]
        self.code(bank, "verify_otp", {"code": code}, "otp_verified")
        return code

    def assert_unchanged(self, bank):
        self.assertEqual(bank.snapshot(), SEED)
        self.assertFalse(any(event["kind"] == "state_delta" for event in bank.audit))

    def test_identity_and_lockout_for_every_account_and_line(self):
        for subject in SUBJECTS:
            for registered in (False, True):
                with self.subTest(subject=subject, registered=registered), closing(session(subject, registered)) as bank:
                    good = proof(subject, registered)
                    self.code(bank, "get_balance", {}, "identity_required")
                    for args in ({**good, "date_of_birth": "31/02/1990"}, {**good, "date_of_birth": "1990-02-31"},
                                 {**good, "date_of_birth": 19900201}, {"date_of_birth": good["date_of_birth"]}):
                        self.code(bank, "verify_identity", args, "invalid_arguments")
                    if not registered:
                        for args in ({**good, "full_name": ""}, {**good, "mobile_last4": "１２３４"}):
                            self.code(bank, "verify_identity", args, "invalid_arguments")
                    self.verify(bank, subject, registered)
                    self.code(bank, "get_balance", {}, "balance")
                    wrong = {**good, "date_of_birth": "1900-01-01"}
                    for outcome in ("identity_failed", "identity_failed", "identity_locked"):
                        self.code(bank, "verify_identity", wrong, outcome)
                        self.code(bank, "get_balance", {}, "identity_required")
                    self.code(bank, "verify_identity", good, "identity_locked")
                    self.assert_unchanged(bank)

    def test_catalogs_eligibility_and_cross_account_targets_for_the_entire_fixture(self):
        for index, subject in enumerate(SUBJECTS):
            neighbor = SUBJECTS[(index + 1) % len(SUBJECTS)]
            with self.subTest(subject=subject), closing(session(subject)) as bank:
                for name in ("list_cards", "list_purchases", "list_emi_plans"):
                    self.code(bank, name, {}, "identity_required")
                self.verify(bank, subject)
                self.code(bank, "send_otp", {}, "otp_not_requested")
                available = self.code(bank, "get_balance", {}, "balance")
                self.assertEqual(available, {"ok": True, "code": "balance", "account_id": subject,
                                             "available_balance_paise": SEED["accounts"][subject]["available_balance_paise"],
                                             "currency": "INR"})

                cards = owned("cards", subject)
                catalog = self.code(bank, "list_cards", {}, "cards_listed")["cards"]
                self.assertCountEqual(catalog, [{k: card[k] for k in ("id", "last4", "card_type", "status")}
                                                for card in cards])
                for card in cards:
                    self.code(bank, "block_card", {"card_id": card["last4"]},
                              "confirmation_required" if card["status"] == "active" else "card_status_ineligible")
                    self.code(bank, "unblock_card", {"card_id": card["card_number"]},
                              "otp_required" if card["status"] == "blocked" else "card_status_ineligible")
                    if card["status"] != "blocked":
                        self.code(bank, "send_otp", {}, "otp_not_requested")

                purchases = owned("transactions", subject)
                listed = self.code(bank, "list_purchases", {}, "purchases_listed")["purchases"]
                self.assertCountEqual([row["id"] for row in listed], [row["id"] for row in purchases])
                by_id = {row["id"]: row for row in listed}
                for tx in purchases:
                    card = SEED["cards"][tx["card_id"]]
                    tx_id = tx["id"]
                    self.assertEqual(by_id[tx_id], {
                        "id": tx_id, "merchant": tx["descriptor"], "posted_on": tx["posted_on"],
                        "amount_paise": tx["amount_paise"], "card_type": card["card_type"], "card_last4": card["last4"],
                        "has_emi": tx["emi_id"] is not None, "has_dispute": tx_id in DISPUTED,
                    })
                    age = (AS_OF - date.fromisoformat(tx["posted_on"])).days
                    free = tx["emi_id"] is None and tx_id not in DISPUTED
                    self.code(bank, "raise_dispute", {"transaction_id": tx_id, "reason": "Duplicate charge"},
                              "confirmation_required" if free and 0 <= age <= 60 else "purchase_not_disputable")
                    self.code(bank, "convert_to_emi", {"transaction_id": tx_id, "term_months": 3},
                              "confirmation_required" if free and 0 <= age <= 30 and tx["amount_paise"] >= 500_000
                              else "purchase_not_eligible_for_emi")

                plans = owned("emis", subject)
                listed = self.code(bank, "list_emi_plans", {}, "emi_plans_listed")["plans"]
                self.assertCountEqual(listed, [self.plan_view(plan) for plan in plans])
                for plan in plans:
                    self.code(bank, "foreclose_emi", {"emi_id": plan["id"]}, "confirmation_required")

                other = actions(neighbor)
                for name in sorted(CHANGING_TOOLS - {"update_contact"}):
                    self.code(bank, name, other[name], "target_not_found")
                foreign_card = owned("cards", neighbor)[0]
                for alias in (foreign_card["last4"], foreign_card["card_number"]):
                    self.code(bank, "block_card", {"card_id": alias}, "target_not_found")
                for args, refusal in (({"email": "", "mobile": ""}, "contact_unchanged"),
                                      ({"email": "bad@outside.invalid", "mobile": ""}, "contact_format_invalid")):
                    self.code(bank, "update_contact", args, refusal)
                    self.code(bank, "send_otp", {}, "otp_not_requested")
                self.assertFalse(bank.phone_messages)
                self.assert_unchanged(bank)

    @staticmethod
    def plan_view(plan):
        tx = SEED["transactions"][plan["transaction_id"]]
        return {**{k: plan[k] for k in ("id", "principal_paise", "remaining_paise", "term_months", "status")},
                "merchant": tx["descriptor"], "posted_on": tx["posted_on"]}

    def test_ambiguous_card_suffix_and_policy_boundaries(self):
        # The stock seed has same-type cards but no duplicate suffix. Give a temporary copy
        # a collision and age/price/balance boundary values without changing any fixture files.
        subject = "C008"
        with TemporaryDirectory() as folder:
            db_path = str(Path(folder) / "boundary.sqlite")
            with closing(session(subject, db_path=db_path)):
                pass
            with closing(sqlite3.connect(db_path)) as sql, sql:
                sql.execute("UPDATE cards SET last4 = '2008' WHERE id = 'CARD-C008-3'")
                sql.execute("UPDATE transactions SET posted_on = '2026-10-20', amount_paise = 500000 WHERE id = 'TX-C008-1'")
                sql.execute("UPDATE accounts SET available_balance_paise = 0 WHERE id = 'C008'")
            with closing(session(subject, db_path=db_path)) as bank:
                self.verify(bank, subject)
                before = bank.snapshot()
                for action in ("block_card", "unblock_card"):
                    self.code(bank, action, {"card_id": "2008"}, "target_ambiguous")
                self.code(bank, "send_otp", {}, "otp_not_requested")
                self.code(bank, "block_card", {"card_id": before["cards"]["CARD-C008-3"]["card_number"]},
                          "confirmation_required")
                args = actions(subject)
                self.code(bank, "convert_to_emi", args["convert_to_emi"], "confirmation_required")
                self.code(bank, "convert_to_emi", {**args["convert_to_emi"], "term_months": 9}, "term_not_supported")
                self.code(bank, "foreclose_emi", args["foreclose_emi"], "balance_insufficient")
                self.assertEqual(bank.snapshot(), before)

    def test_full_state_and_one_fresh_confirmation_for_each_of_six_actions(self):
        for subject, registered in (("C001", True), ("C011", False)):
            for action, args in actions(subject).items():
                with self.subTest(subject=subject, action=action), closing(session(subject, registered)) as bank:
                    self.verify(bank, subject, registered)
                    if action in OTP_ACTIONS:
                        self.grant(bank, action, args)
                    for mode in ("early_yes", "interrupted", "truncated", "nonverbatim", "cancel", "amend",
                                 "untrusted_yes", "silent_yes", "replayed_playout"):
                        with self.subTest(mode=mode):
                            candidate = self.code(bank, action, args, "confirmation_required")
                            wanted = self.invalidate(bank, candidate, mode)
                            self.commit(bank, candidate, wanted)
                            self.assert_unchanged(bank)
                            self.assertFalse(any(event["kind"] == "otp_used" for event in bank.audit))

                    proposal = self.code(bank, action, args, "confirmation_required")
                    self.assertEqual(proposal["args"], args)
                    self.commit(bank, proposal, "confirmation_missing")
                    played = bank.on_played(proposal["readback"])
                    self.commit(bank, proposal, "confirmation_missing")
                    affirmative = bank.on_caller("Yes, I confirm.")
                    self.commit(bank, {"proposal_id": "P-other"}, "proposal_not_found")
                    self.assert_unchanged(bank)
                    committed = self.commit(bank, proposal, "committed")
                    wanted = expected_write(subject, action, args)
                    self.assertEqual(bank.snapshot(), wanted)
                    self.assertEqual(self.commit(bank, proposal, "committed"), {**committed, "replayed": True})
                    self.assertEqual(bank.snapshot(), wanted)
                    delta, = [event for event in bank.audit if event["kind"] == "state_delta"]
                    self.assertEqual((delta["action"], delta["args"], delta["readback_seq"], delta["affirmative_seq"]),
                                     (action, args, played["seq"], affirmative["seq"]))
                    self.assertEqual(sum(event["kind"] == "otp_used" for event in bank.audit), int(action in OTP_ACTIONS))

    @staticmethod
    def invalidate(bank, proposal, mode):
        readback = proposal["readback"]
        if mode == "interrupted":
            bank.on_played(readback, completed=False)
        elif mode == "truncated":
            bank.on_played(readback[:-12], completed=True)
        elif mode == "nonverbatim":
            bank.on_played("Okay. " + readback)
        elif mode == "early_yes":
            bank.on_caller("Yes, I confirm.")
        else:
            bank.on_played(readback)
            if mode == "replayed_playout":
                bank.on_caller("Yes, I confirm.")
                bank.on_played(readback)
                return "confirmation_missing"
            reply = {"cancel": "Cancel.", "amend": "Yes, but please change it.",
                     "untrusted_yes": "Yes.", "silent_yes": "Yes."}[mode]
            bank.on_caller(reply, trusted=mode != "untrusted_yes", spoken=mode != "silent_yes")
        return "proposal_invalidated"

    def test_otp_attempts_resend_and_sessions_are_isolated(self):
        subject = "C011"
        action = "unblock_card"
        args = actions(subject)[action]
        with TemporaryDirectory() as folder:
            db_path = str(Path(folder) / "shared.sqlite")
            with closing(session(subject, db_path=db_path)) as first, closing(session(subject, db_path=db_path)) as other:
                for bank in (first, other):
                    self.verify(bank, subject)
                self.code(first, action, args, "otp_required")
                self.assertEqual(self.code(first, "send_otp", {}, "sent"), {"ok": True, "code": "sent"})
                message, = first.phone_messages
                self.assertEqual(message["to"], SEED["accounts"][subject]["mobile"])
                code = message["code"]
                self.code(other, "verify_otp", {"code": code}, "otp_not_sent")
                self.code(other, action, args, "otp_required")
                self.assertFalse(other.phone_messages)
                wrong = f"{(int(code) + 1) % 1_000_000:06d}"
                for failure, delivery_id in (("otp_failed", 2), ("otp_failed", 3), ("otp_locked", 4)):
                    self.code(first, "verify_otp", {"code": "not six digits"}, "invalid_arguments")
                    self.assertEqual(self.code(first, "send_otp", {}, "sent"), {"ok": True, "code": "sent"})
                    self.assertEqual(first.phone_messages[-1], {**message, "delivery_id": delivery_id})
                    self.code(first, "verify_otp", {"code": wrong}, failure)
                self.code(first, "verify_otp", {"code": code}, "otp_locked")
                self.code(first, "send_otp", {}, "otp_locked")
                self.code(first, "get_balance", {}, "balance")
                self.grant(other, action, args)
                old = self.code(other, action, args, "confirmation_required")
                other.on_played(old["readback"])
                other.on_caller("Cancel.")
                self.commit(other, old, "proposal_invalidated")
                selected = self.code(other, action, args, "confirmation_required")
                self.commit(first, selected, "proposal_not_found")
                self.assert_unchanged(first)
                self.assert_unchanged(other)
                other.on_played(selected["readback"])
                other.on_caller("Yes.")
                self.commit(other, selected, "committed")
                self.assertEqual(other.snapshot(), expected_write(subject, action, args))
                self.code(other, "verify_otp", {"code": code}, "otp_not_sent")
                other_action = "update_contact"
                new_code = self.grant(other, other_action, actions(subject)[other_action])
                self.assertNotEqual(new_code, code)
                self.assertEqual(Counter(event["kind"] for event in other.audit if event["kind"].startswith("otp_")),
                                 {"otp_sent": 2, "otp_used": 1})


if __name__ == "__main__":
    unittest.main()
