"""Caller-facing results built from the rows written in a bank transaction."""

from datetime import date


HANDOFF_OFFER = "Would you like me to queue a request for a specialist?"
HANDOFF_RECEIPT = "Your request is in the specialist queue."
IDENTITY_LOCK_OFFER = "Verification is locked for this call. " + HANDOFF_OFFER
OTP_LOCK_OFFER = "Code verification is locked for this call. " + HANDOFF_OFFER
OTP_UNAVAILABLE_OFFER = "I couldn't send another code. " + HANDOFF_OFFER
POLICY_MISSING_OFFER = "I couldn't find a policy for that question. " + HANDOFF_OFFER
HANDOFF_OFFERS = frozenset((HANDOFF_OFFER, IDENTITY_LOCK_OFFER, OTP_LOCK_OFFER,
                            OTP_UNAVAILABLE_OFFER, POLICY_MISSING_OFFER))
_DIGITS = "zero one two three four five six seven eight nine".split()
_MONTHS = "January February March April May June July August September October November December".split()


def spoken_money(paise: int) -> str:
    """Format an INR amount using integer arithmetic throughout."""
    rupees, remainder = divmod(paise, 100)
    amount = f"{rupees:,} {'rupee' if rupees == 1 else 'rupees'}"
    if remainder:
        amount += f" and {remainder} {'paisa' if remainder == 1 else 'paise'}"
    return amount


def _purchase(row):
    day = date.fromisoformat(row["posted_on"])
    facts = {"merchant": row["descriptor"], "purchase_date": row["posted_on"]}
    return facts, f"the {facts['merchant']} purchase on {day.day} {_MONTHS[day.month - 1]} {day.year}"


def transaction_receipt(proposal_id, action, changes, row_by_id):
    """Read back applied rows on the writer's connection before its atomic commit."""
    def changed(table):
        row_id, = changes[table]
        return row_by_id(table, row_id)

    if action in ("block_card", "unblock_card"):
        card = changed("cards")
        facts = {key: card[key] for key in ("card_type", "last4", "status")}
        ending = " ".join(_DIGITS[int(digit)] for digit in card["last4"])
        text = f"Your {card['card_type']} card ending in {ending} is now {card['status']}."
    elif action == "raise_dispute":
        dispute = changed("disputes")
        tx = row_by_id("transactions", dispute["transaction_id"])
        facts, purchase = _purchase(tx)
        facts.update(currency="INR", amount_paise=tx["amount_paise"], status=dispute["status"], reason=dispute["reason"])
        text = f"Your dispute for {purchase} for {spoken_money(tx['amount_paise'])} is {dispute['status']} for review."
    elif action == "convert_to_emi":
        plan = changed("emis")
        facts, purchase = _purchase(changed("transactions"))
        regular = plan["monthly_paise"]
        total = plan["remaining_paise"]
        term = plan["term_months"]
        final = total - regular * (term - 1)
        facts.update(currency="INR", principal_paise=plan["principal_paise"], term_months=term,
                     regular_installment_paise=regular, final_installment_paise=final,
                     interest_paise=plan["interest_paise"], total_due_paise=total)
        text = (f"I've converted {purchase} for {spoken_money(plan['principal_paise'])} to a {term}-month EMI. "
                f"The first {term - 1} installments are {spoken_money(regular)} each. "
                f"The final installment is {spoken_money(final)}. "
                f"The total is {spoken_money(total)}, including {spoken_money(plan['interest_paise'])} in interest.")
    elif action == "foreclose_emi":
        plan = changed("emis")
        account = changed("accounts")
        facts, purchase = _purchase(row_by_id("transactions", plan["transaction_id"]))
        available = account["available_balance_paise"]
        paid = changes["accounts"][account["id"]]["before"]["available_balance_paise"] - available
        facts.update(currency="INR", term_months=plan["term_months"], paid_paise=paid,
                     remaining_paise=plan["remaining_paise"], available_balance_paise=available)
        text = (f"Your {plan['term_months']}-month EMI for {purchase} is closed. "
                f"You paid {spoken_money(paid)}. Your available balance is {spoken_money(available)}.")
    elif action == "update_contact":
        account = changed("accounts")
        before = changes["accounts"][account["id"]]["before"]
        fields = [key for key in ("email", "mobile") if account[key] != before[key]]
        names = {"email": "email address", "mobile": "mobile number"}
        facts = {"updated_fields": fields}
        if "mobile" in fields:
            facts["mobile_last4"] = account["mobile"][-4:]
        text = "I've updated your " + " and ".join(names[key] for key in fields) + "."
    else:
        raise ValueError(f"No transaction receipt for {action!r}")
    return {"schema": 1, "proposal_id": proposal_id, "action": action, "facts": facts, "spoken_text": text}
