"""Caller-facing questions for incomplete identity details and leaked tool conventions."""

import re

from .voice.dob_words import _year


_BIRTH = re.compile(r"\b(?:date of birth|birth ?date|birthday|dob|born)\b", re.I)
_ASK = re.compile(r"\?|\b(?:please|confirm|tell|give|share|provide|repeat|enter|need|require[ds]?)\b", re.I)
_IDENTITY = re.compile(r"\b(?:identity|verification|verify (?:you|your identity|your account))\b", re.I)
_NAME = re.compile(r"\b(?:full[ _]name|registered name|name on (?:the|your) account)\b", re.I)
_MOBILE = re.compile(r"\b(?:mobile_last4|(?:last|final) (?:four|4) (?:digits|numbers)|mobile suffix)\b", re.I)
_PRIVATE_FIELD = re.compile(r"\b(?:verify_identity|date_of_birth|full_name|mobile_last4|identity_(?:failed|locked|required))\b", re.I)
_DATE_FORMAT = re.compile(
    r"\b(?:yyyy|yy|mm|dd)(?=[ /.-]*(?:yyyy|yy|mm|dd)\b)|\b(?:yyyymmdd|ddmmyyyy|mmddyyyy)\b"
    r"|\b(?:iso[- ]?8601|year[-/]month[-/]day|year first|(?:four|4)[- ]digit year|\d{4}-\d{2}-\d{2})\b", re.I)
_CONVENTION = re.compile(r"\b(?:iso|format(?:ted)?|schema|arguments?|empty string)\b", re.I)
_FORMAT_ONLY = re.compile(
    r"(?:please |could you |can you )?(?:use |follow |(?:give|say|provide|share|repeat|enter) (?:it|that|the date) )?"
    r"(?:(?:in|as|the|date|format|pattern|order|please|iso|8601|yyyy|yy|mm|dd|year|month|day)\b[\s./,?!:()\-]*)+", re.I)
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DAY = r"(?:0?[1-9]|[12][0-9]|3[01])(?:st|nd|rd|th)?"
_BIRTH_PREFIX = re.compile(r"^(?:my (?:date of birth|birth ?date|birthday|dob)(?: is|['’]s)|i was born (?:in|on))\s+", re.I)
_DAY_QUESTION = "What day of the month is your birthday?"
_YEAR_QUESTION = "What year were you born?"


def identity_status(audit):
    """Only a bank decision can establish, revoke or lock identity."""
    for event in reversed(audit):
        if event["kind"] == "tool_result" and event["name"] == "verify_identity":
            code = event["result"]["code"]
            if code in ("identity_verified", "identity_locked", "identity_failed"):
                return code
    return "identity_required"


def incomplete_birth_date(caller, last_played):
    """Recognize only a standalone partial DOB, never extract a value for verification."""
    text = caller.strip().rstrip(".!?").strip()
    lead = _BIRTH_PREFIX.match(text)
    if lead:
        text = text[lead.end():]
    elif _BIRTH.search(last_played) and _ASK.search(last_played):
        text = re.sub(r"^(?:it['’]s|it is|in|on)\s+", "", text, flags=re.I)
    else:
        return None
    if last_played != _YEAR_QUESTION:
        if re.fullmatch(r"(?:0?[1-9]|1[0-2])\s*/\s*[0-9]{4}", text):
            return _DAY_QUESTION
        month_year = re.fullmatch(rf"{_MONTH}[, ]+(?:of\s+)?(.+)", text, re.I)
        if month_year:
            words = month_year[1].casefold().replace("-", " ").split()
            # “December twenty four” can mean the day. Only accept a clear year.
            if _year(words) is not None and not (len(words) == 2 and words[0] == "twenty"
                                                  and words[1] in "one two three four five six seven eight nine".split()):
                return _DAY_QUESTION
    if last_played != _DAY_QUESTION and re.fullmatch(rf"(?:{_MONTH}\s+{_DAY}|{_DAY}\s+(?:of\s+)?{_MONTH})", text, re.I):
        return _YEAR_QUESTION
    return None


def caller_question(reply, *, registered, status, last_played, caller):
    """Leave ordinary replies alone. Replace technical identity wording with spoken questions."""
    if status == "identity_verified":
        return reply
    date_format = _DATE_FORMAT.search(reply)
    dob = bool(_BIRTH.search(reply) or re.search(r"\bdate_of_birth\b", reply, re.I))
    name = bool(_NAME.search(reply))
    mobile = bool(_MOBILE.search(reply))
    private = _PRIVATE_FIELD.search(reply)
    if not private:
        if not (date_format or _CONVENTION.search(reply)):
            return reply
        if (dob or name or mobile or _IDENTITY.search(reply)) and _ASK.search(reply):
            dob = dob or bool(date_format)
        else:
            # A short follow-up can refer back to the caller's DOB as “it”.
            dob_context = (_BIRTH.search(last_played) and _ASK.search(last_played)) or _BIRTH_PREFIX.match(caller.strip())
            if not (dob_context and _FORMAT_ONLY.fullmatch(reply.strip())):
                return reply
            dob = True
    if status == "identity_locked":
        return "I couldn’t verify your identity. Would you like me to connect you with a specialist?"
    if registered:
        return "What’s your date of birth?"
    if not any((dob, name, mobile)):
        if status == "identity_failed":
            return "I couldn’t verify those details. Could you give me your full name, date of birth and the last four digits of your registered mobile number again?"
        dob, name, mobile = True, True, True
    details = [field for needed, field in (
        (name, "your full name"), (dob, "your date of birth"),
        (mobile, "the last four digits of your registered mobile number")) if needed]
    if len(details) == 1:
        return ("What are " if mobile else "What’s ") + details[0] + "?"
    return "Could you tell me " + ", ".join(details[:-1]) + " and " + details[-1] + "?"
