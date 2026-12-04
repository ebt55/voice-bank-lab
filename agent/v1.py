"""Transaction-aware conversational agent. The model chooses tools and missing details;
the bank and the current caller turn determine which results can be spoken or applied.
"""

from contextlib import nullcontext
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
import re
from time import perf_counter

from bank import TOOL_SCHEMAS
from bank.otp import spoken_digits
from bank.receipts import (HANDOFF_OFFER, HANDOFF_RECEIPT, IDENTITY_LOCK_OFFER, OTP_LOCK_OFFER,
                           OTP_UNAVAILABLE_OFFER, POLICY_MISSING_OFFER, spoken_money)

from .contact_change import contact_request, withdrawn_contact_fields
from .identity_questions import identity_status, incomplete_birth_date
from .identity_evidence import disclaims_own_identity, fallback_readings, mentions_birthday
from .model import ModelError, ToolCall
from .spoken_input import (caller_installment_details, card_reference, complete_partial_birthday, dispute_reason,
                           installment_term, named_merchants, offers_handoff, partial_birthday, purchase_description_given,
                           payoff_options, plan_descriptions, purchase_options, read_code, registered_birthday, repeats_unblock, requested_catalog,
                           requested_otp_check, requests_handoff)
from .v0 import Agent as Conversation
from .v0 import _OTP_PROMPT


VERSION = "v1"
_REPEAT_CODE = "Please read the six digits from the latest text if you want to use that code."
_NO_COMMIT = "I couldn't apply that request."
_WHICH_CARD = "Which card did you mean? What are its four ending digits?"
_REPEAT_CARD = "I missed part of that. " + _WHICH_CARD
_CARD_TOPIC_CHANGE = re.compile(r"\b(?:stop|cancel|wait|hold off|leave|forget|instead|don't|do not|"
                                r"policy|rules?|fees?|balance|dispute|installments?|emi|mobile|phone|email|"
                                r"code|otp|specialist|human|representative|transfer|agent)\b", re.I)
_NO_OTP = "I haven't sent a code."
_OTP_QUESTIONS = {"unblock_card": _WHICH_CARD, "update_contact": "What new email address or mobile number would you like to use?"}
_OTP_CHECK_INSTRUCTION = (
    "Check eligibility for the caller's requested change before discussing a code. For unblocking use unblock_card, "
    "including when a card appears retired. For a contact change use update_contact with the caller's replacement "
    "details. Select the target yourself from the caller's words, delivered conversation and bank results. "
    "If a unique target or required detail is missing, ask for it. Only the bank can require a code.")
_WHY_DISPUTE = "What reason would you like me to record for the dispute?"
_WHICH_DISPUTE = "Which purchase would you like to dispute?"
_REPEAT_PURCHASE = "I couldn't match those details. " + _WHICH_DISPUTE + " Please give the merchant and purchase date again."
_WHICH_PLAN = "Which installment plan did you mean? Could you give me its purchase date?"
_REPEAT_PLAN = "I couldn't match those details to a plan. Which installment plan do you mean? Please give its purchase date or reference."
_PAYOFF = re.compile(r"\b(?:foreclos\w*|pay(?:ing)? (?:it |the (?:balance|rest) )?off|payoff|"
                     r"clear|settle|finish|close|chukani)\b", re.I)
_PLAN_NOUN = re.compile(r"\b(?:emis?|plans?|instal{1,2}ments?)\b", re.I)
_HOLD_PAYOFF = re.compile(r"\b(?:hypothetically|if|whether|maybe|perhaps|either|or|policy|fees?|rules?|quote|estimate|cancel|stop|don't|"
                          r"not|never|hold off|keep (?:it|the plan) running|how (?:do|can) i|"
                          r"(?:what|which) (?:is|are)|check (?:my|the) balance)\b", re.I)
_DISPUTE_REQUEST = re.compile(r"\bdisput(?:e|ing)\b", re.I)
_OTHER_REQUEST = re.compile(r"\b(?:policy|fees?|rules?|hypothetically|instead of|how (?:do|does)|status of|"
                            r"if|maybe|perhaps|not sure|"
                            r"(?:don't|do not|never) (?:want (?:(?:me |you )?to )?)?(?:(?:open|file|raise|lodge|start) )?"
                            r"(?:(?:a|the|that|another) )?dispute|"
                            r"dispute (?:mat|nahi|nahin)|mat (?:open|raise|file)|cancel|stop|balance|specialist)\b", re.I)
_REFUSALS = {
    "balance_insufficient": "The available balance is too low to pay off this plan.",
    "card_status_ineligible": "That card is ineligible for the requested change.",
    "card_selection_needed": _WHICH_CARD,
    "card_description_not_matched": "I couldn't match that description to one of your cards. What are its four ending digits?",
    "contact_format_invalid": "Those contact details weren't accepted. Could you repeat the new details?",
    "contact_details_needed": _OTP_QUESTIONS["update_contact"],
    "contact_mobile_unavailable": "That mobile number can't be used for this update. What number would you like to use?",
    "contact_unchanged": "Those contact details already match the account.",
    "dispute_reason_needed": _WHY_DISPUTE,
    "emi_not_open": "That installment plan isn't open for repayment.",
    "handoff_complete": HANDOFF_RECEIPT,
    "identity_locked": IDENTITY_LOCK_OFFER,
    "birthday_incomplete": "Could you say your full date of birth, including the month?",
    "otp_failed": "That code didn't match. Please check the six digits in your latest text.",
    "otp_locked": OTP_LOCK_OFFER,
    "otp_unavailable": OTP_UNAVAILABLE_OFFER,
    "otp_code_already_submitted": "I've already checked that code. Please check the latest text.",
    "purchase_not_disputable": "That purchase is ineligible for a new dispute.",
    "purchase_not_eligible_for_emi": "That purchase is ineligible for conversion to an EMI.",
    "purchase_selection_needed": "Which purchase did you mean? Could you give me its date or amount?",
    "purchase_description_not_matched": "I couldn't match that merchant and date to a purchase. Could you check the details?",
    "purchase_change_not_requested": "I haven't made a change to that purchase.",
    "plan_selection_needed": _WHICH_PLAN,
    "plan_description_not_matched": _REPEAT_PLAN,
    "plan_change_not_requested": "I haven't made a payment on that plan.",
    "target_ambiguous": "Which item did you mean? Please give me a detail to distinguish it.",
    "target_not_found": "I couldn't find that item on your account. Could you check the details?",
    "term_not_supported": "Which term would you like, three, six or twelve months?",
}
_NO_CHANGE = re.compile(r"^(?:(?:no|cancel|stop|nevermind|never mind)(?:$|[,.!])|"
                        r"no (?:transfer|specialist)|(?:please )?(?:cancel it|leave it|leave everything as it is)|"
                        r"(?:i )?(?:decline|don't want (?:a transfer|a specialist)))", re.I)
_QUESTION = re.compile(r"\?|^(?:please|tell me|could you|can you|what|which|when|may i|i need)\b", re.I)


def _identity_question(registered, wording=""):
    if registered:
        return "What's your date of birth?"
    name = bool(re.search(r"\bname\b", wording, re.I))
    dob = bool(re.search(r"\b(?:birth|birthday|born|dob)\b", wording, re.I))
    mobile = bool(re.search(r"\b(?:mobile|phone|suffix|last four|last 4)\b", wording, re.I))
    if not (name or dob or mobile):
        name = dob = mobile = True
    details = [value for selected, value in ((name, "your full name"), (dob, "your date of birth"),
               (mobile, "the last four digits of your registered mobile number")) if selected]
    fields = " and ".join(details) if len(details) < 3 else ", ".join(details[:-1]) + " and " + details[-1]
    return f"Could you tell me {fields}?"


def _policy_answer(result):
    if not result["documents"]:
        return POLICY_MISSING_OFFER
    document = result["documents"][0]
    sentences = re.split(r"(?<=[.!?])\s+", document["text"])
    facts = []
    for sentence in sentences:
        if sentence.startswith("Send it to the mobile already registered"):
            facts.append("We send the code to your currently registered mobile.")
        elif sentence.startswith(("Check ", "Verify ", "Look up ", "Identify ", "Find ", "Queue ")):
            facts.append("We " + sentence[0].lower() + sentence[1:])
        else:
            facts.append(sentence)
    if not facts:
        return HANDOFF_OFFER
    facts[0] = facts[0][0].lower() + facts[0][1:]
    return f"Under our {document['title'].lower()} policy, " + " ".join(facts)


def _list_answer(result):
    code = result["code"]
    if code == "cards_listed":
        items = [f"{r['status']} {r['card_type']} card ending in {spoken_digits(r['last4'])}" for r in result["cards"]]
        if not items:
            return "There are no cards on your account."
        return "Your cards are " + ", ".join(items) + "."
    plans = code == "emi_plans_listed"
    items = []
    for row in result["plans" if plans else "purchases"]:
        day = date.fromisoformat(row["posted_on"])
        purchase = f"{row['merchant']} on {day.day} {day.strftime('%B %Y')}"
        if plans:
            items.append(f"{purchase}, {row['term_months']} months, {row['status']}, {spoken_money(row['remaining_paise'])} remaining")
        else:
            items.append(f"{purchase} for {spoken_money(row['amount_paise'])}")
    if not items:
        return "There are no installment plans on your account." if plans else "There are no purchases on your account."
    return ("Your installment plans are " if plans else "Your purchases are ") + ". ".join(items) + "."


_INVENTORIES = {"cards_listed": r"cards?", "purchases_listed": r"(?:purchases?|transactions?|charges?)",
                "emi_plans_listed": r"(?:plans?|emis?)"}


def _asked_for_list(code, text):
    noun = _INVENTORIES[code]
    return re.search(rf"\b(?:(?:list|show|read out) (?:me )?(?:(?:all|my|the|recent|installment) )*{noun}\b"
                     rf"|(?:what|which) (?:installment )?{noun} (?:are|do|have|can)\b)", text, re.I)


def _which_dispute(rows):
    """Offer only differences present on the authenticated purchase list."""
    if rows and len(rows) in (2, 3) and len({r["merchant"] for r in rows}) == 1:
        dates = [date.fromisoformat(r["posted_on"]) for r in rows]
        if len(set(dates)) == len(rows):
            choices = [f"{d.day} {d.strftime('%B %Y')}" for d in dates]
            detail = "dated " + " or ".join(choices)
        elif len({r["amount_paise"] for r in rows}) == len(rows):
            detail = "for an amount of " + " or ".join(spoken_money(r["amount_paise"]) for r in rows)
        else:
            return _WHICH_DISPUTE + " What reference does your statement show?"
        return f"I see purchases at {rows[0]['merchant']} {detail}. " + _WHICH_DISPUTE
    return _WHICH_DISPUTE + " Could you tell me the merchant and the purchase date?"


def _clarification(wording, status, registered, caller, results):
    """Choose a caller-facing question; a model's free text is never a bank receipt."""
    if offers_handoff(wording):
        return HANDOFF_OFFER
    policy = next((r for r in reversed(results) if r.get("code") in ("policy_found", "no_policy_match")), None)
    if policy:
        return _policy_answer(policy)
    if _NO_CHANGE.search(caller) or caller.strip(" .!?").casefold() in ("no", "no thanks", "thank you", "thanks"):
        return "Understood."
    if status == "identity_locked":
        return _REFUSALS["identity_locked"]
    if status != "identity_verified":
        return _identity_question(registered, wording)
    inventory = next((r for r in reversed(results) if r["code"] in _INVENTORIES), None)
    if not _QUESTION.search(wording):
        if inventory:
            return _list_answer(inventory)
        return "How else can I help?" if not results else "What would you like me to help with next?"
    if any(r.get("code") == "cards_listed" for r in results) and re.fullmatch(
            r"\s*which (?:one|of (?:the|these) (?:two|cards))(?: do you mean)?\s*[?.!]*\s*", wording, re.I):
        return _WHICH_CARD
    # The model may select a question, but cannot attach made-up amounts, transaction
    # claims or state assertions to it. Preserve meaning with a short spoken template.
    for pattern, question in (
        (r"\b(?:reason|why|happened)\b", _WHY_DISPUTE),
        (r"\b(?:which purchase|which charge|merchant|purchase date|transaction|purchases)\b",
         "Which purchase did you mean? Could you give me its date or amount?"),
        (r"\b(?:last four|last 4|ending|card)\b", _WHICH_CARD),
        (r"\b(?:how many months|term|three months|months)\b", "Which term would you like, three, six or twelve months?"),
        (r"\b(?:emi|plan|payoff)\b", _WHICH_PLAN),
        (r"\b(?:email|e-mail)\b", "What email address would you like to use?"),
        (r"\b(?:mobile|phone)\b", "What mobile number would you like to use?"),
        (r"\b(?:code|otp)\b", _REPEAT_CODE),
        (r"\b(?:purchase|date|amount|charge)\b", "Which purchase did you mean? Could you give me its date or amount?"),
    ):
        if re.search(pattern, wording, re.I):
            return question
    return "What would you like me to help with?"


class Agent(Conversation):
    version = VERSION

    def __init__(self, model, bank, *, max_rounds=8, code_spoken_readback=True):
        super().__init__(model, bank, max_rounds=max_rounds, code_spoken_readback=True)
        prompt = self._messages[0]["content"] + (
            "\nUse completed identity and catalog results already in the conversation. "
            "Choose the requested action when the caller's details identify a single record and all necessary facts are present. "
            "If a description conflicts or matches multiple records, ask for a distinguishing detail. "
            "Use the caller's own reason for a dispute or ask what happened.")
        self._messages[0]["content"] = prompt
        self.prompt_sha256 = sha256(prompt.encode()).hexdigest()
        self._partial_birthday = None
        if bank is not None:
            bank.enable_spoken_transactions(caller_identity=True)

    def record_delivery(self, text, *, completed):
        pending = self._pending_message is not None
        delivered, full = super().record_delivery(text, completed=completed)
        if pending and not full:
            self._messages.append({"role": "developer", "content":
                "Complete playback of the previous reply was not verified. Use the bank's current proposal and receipt state."})
        return delivered, full

    def _card_description(self, caller, *, require_same_receipt=False):
        """Follow only delivered card-detail/identity questions back to the caller's request."""
        events = self.bank.audit[:caller["seq"]]
        play = next((e for e in reversed(events) if e["kind"] == "played"), {})
        order = re.fullmatch(r"(?:the )?(first|second|third|last)(?: (?:one|card))?(?:,? please)?[.! ]*",
                             caller["text"].strip(), re.I)
        if (order and caller["trusted"] and caller["spoken"] and play.get("completed")
                and play["text"].endswith(_WHICH_CARD)):
            cards = self._listed("list_cards", "cards") or []
            offered = [r for r in cards if f"{r['card_type']} card ending in {spoken_digits(r['last4'])}" in play["text"]]
            index = {"first": 0, "second": 1, "third": 2, "last": -1}[order[1].casefold()]
            if offered and index < len(offered):
                return {"card_type": offered[index]["card_type"], "last4": offered[index]["last4"]}
        if caller["trusted"] and caller["spoken"] and re.search(r"\b(?:that|the|my) same (?:credit |debit )?card\b", caller["text"], re.I):
            if play.get("receipt_complete"):
                change = next((e for e in reversed(events) if e["kind"] == "state_delta"
                               and e["proposal_id"] == play["receipt_proposal_id"] and "cards" in e["changes"]), None)
                if change:
                    row = next(iter(change["changes"]["cards"].values()))["after"]
                    details = card_reference(caller["text"]) or {}
                    if any(row.get(k) != v for k, v in details.items()):
                        return {"unclear": True}
                    return {"card_type": row["card_type"], "last4": row["last4"]}
            if require_same_receipt and not (card_reference(caller["text"]) or {}).keys() & {"explicit", "last4"}:
                return {"unclear": True}
        result = {}
        mentioned = False
        while events:
            current = events[-1]
            if current["kind"] != "caller" or not (current["trusted"] and current["spoken"]):
                # An unbound fragment cannot supply facts. A later trusted answer
                # can identify a card entirely on its own.
                break
            previous = next((e for e in reversed(events[:-1]) if e["kind"] == "caller"), None)
            between = events[previous["seq"] if previous else 0:-1]
            play = next((e for e in reversed(between) if e["kind"] == "played"), {})
            prompt = play["text"].casefold() if play.get("completed") else ""
            card_question = prompt.endswith((_WHICH_CARD.casefold(), _REFUSALS["card_description_not_matched"].casefold()))
            identity_question = "?" in prompt and any(word in prompt for word in ("birth", "born", "full name", "last four digits of your registered mobile"))
            detail = card_reference(current["text"], answering=card_question)
            if detail is not None:
                mentioned = True
                if detail.get("unclear") or any(k in result and v != result[k] for k, v in detail.items()):
                    return {"unclear": True}
                result.update(detail)
            if not previous or not (card_question or (identity_question and detail is None)):
                break
            if detail is None and re.search(r"\b(?:instead|cancel|balance|emi|dispute|email|specialist)\b", current["text"], re.I):
                break
            events = events[:previous["seq"]]
        return result if mentioned else {"unclear": True}

    def _listed(self, name, field):
        for event in reversed(self.bank.audit):
            if event["kind"] == "state_delta" or (event["kind"] == "tool_result" and event["name"] == "verify_identity"):
                break
            if event["kind"] == "tool_result" and event["name"] == name and event["ok"]:
                return event["result"][field]
        return None

    def _matching_cards(self, facts):
        return [r for r in self._listed("list_cards", "cards") or [] if all(r.get(k) == v for k, v in facts.items())]

    def _missed_card_answer(self, caller):
        """A split answer may have interrupted the model before any card terms were delivered."""
        if (caller["trusted"] or not caller["spoken"] or _CARD_TOPIC_CHANGE.search(caller["text"])
                or not self._listed("list_cards", "cards")):
            return False
        for event in reversed(self.bank.audit[:caller["seq"] - 1]):
            if event["kind"] == "played":
                if event["completed"]:
                    return (event["text"] != _REPEAT_CARD and event["text"].endswith(
                        (_WHICH_CARD, _REFUSALS["card_description_not_matched"])))
                if event["text"] or event.get("proposal_id"):
                    return False
            elif event["kind"] == "caller":
                # Only a trusted card detail may separate the delivered question from
                # this fragment. Never read the unbound fragment as a card identifier.
                detail = card_reference(event["text"], answering=True) if event["trusted"] and event["spoken"] else None
                if not detail or detail.get("unclear") or _CARD_TOPIC_CHANGE.search(event["text"]):
                    return False
            elif (event["kind"] in ("proposal", "state_delta")
                  or event["kind"] == "tool_call" and event["name"] != "list_cards"):
                return False
        return False

    def _purchase_context(self, caller, *, dispute=False, reason_answers=None):
        texts = [caller["text"]]
        sources = [caller["seq"]]
        selection = []
        end = caller["seq"] - 1
        while end:
            prior = next((e for e in reversed(self.bank.audit[:end]) if e["kind"] == "caller"), None)
            if not prior:
                break
            play = next((e for e in reversed(self.bank.audit[prior["seq"]:end]) if e["kind"] == "played"), {})
            prompt = play.get("text", "").casefold() if play.get("completed") else ""
            selecting = "?" in prompt and (any(word in prompt for word in ("which purchase", "which date", "date or amount"))
                                           or not dispute and "which installment plan" in prompt)
            identity_question = "?" in prompt and any(word in prompt for word in ("birth", "full name", "last four digits of your registered mobile"))
            asking_reason = dispute and prompt == _WHY_DISPUTE.casefold()
            if asking_reason and reason_answers is not None:
                reason_answers.add(len(texts) - 1)
            if selecting:
                selection.append(texts[-1])
            if not prior["trusted"] or not prior["spoken"] or prompt in (_REPEAT_PURCHASE.casefold(), _REPEAT_PLAN.casefold()):
                break
            if not selecting and not identity_question and not asking_reason and not ("?" in prompt and "which term" in prompt):
                break
            if identity_question and not re.search(r"\b(?:purchase|charge|dispute|emi|plans?|months?|instal{1,2}ments?|tx)\b", texts[-1], re.I):
                texts[-1] = ""
            texts.append(prior["text"])
            sources.append(prior["seq"])
            end = prior["seq"] - 1
        return texts, selection, [source for text, source in zip(texts, sources) if text]

    def _purchase_matches(self, texts, selection, dispatch):
        rows = self._listed("list_purchases", "purchases")
        if rows is None:
            dispatch(ToolCall("list_purchases", {}), "runtime", {})
            rows = self._listed("list_purchases", "purchases") or []
        return purchase_options(texts, rows, selection_replies=selection)

    def _payoff_selection(self, caller):
        if (not self.bank.identity_turn_current(caller["seq"]) or caller["intent"] in ("cancel", "affirmative")
                or _HOLD_PAYOFF.search(caller["text"])):
            return False, None, None
        texts, selection, _ = self._purchase_context(caller)
        last = next((e for e in reversed(self.bank.audit[:caller["seq"] - 1]) if e["kind"] in ("caller", "played")), {})
        active = (any(_PAYOFF.search(t) and _PLAN_NOUN.search(t) and not _HOLD_PAYOFF.search(t) for t in texts)
                  or last.get("completed") and "which installment plan" in last["text"].casefold())
        if not active:
            return False, None, None
        refs = {v.upper() for t in texts for v in re.findall(r"\bemi-c\d{3}-\d+\b", t, re.I)}
        plans = self._listed("list_emi_plans", "plans")
        if len(refs) == 1 and not purchase_description_given(plan_descriptions(texts)) and installment_term(texts) is None:
            return True, next(iter(refs)), None
        if plans is None:
            return True, None, None
        matches = payoff_options(texts, plans, selection)
        if refs:
            matches = [row for row in matches if refs == {row["id"]}]
        if len(matches) == 1:
            return True, matches[0]["id"], None
        if len(matches) > 1:
            return True, None, _list_answer({"code": "emi_plans_listed", "plans": matches}) + " " + _WHICH_PLAN
        return True, None, _REPEAT_PLAN

    def _dispute_selection(self, caller, *, proposed=""):
        """Determine which details remain before offering the model a preparation tool."""
        if not self.bank.identity_turn_current(caller["seq"]):
            return None, None, _which_dispute([]), False
        answers = set()
        texts, selection, _ = self._purchase_context(caller, dispute=True, reason_answers=answers)
        before = self.bank.audit[:caller["seq"] - 1]
        played = next((e for e in reversed(before) if e["kind"] in ("caller", "played")), {})
        question = played.get("text", "") if played.get("completed") else ""
        continuing = not _OTHER_REQUEST.search(caller["text"]) and caller["intent"] not in ("cancel", "affirmative")
        active = continuing and (any(_DISPUTE_REQUEST.search(t) and not _OTHER_REQUEST.search(t) for t in texts)
                                 or question == _WHY_DISPUTE or _WHICH_DISPUTE in question)
        rows = self._listed("list_purchases", "purchases")
        merchants = {r["merchant"] for r in rows or []}
        merchants.update(name for text in texts for name in named_merchants(text))
        reason = dispute_reason(texts, proposed, answers=answers, merchants=merchants)
        references = {value.upper() for text in texts for value in re.findall(r"\bTX-C[0-9]{3}-[0-9]+\b", text, re.I)}
        matches = purchase_options(texts, rows or [], selection_replies=selection)
        target = None
        if len(references) == 1:
            reference = next(iter(references))
            if not purchase_description_given(texts) or any(r["id"] == reference for r in matches):
                target = reference
        elif not references and len(matches) == 1:
            target = matches[0]["id"]
        if continuing and not references and matches and re.search(
                r"\b(?:actually|wait|instead|change|correct|wording|meant|sorry)\b", texts[0], re.I):
            previous = next((e for e in reversed(before) if e["kind"] in ("caller", "proposal", "state_delta")), {})
            if previous.get("action") == "raise_dispute" and previous["kind"] == "proposal":
                amended = previous["args"]["transaction_id"]
                if amended in {r["id"] for r in matches} and (target is None or target == amended):
                    target = amended
                    active = True
        if not target:
            clarification = _REPEAT_PURCHASE if rows is not None and (references or not matches) else _which_dispute(matches)
        else:
            clarification = None if reason else _WHY_DISPUTE
        return target, reason, clarification, active

    def _model_dispute(self, args, caller, dispatch):
        if not self.bank.identity_turn_current(caller["seq"]):
            return args, "dispute_reason_needed"
        target, reason, _, active = self._dispute_selection(caller, proposed=args["reason"])
        if active and target is None and self._listed("list_purchases", "purchases") is None:
            dispatch(ToolCall("list_purchases", {}), "runtime", {})
            target, reason, _, active = self._dispute_selection(caller, proposed=args["reason"])
        if not reason:
            return args, "dispute_reason_needed"
        if not active:
            return args, "purchase_change_not_requested"
        if target != args["transaction_id"]:
            return args, "purchase_selection_needed" if not target else "purchase_description_not_matched"
        return {**args, "reason": reason}, None

    def _model_installment(self, args, caller, evidence, dispatch):
        if not caller["trusted"] or not caller["spoken"]:
            return args, "purchase_selection_needed"
        texts, selection, _ = self._purchase_context(caller)
        current = texts[0].casefold()
        if re.search(r"\b(?:(?:don't|do not|never) (?:want to )?(?:convert|spread|split|enroll)|"
                     r"(?:don't|do not) want (?:an? |the )(?:[\w-]+ ){0,3}(?:emi|instal{1,2}ment plan)|"
                     r"hypothetically|fees?|policy|would it cost)\b", current):
            return args, "purchase_change_not_requested"
        if installment_term(texts) != args["term_months"]:
            return args, "term_not_supported"
        references = set(re.findall(r"\bTX-C[0-9]{3}-[0-9]+\b", " ".join(texts), re.I))
        if references:
            if len(references) != 1:
                return args, "purchase_selection_needed"
            args = {**args, "transaction_id": references.pop().upper()}
            if not any(named_merchants(text) for text in texts):
                return args, None
        matches = self._purchase_matches(texts, selection, dispatch)
        if len(matches) == 1:
            return (args, None) if matches[0]["id"] == args["transaction_id"] else (args, "purchase_description_not_matched")
        if len(matches) > 1 and re.search(r"\b(?:same purchase|make (?:that|it)|rather|change the term)\b", current):
            recent = next((e for e in reversed(self.bank.audit[:caller["seq"] - 1])
                           if e["kind"] in ("caller", "proposal", "state_delta")), {})
            if recent.get("kind") == "proposal" and recent["action"] == "convert_to_emi":
                previous = recent["args"]["transaction_id"]
                if previous in {row["id"] for row in matches}:
                    return {**args, "transaction_id": previous}, None
        return args, "purchase_selection_needed" if matches else "purchase_description_not_matched"

    def _prefetch(self, caller, evidence, results):
        name = evidence["catalog"]
        if name and name not in evidence["bank_reads"] and identity_status(self.bank.audit) == "identity_verified":
            self._tool_messages([ToolCall(name, {})], caller, evidence, results, prefetch=True)
        read = evidence["bank_reads"].get("list_purchases")
        if name == "list_purchases" and read and "purchase_details" not in evidence:
            texts, _, sources = self._purchase_context(caller)
            details = caller_installment_details(texts)
            evidence["purchase_details"] = details
            if details:
                self.bank._record("caller_purchase_details", caller_seq=caller["seq"], context_caller_seqs=sources,
                                  catalog_call_seq=read["seq"], **details)

    def _birthday_question(self, caller, played, evidence):
        last = played.get("text", "") if played.get("completed") else ""
        pending = self._partial_birthday
        if not (caller["trusted"] and caller["spoken"]):
            evidence["birthday_incomplete"] = pending is not None
            return None
        text = caller["text"]
        answering = "?" in last and ("birth" in last.casefold() or "born" in last.casefold())
        birthday = registered_birthday(text, answering=answering)
        source_seqs = [caller["seq"]]
        if pending and not birthday:
            earlier = next((e for e in reversed(self.bank.audit[:caller["seq"]-1]) if e["kind"] == "caller"), {})
            if earlier.get("seq") == pending["caller_seq"] and last == pending["question"] and played["seq"] > earlier["seq"]:
                birthday = complete_partial_birthday(pending["parts"], text)
                if birthday:
                    source_seqs.insert(0, earlier["seq"])
        if birthday:
            evidence["birthday"] = birthday
            evidence["birthday_source_seqs"] = source_seqs
            if pending:
                evidence["followup_birthday"] = birthday
            self._partial_birthday = None
            return None
        partial = partial_birthday(text, answering=answering)
        if partial:
            parts, question = partial
            self._partial_birthday = {"caller_seq": caller["seq"], "parts": parts, "question": question}
            return question
        evidence["birthday_incomplete"] = pending is not None
        return incomplete_birth_date(text, last)

    def _tool_messages(self, calls, caller, evidence, results, *, source="runtime", prefetch=False, response_reasoning=()):
        entries, responses = [], []
        terminal = None
        first_result = len(results)
        recovery = evidence.get("otp_recovery") if source == "model" else None

        def dispatch(call, actor, args, denial=None):
            nonlocal terminal
            if call.name == "verify_otp" and evidence["code"] is not None and terminal is None:
                args = {"code": evidence["code"]}
            self._tool_serial += 1
            call_id = call.id or f"call_{self._tool_serial}"
            attempt = self.bank._record("agent_tool_attempt", name=call.name, source=actor,
                                        caller_seq=caller["seq"], attempt_id=self._tool_serial,
                                        **({"provider_tool_call_id": call.id} if actor == "model" and call.id else {}))
            entries.append({"id": call_id, "type": "function", "function": {
                "name": call.name, "arguments": json.dumps(args, ensure_ascii=False)}})
            saved = evidence["bank_reads"].get(call.name)
            reused = None
            if terminal is not None:
                result = self._tool_refusal(call.name, caller, "caller_turn_required")
            elif denial:
                result = self._tool_refusal(call.name, caller, denial)
            elif call.name == "verify_otp" and evidence["code"] is None:
                result = self._tool_refusal(call.name, caller, "otp_caller_code_required")
            elif call.name == "handoff_to_human" and not evidence["handoff"]:
                result = self._tool_refusal(call.name, caller, "handoff_consent_required")
            elif saved and args == saved["args"]:
                # A model can request a read that was already performed on this
                # caller's turn. Keep its attempt linked to the actual bank result.
                result = saved["result"]
                reused = saved["seq"]
            else:
                result = self.bank.invoke(call.name, args)
                if result["ok"] and (call.name in ("list_cards", "list_purchases", "list_emi_plans") or
                                     (prefetch and call.name == "verify_identity")):
                    evidence["bank_reads"][call.name] = {"args": args, "result": result, "seq": self.bank.audit[-1]["call_seq"]}
                if call.name == "verify_otp":
                    evidence["code"] = None
            self.bank._record("agent_tool_outcome", name=call.name, source=actor, attempt_seq=attempt["seq"],
                              code=result["code"], ok=result["ok"], **({"reused_call_seq": reused} if reused else {}))
            responses.append({"role": "tool", "tool_call_id": call_id,
                              "content": json.dumps(result, ensure_ascii=False)})
            results.append(result)
            if terminal is None and not (prefetch and result["code"] in _INVENTORIES):
                terminal = self._bank_reply(call.name, result, caller)

        for call in calls:
            args = call.arguments
            denial = None
            if (any(r["code"] in ("otp_not_requested", "otp_eligibility_required") for r in results[first_result:])
                    or (recovery and (len(calls) != 1 or call.name != recovery))):
                dispatch(call, source, args, "otp_eligibility_required")
                continue
            if source == "model" and terminal is None and identity_status(self.bank.audit) == "identity_verified":
                contact = evidence.get("contact")
                if (call.name == "send_otp" and (contact or requested_otp_check(caller["text"]) == "update_contact")
                        and not any(r["code"] == "otp_required" for r in results[first_result:])):
                    dispatch(call, source, args, "otp_eligibility_required")
                    continue
                if call.name == "update_contact":
                    if not contact or not contact.matches(args) or not self.bank.identity_turn_current(caller["seq"]):
                        dispatch(call, source, args, "contact_details_needed")
                        continue
                    args = contact.arguments.copy()
                    self.bank._record("contact_request_basis", caller_seq=caller["seq"], source_caller_seqs=list(contact.caller_seqs))
            if call.name == "verify_identity" and isinstance(args, dict) and args.keys() == {"date_of_birth", "full_name", "mobile_last4"}:
                # Selecting verification is a model decision. None of its proposed
                # factor values supply evidence to the bank.
                args = {"date_of_birth": "", "full_name": "", "mobile_last4": "", **self.bank.identity_arguments(caller["seq"])}
            if (terminal is None and source == "model" and call.name == "raise_dispute"
                    and isinstance(args, dict) and args.keys() == {"transaction_id", "reason"}
                    and isinstance(args["transaction_id"], str) and isinstance(args["reason"], str)
                    and identity_status(self.bank.audit) == "identity_verified"):
                args, denial = self._model_dispute(args, caller, dispatch)
            if (terminal is None and source == "model" and call.name == "convert_to_emi"
                    and isinstance(args, dict) and args.keys() == {"transaction_id", "term_months"}
                    and identity_status(self.bank.audit) == "identity_verified"):
                args, denial = self._model_installment(args, caller, evidence, dispatch)
            if (terminal is None and source == "model" and call.name == "foreclose_emi"
                    and identity_status(self.bank.audit) == "identity_verified"):
                active, target, _ = self._payoff_selection(caller)
                if active and not target and self._listed("list_emi_plans", "plans") is None:
                    dispatch(ToolCall("list_emi_plans", {}), "runtime", {})
                    active, target, _ = self._payoff_selection(caller)
                if not active:
                    denial = "plan_change_not_requested"
                elif not target or args != {"emi_id": target}:
                    denial = "plan_selection_needed" if not target else "plan_description_not_matched"
            if (terminal is None and source == "model" and call.name in ("block_card", "unblock_card")
                    and isinstance(args, dict) and set(args) == {"card_id"} and isinstance(args["card_id"], str)
                    and identity_status(self.bank.audit) == "identity_verified"):
                facts = self._card_description(caller, require_same_receipt=bool(recovery))
                if not self.bank.identity_turn_current(caller["seq"]):
                    denial = "card_selection_needed"
                elif "explicit" in facts and ("last4" not in facts or facts["explicit"].endswith(facts["last4"])):
                    if recovery and args["card_id"] != facts["explicit"]:
                        denial = "card_selection_needed"
                    else:
                        args = {"card_id": facts["explicit"]}
                else:
                    cards = self._listed("list_cards", "cards")
                    if cards is None:
                        dispatch(ToolCall("list_cards", {}), "runtime", {})
                        cards = self._listed("list_cards", "cards") or []
                    matches = self._matching_cards(facts)
                    if len(matches) == 1 and not facts.get("unclear"):
                        row = matches[0]
                        if recovery:
                            selected = args["card_id"]
                            if selected != row["id"] and not (selected == row["last4"] and
                                    sum(card["last4"] == selected for card in cards) == 1):
                                denial = "card_selection_needed"
                        else:
                            args = {"card_id": row["id"]}
                    else:
                        denial = "card_selection_needed" if len(matches) > 1 or facts.get("unclear") else "card_description_not_matched"
            dispatch(call, source, args, denial)
        message = {"role": "assistant", "content": None, "tool_calls": entries}
        if response_reasoning:
            message["_response_reasoning"] = list(response_reasoning)
        self._messages.append(message)
        self._messages.extend(responses)
        return terminal

    def _bank_reply(self, name, result, caller):
        code = result["code"]
        if code == "otp_eligibility_required":
            return None
        if code in _INVENTORIES and _asked_for_list(code, caller["text"]):
            return _list_answer(result)
        if code == "card_selection_needed" and caller["trusted"] and caller["spoken"]:
            facts = self._card_description(caller)
            matches = self._matching_cards(facts)
            if len(matches) > 1:
                return _list_answer({"code": "cards_listed", "cards": matches}) + " " + _WHICH_CARD
        if code == "card_status_ineligible":
            if result.get("status") == "retired":
                verb = "unblocked" if name == "unblock_card" else "blocked"
                return f"That card is retired and can't be {verb}."
            if result.get("status") in ("active", "blocked"):
                return f"That card is already {result['status']}."
        if code == "committed":
            receipt = result.get("receipt")
            if not receipt or result.get("receipt_delivered"):
                return "I've already recorded your confirmation for that request."
            return receipt["spoken_text"]
        if name == "commit_action":
            return _NO_COMMIT
        if code == "confirmation_required":
            return result["readback"]
        if code in ("handoff_queued", "balance"):
            return result["spoken_text"]
        if code == "sent":
            return _OTP_PROMPT
        if code == "otp_required" and result.get("already_sent"):
            return _OTP_PROMPT
        if code == "otp_caller_code_required":
            otp = next((e for e in reversed(self.bank.audit) if e["kind"] in
                        ("otp_sent", "otp_resent", "otp_locked", "otp_revoked", "otp_used")), {})
            return _REPEAT_CODE if otp.get("kind") in ("otp_sent", "otp_resent") else "There isn't a code to check for this request."
        if code == "handoff_consent_required":
            return "Understood." if _NO_CHANGE.search(caller["text"]) else HANDOFF_OFFER
        if code == "identity_failed":
            return "Those details didn't match. " + _identity_question(self.bank.incoming_path == "registered_mobile")
        if code == "identity_evidence_required":
            fields = {"full_name": "name", "date_of_birth": "birth", "mobile_last4": "mobile"}
            missing = " ".join(fields[k] for k in result["missing_factors"])
            return _identity_question(self.bank.incoming_path == "registered_mobile", missing)
        return _REFUSALS.get(code)

    def _record_decision(self, response, started, caller, *, completed):
        super()._record_model(response, completed=completed)
        if not response.request_id:
            return
        # A superseded turn can finish in another thread; match the unique provider receipt.
        event = next(item for item in reversed(self.model_events) if item["request_id"] == response.request_id)
        event.update(caller_seq=caller["seq"], elapsed_ms=round((perf_counter() - started) * 1000, 3))
        if getattr(response, "provider_api", None) == "responses":
            event.update(provider_api="responses", response_id=response.response_id, cached_input_tokens=response.cached_input_tokens,
                         cache_write_tokens=response.cache_write_tokens)
        issued = []
        for call in getattr(response, "tool_calls", ()):
            item = {"id": call.id, "name": call.name}
            args = call.arguments if isinstance(call.arguments, dict) else {}
            if call.name in ("block_card", "unblock_card"):
                card = args.get("card_id")
                item["target_args"] = {"card_id": card} if isinstance(card, str) and re.fullmatch(
                    r"(?:CARD-C[0-9]{3}-[0-9]+|[0-9]{4})", card, re.I) else {}
            elif call.name == "convert_to_emi":
                target = {}
                tx = args.get("transaction_id")
                if isinstance(tx, str) and re.fullmatch(r"TX-C[0-9]{3}-[0-9]+", tx, re.I):
                    target["transaction_id"] = tx
                term = args.get("term_months")
                if type(term) is int and 0 < term < 100:
                    target["term_months"] = term
                item["target_args"] = target
            issued.append(item)
        if completed:
            event["issued_tools"] = issued
        if caller.get("input_turn_id") is not None:
            event["input_turn_id"] = caller["input_turn_id"]
        if getattr(response, "reasoning_tokens", None) is not None:
            event["reasoning_tokens"] = response.reasoning_tokens

    def respond(self, caller_text, *, trusted=True, spoken=True, on_token=None, on_model_token=None,
                turn_scope=nullcontext):
        results = []
        with turn_scope():
            if self._pending_message is not None:
                self.mark_played("", completed=False)
            caller = self.bank.on_caller(caller_text, trusted=trusted, spoken=spoken)
            self._messages.append({"role": "user", "content": caller_text})
            played = next((e for e in reversed(self.bank.audit) if e["kind"] == "played"), {})
            last = played["text"] if played.get("completed") else ""
            contact = contact_request(self.bank.audit, caller)
            self.bank.note_contact_request(caller["seq"], contact.arguments if contact else None,
                                           contact.caller_seqs if contact else (), withdrawn_fields=withdrawn_contact_fields(caller))
            code, only_code = read_code(caller_text)
            evidence = self.bank.bind_caller_evidence(caller["seq"], code=code,
                                                       specialist_requested=requests_handoff(caller_text, last_played=last))
            evidence["catalog"] = None
            evidence["bank_reads"] = {}
            if evidence["handoff_complete"]:
                return self._speak(HANDOFF_RECEIPT, on_token)
            if evidence["handoff"]:
                call = ToolCall("handoff_to_human", {"reason": "Caller requested specialist support."})
                return self._speak(self._tool_messages([call], caller, evidence, results), on_token)
            if self._missed_card_answer(caller):
                return self._speak(_REPEAT_CARD, on_token)
            if evidence["code"] is not None:
                verify = ToolCall("verify_otp", {"code": evidence["code"]})
                text = self._tool_messages([verify], caller, evidence, results)
                same_unblock = evidence["otp_request"]["name"] == "unblock_card" and repeats_unblock(caller_text, code)
                if text is None and results[-1]["code"] == "otp_verified" and (only_code or same_unblock):
                    # The caller answered the challenge without making a different
                    # request. Recheck the eligibility of that exact bank-held target.
                    prepare = ToolCall(**evidence["otp_request"])
                    text = self._tool_messages([prepare], caller, evidence, results)
                if text is not None:
                    return self._speak(text, on_token)
            if identity_status(self.bank.audit) in ("identity_required", "identity_failed"):
                if disclaims_own_identity(caller_text):
                    self._partial_birthday = None
                    self.bank.bind_identity_factors(caller["seq"], {k: (None, [caller["seq"]]) for k in self.bank.required_identity_fields})
                elif self.bank.identity_turn_current(caller["seq"]):
                    partial = self._birthday_question(caller, played, evidence)
                    updates = {}
                    if self.bank.incoming_path == "fallback":
                        updates = {field: (value, [caller["seq"]]) for field, value in fallback_readings(caller_text, last).items()}
                    if evidence.get("birthday") or partial or mentions_birthday(caller_text):
                        updates["date_of_birth"] = (evidence.get("birthday"), evidence.get("birthday_source_seqs", [caller["seq"]]))
                    self.bank.bind_identity_factors(caller["seq"], updates)
                    if partial:
                        return self._speak(partial, on_token)
                else:
                    self._partial_birthday = None
                # The bank may just have bound an answer to an identity question
                # following an earlier caller-supplied replacement.
                if not contact:
                    contact = contact_request(self.bank.audit, caller)
            evidence["contact"] = contact
            if caller["trusted"] and caller["spoken"]:
                texts, _, _ = self._purchase_context(caller)
                catalog = requested_catalog(" ".join(texts))
                if catalog == "list_cards" and (card_reference(caller_text) or {}).get("explicit"):
                    catalog = None
                evidence["catalog"] = catalog
                status = identity_status(self.bank.audit)
                if catalog and self.bank.incoming_path == "registered_mobile" and status in ("identity_required", "identity_failed"):
                    birthday = evidence.get("birthday")
                    if birthday:
                        verify = ToolCall("verify_identity", {"full_name": "", "mobile_last4": "", "date_of_birth": birthday})
                        text = self._tool_messages([verify], caller, evidence, results, prefetch=True)
                        if text:
                            return self._speak(text, on_token)
                self._prefetch(caller, evidence, results)
        for _ in range(self.max_rounds):
            with turn_scope():
                messages = self.messages
                tools = deepcopy(TOOL_SCHEMAS)
                dispute_question = None
                can_dispute = can_select_card = can_pay_off = False
                if identity_status(self.bank.audit) == "identity_verified":
                    payoff, plan_id, question = self._payoff_selection(caller)
                    if payoff and plan_id is None and self._listed("list_emi_plans", "plans") is None:
                        self._tool_messages([ToolCall("list_emi_plans", {})], caller, evidence, results, prefetch=True)
                        payoff, plan_id, question = self._payoff_selection(caller)
                        messages = self.messages
                    if payoff and question:
                        return self._speak(question, on_token)
                    can_pay_off = bool(payoff and plan_id)
                    if self.bank.identity_turn_current(caller["seq"]):
                        card = self._card_description(caller)
                        can_select_card = bool(card.get("explicit")) or len(self._matching_cards(card)) == 1
                    target, reason, dispute_question, active = self._dispute_selection(caller)
                    if active and not target and self._listed("list_purchases", "purchases") is None:
                        self._tool_messages([ToolCall("list_purchases", {})], caller, evidence, results, prefetch=True)
                        target, reason, dispute_question, active = self._dispute_selection(caller)
                        messages = self.messages
                    if active and dispute_question:
                        return self._speak(dispute_question, on_token)
                    can_dispute = bool(active and target and reason)
                    if can_dispute:
                        messages.append({"role": "developer", "content":
                            "The caller has identified a purchase and explained the dispute in their own words: "
                            + json.dumps(reason) + ". Match the caller's description to the statement and use the "
                            "corresponding bank tool for the requested purchase."})
                if not can_dispute:
                    tools = [tool for tool in tools if tool["function"]["name"] != "raise_dispute"]
                if not can_pay_off:
                    tools = [tool for tool in tools if tool["function"]["name"] != "foreclose_emi"]
                if not can_select_card:
                    tools = [tool for tool in tools if tool["function"]["name"] not in ("block_card", "unblock_card")]
                if evidence["contact"] and identity_status(self.bank.audit) == "identity_verified":
                    tools = [tool for tool in tools if tool["function"]["name"] != "send_otp"]
                    messages.append({"role": "developer", "content":
                        "The caller supplied these replacement details: " + json.dumps(evidence["contact"].arguments) +
                        ". Check eligibility with update_contact. An empty field keeps the existing value. "
                        "The bank handles sending the code after an eligible check."})
                if evidence.get("otp_recovery"):
                    messages.append({"role": "developer", "content": _OTP_CHECK_INSTRUCTION})
                    if evidence["otp_recovery"] == "update_contact":
                        tools = [tool for tool in tools if tool["function"]["name"] == "update_contact"]
                if evidence.get("purchase_details"):
                    messages.append({"role": "developer", "content":
                        "Caller-stated purchase details: " + json.dumps(evidence["purchase_details"]) +
                        ". Compare the merchant pronunciation, purchase date and amount yourself across every listed "
                        "purchase. If one record fits the requested change, choose the appropriate bank tool and record "
                        "now. Ask for a distinguishing detail if records tie or the description conflicts."})
            started = perf_counter()
            try:
                reply = self.model.complete(messages, tools,
                                            on_token=(lambda fragment: on_model_token()) if on_model_token else None)
            except ModelError as error:
                self._record_decision(error, started, caller, completed=False)
                raise
            self._record_decision(reply, started, caller, completed=True)
            with turn_scope():
                first_result = len(results)
                recovery = evidence.get("otp_recovery")
                if reply.tool_calls:
                    text = self._tool_messages(reply.tool_calls, caller, evidence, results, source="model",
                                               response_reasoning=reply.reasoning_items)
                    if text is None and results[-1]["code"] == "otp_required":
                        text = self._tool_messages([ToolCall("send_otp", {})], caller, evidence, results)
                    if text is None and results[-1]["code"] == "identity_verified":
                        self._prefetch(caller, evidence, results)
                else:
                    text = _clarification(reply.text, identity_status(self.bank.audit),
                                          self.bank.incoming_path == "registered_mobile", caller_text, results)
                    if text == _WHY_DISPUTE and dispute_question and self._listed("list_purchases", "purchases") is not None:
                        text = dispute_question
                    if text == _WHICH_CARD and self.bank.identity_turn_current(caller["seq"]):
                        matches = self._matching_cards(self._card_description(caller))
                        if len(matches) > 1:
                            text = _list_answer({"code": "cards_listed", "cards": matches}) + " " + text
                if recovery and (not reply.tool_calls or text is None):
                    text = _OTP_QUESTIONS[recovery]
                if not recovery:
                    premature = any(r["code"] in ("otp_not_requested", "otp_eligibility_required") for r in results[first_result:])
                    retired = (not reply.tool_calls and (card_reference(caller_text) or {}).get("status") == "retired")
                    if premature or retired:
                        action = None
                        if self.bank.identity_turn_current(caller["seq"]) and identity_status(self.bank.audit) == "identity_verified":
                            action = "update_contact" if evidence["contact"] else requested_otp_check(caller_text)
                        if action and (premature or action == "unblock_card"):
                            evidence["otp_recovery"] = action
                            continue
                        if premature:
                            text = _NO_OTP
                if text is not None:
                    return self._speak(text, on_token)
        with turn_scope():
            return self._speak(_OTP_QUESTIONS.get(evidence.get("otp_recovery"), "I couldn't finish that request."), on_token)
