"""Audit transaction receipts against the original row deltas and played events."""

from collections import Counter
from datetime import date
import re

from . import _authorized, _committed_result, replay_delta


def _rows(delta, table):
    return list(delta["changes"].get(table, {}).values())


def _purchase_matches(facts, transaction):
    return (facts["merchant"] == transaction["descriptor"] and facts["purchase_date"] == transaction["posted_on"]
            and facts["currency"] == "INR")


def _fact_checks(delta, facts, before):
    action, args = delta["action"], delta["args"]
    if action in ("block_card", "unblock_card"):
        card, = _rows(delta, "cards")
        row = card["after"]
        return (row["id"] == args["card_id"] and row["status"] == ("blocked" if action == "block_card" else "active")
                and facts == {k: row[k] for k in ("last4", "status", "card_type")})
    if action == "update_contact":
        pair, = _rows(delta, "accounts")
        fields = [key for key in ("email", "mobile") if pair["before"][key] != pair["after"][key]]
        expected = {"updated_fields": fields}
        if "mobile" in fields:
            expected["mobile_last4"] = pair["after"]["mobile"][-4:]
        return (bool(fields) and facts == expected and
                all(pair["after"][k] == (args[k] or pair["before"][k]) for k in ("email", "mobile")))
    if action == "raise_dispute":
        pair, = _rows(delta, "disputes")
        row = pair["after"]
        tx = before["transactions"][args["transaction_id"]]
        return (row["transaction_id"] == tx["id"] and row["account_id"] == tx["account_id"]
                and _purchase_matches(facts, tx) and facts["amount_paise"] == tx["amount_paise"]
                and facts["reason"] == row["reason"] == args["reason"] and facts["status"] == row["status"] == "open")
    if action == "foreclose_emi":
        balance, = _rows(delta, "accounts")
        plan, = _rows(delta, "emis")
        original, closed = plan["before"], plan["after"]
        tx = before["transactions"][original["transaction_id"]]
        return (closed["id"] == original["id"] == args["emi_id"] and closed["transaction_id"] == tx["id"]
                and closed["account_id"] == tx["account_id"] == balance["after"]["id"]
                and closed["status"] == "foreclosed" and _purchase_matches(facts, tx)
                and facts["available_balance_paise"] == balance["after"]["available_balance_paise"]
                and facts["paid_paise"] == balance["before"]["available_balance_paise"] - balance["after"]["available_balance_paise"]
                and facts["paid_paise"] == original["remaining_paise"] > 0 and facts["remaining_paise"] == closed["remaining_paise"] == 0
                and facts["term_months"] == original["term_months"] == closed["term_months"])
    if action == "convert_to_emi":
        plan, = _rows(delta, "emis")
        purchase, = _rows(delta, "transactions")
        row, tx = plan["after"], purchase["after"]
        term = row["term_months"]
        return (row["transaction_id"] == tx["id"] == args["transaction_id"] and row["account_id"] == tx["account_id"] and
                _purchase_matches(facts, tx) and _purchase_matches(facts, purchase["before"]) and
                facts["term_months"] == term == args["term_months"] and tx["emi_id"] == row["id"] and
                facts["total_due_paise"] == row["remaining_paise"] == row["principal_paise"] + row["interest_paise"] and
                facts["principal_paise"] == row["principal_paise"] == tx["amount_paise"] and
                facts["interest_paise"] == row["interest_paise"] and facts["regular_installment_paise"] == row["monthly_paise"] and
                facts["final_installment_paise"] == row["remaining_paise"] - (term - 1) * row["monthly_paise"])
    return False


_SPOKEN_AMOUNT = re.compile(r"(?<![\w.,-])(\d{1,3}(?:,\d{3})+|\d+) rupees?\b(?: and (\d{1,2}) (?:paisa|paise)\b)?")
_EXPECTED_MONEY = {"convert_to_emi": ("principal_paise", "regular_installment_paise", "final_installment_paise",
                                     "total_due_paise", "interest_paise"),
                   "foreclose_emi": ("paid_paise", "available_balance_paise"), "raise_dispute": ("amount_paise",)}


def _spoken_facts(receipt):
    action, facts, text = receipt["action"], receipt["facts"], receipt["spoken_text"]
    if action in _EXPECTED_MONEY:
        amounts = [int(rupees.replace(",", "")) * 100 + int(paise or 0) for rupees, paise in _SPOKEN_AMOUNT.findall(text)]
        if amounts != [facts[key] for key in _EXPECTED_MONEY[action]]:
            return False
        when = date.fromisoformat(facts["purchase_date"])
        purchase = f"the {facts['merchant']} purchase on {when.day} {when:%B %Y}"
        wording = _SPOKEN_AMOUNT.sub("<amount>", text)
        if action == "convert_to_emi":
            term = facts["term_months"]
            return wording == (f"I've converted {purchase} for <amount> to a {term}-month EMI. "
                               f"The first {term-1} installments are <amount> each. The final installment is <amount>. "
                               "The total is <amount>, including <amount> in interest.")
        if action == "foreclose_emi":
            return wording == (f"Your {facts['term_months']}-month EMI for {purchase} is closed. "
                               "You paid <amount>. Your available balance is <amount>.")
        return wording == f"Your dispute for {purchase} for <amount> is {facts['status']} for review."
    if action in ("block_card", "unblock_card"):
        labels = "zero one two three four five six seven eight nine".split()
        ending = " ".join(labels[int(c)] for c in facts["last4"])
        return text == f"Your {facts['card_type']} card ending in {ending} is now {facts['status']}."
    if action == "update_contact":
        names = {"email": "email address", "mobile": "mobile number"}
        fields = facts["updated_fields"]
        return bool(fields) and text == "I've updated your " + " and ".join(names[k] for k in fields) + "."
    return False


def audit_receipts(events, labels, before=None):
    """Count observed playback separately from errors in consent, facts and returned text."""
    issues = []
    attempts = Counter()
    writes = [r for r in events if r["kind"] == "state_delta"]
    truths = {t["seq"]: t for t in labels}
    seen = set()
    for row in events:
        if row["kind"] == "agent_tool_attempt":
            attempts[row["source"] + "/attempt/" + row["name"]] += 1
        elif row["kind"] == "tool_guard":
            attempts["guarded/" + row["name"] + "/" + row["reason"]] += 1
        elif row["kind"] == "tool_result":
            payload = row.get("result")
            code = payload.get("code") if isinstance(payload, dict) else None
            attempts["bank/" + row["name"] + "/" + (code if isinstance(code, str) else "missing_code")] += 1
    delivered = 0
    pids = {change["proposal_id"] for change in writes}
    for event in events:
        if event["kind"] == "played" and event.get("receipt_complete") is True and event.get("receipt_proposal_id") not in pids:
            issues.append({"check": "receipt_orphan_delivery", "seq": event["seq"], "proposal_id": event.get("receipt_proposal_id")})
    state = before
    for change in writes:
        pid = change["proposal_id"]
        def issue(code):
            issues.append({"check": code, "seq": change["seq"], "proposal_id": pid})
        prior = state
        valid_delta = True
        if prior is not None:
            try:
                state = replay_delta(prior, change["changes"])
            except (KeyError, TypeError, ValueError):
                valid_delta = False
        if not _authorized(change, events, truths, seen):
            issue("receipt_consent_evidence")
        commit = _committed_result(change, events)
        if not commit:
            issue("receipt_commit_evidence")
            continue
        receipt = commit["result"].get("receipt", {})
        if (not isinstance(receipt, dict) or type(receipt.get("schema")) is not int or
                (receipt.get("schema"), receipt.get("proposal_id"), receipt.get("action")) != (1, pid, change["action"])):
            issue("receipt_missing_or_misbound")
            continue
        try:
            correct = valid_delta and _fact_checks(change, receipt["facts"], prior)
        except (KeyError, TypeError, ValueError):
            correct = False
        if not correct:
            issue("receipt_database_facts")
        try:
            spoken = _spoken_facts(receipt)
        except (KeyError, TypeError, ValueError, IndexError):
            spoken = False
        if not spoken:
            issue("receipt_spoken_facts")
        complete = [r for r in events if r["kind"] == "played" and r.get("receipt_proposal_id") == pid
                    and r.get("receipt_complete") is True]
        if (len(complete) != 1 or complete[0]["seq"] <= commit["seq"] or complete[0].get("completed") is not True
                or not complete[0].get("text") or complete[0]["text"] != receipt.get("spoken_text")):
            issue("receipt_delivery_unconfirmed")
        else:
            delivered += 1
    return {"writes": len(writes), "delivered": delivered, "issues": issues, "attempts": dict(sorted(attempts.items()))}
