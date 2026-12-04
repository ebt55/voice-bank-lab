"""General caller-spoken identity evidence grounding without account lookups."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re

from agent.identity_evidence import (
    _NAME_VALUE,
    _SOCIAL,
    _SUFFIX_VALUE,
    _clauses,
    _name,
    disclaims_own_identity,
    fallback_readings,
    mentions_birthday,
)
from agent.identity_questions import incomplete_birth_date
from agent.spoken_input import _DAYS, _digit_string
from agent.voice.dob_words import SMALL, TENS, _under_hundred, _year

_MONTHS_EXTENDED: dict[str, int] = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}
_MONTH_RE = "(?:" + "|".join(sorted(_MONTHS_EXTENDED, key=len, reverse=True)) + r")\.?"
_DAY_WORDS_MAP: dict[str, int] = {
    **_DAYS,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "twenty one": 21, "twenty two": 22,
    "twenty three": 23, "twenty four": 24, "twenty five": 25, "twenty six": 26, "twenty seven": 27,
    "twenty eight": 28, "twenty nine": 29, "thirty": 30, "thirty one": 31,
}
_DAY_TOKEN_RE = r"(?:[0-9]{1,2}(?:st|nd|rd|th)?|" + "|".join(sorted(_DAY_WORDS_MAP, key=len, reverse=True)) + ")"
_DATE_RE = re.compile(
    rf"\b(?:(?P<m1>{_MONTH_RE})[\s,]+(?:the\s+)?(?P<d1>{_DAY_TOKEN_RE})"
    rf"|(?P<d2>{_DAY_TOKEN_RE})\s+(?:of\s+)?(?P<m2>{_MONTH_RE}))"
    r"(?:[\s,]+(?P<y>[0-9]{4}))?\b",
    re.IGNORECASE,
)
_BIRTH_LABEL_RE = re.compile(
    r"\b(?:my\s+(?:birthday|birth\s*date|date\s+of\s+birth|dob)(?:\s+is|'s)?|"
    r"i\s+was\s+born(?:\s+on|\s+in)?|"
    r"meri\s+(?:date\s+of\s+birth|birthday)(?:\s+hai)?|"
    r"mera\s+janm(?:\s+din)?)\s+",
    re.IGNORECASE,
)
_BARE_BIRTH_RE = re.compile(
    r"(?:^|[.!?;,]\s*)(?:(?:sure|ji|yes|okay|ok)[, ]+)?"
    r"(?:birth\s*date|birthday|date\s+of\s+birth|dob|born(?:\s+on|\s+in)?)(?:\s+is|\s*[:=])?\s+",
    re.IGNORECASE,
)
_AFTER_DATE_RE = re.compile(r"\s+for\s+(?:my|the)\s+(?:birth\s*date|birthday|date\s+of\s+birth|dob)\b", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bjan)(?<!\bfeb)(?<!\bmar)(?<!\bapr)(?<!\bjun)(?<!\bjul)(?<!\baug)(?<!\bsep)(?<!\bsept)(?<!\boct)(?<!\bnov)(?<!\bdec)[.!?;]",
    re.IGNORECASE,
)
_BIRTH_BOUNDARY_RE = re.compile(
    r"(?<!\bjan)(?<!\bfeb)(?<!\bmar)(?<!\bapr)(?<!\bjun)(?<!\bjul)(?<!\baug)(?<!\bsep)(?<!\bsept)(?<!\boct)(?<!\bnov)(?<!\bdec)[.!?;]"
    r"|\s+hai\b|,?\s+and\s+(?=(?:my|i|please|the|registered|convert|block|unblock|dispute|change|update)\b)"
    r"|,\s*(?=(?:aur\s+|my\s+|the\s+|registered\s+|mobile\b|phone\b|last\s+(?:four|4)\b|convert\b|block\b|unblock\b|change\b|update\b|check\b|dispute\b|[0-9]+\s*months?\b))",
    re.IGNORECASE,
)
_UNCERTAIN_BIRTH_RE = re.compile(
    r"\b(?:if|whether|suppose|example|pretend|never|not|maybe|perhaps|or|instead|actually|sorry|guess|unsure)\b|n['’]t\b",
    re.IGNORECASE,
)
_THIRD_PARTY_PREFIX_RE = re.compile(
    r"\b(?:his|her|their|your|someone(?:\s+else)?|friend|mother|father|brother|sister|wife|husband|son|daughter|colleague|client|behalf|calling\s+about)\b",
    re.IGNORECASE,
)
_THIRD_PARTY_ACCOUNT_RE = re.compile(
    r"\b(?:calling|asking)\s+(?:about|for)\s+(?:his|her|their|someone|my\s+(?:friend|mother|father|brother|sister|wife|husband|son|daughter|colleague|client))"
    r"|\b(?:on\s+behalf\s+of|(?:his|her|their|someone\s+else(?:'s)?)\s+account)\b",
    re.IGNORECASE,
)
_RETRACTION_RE = re.compile(
    r"\b(?:wrong|incorrect|withdrawn|not\s+mine|wasn't\s+mine|old|discard|forget|ignore|instead|never\s+mind|i\s+meant)\b"
    r"|\bnot\s+my\s+(?:name|number|mobile|phone|birthday|birth\s*date|dob|date)\b"
    r"|(?:^|[.!?;]\s*)(?:no|nahi|nahin|wait)[,\s]+"
    r"|\b(?:actually|wait|sorry),?\s+(?:no|i\s+meant|that(?:'s|\s+is|\s+was)\s+(?:not|wrong))\b",
    re.IGNORECASE,
)
_FALLBACK_NEG_RE = re.compile(
    r"\b(?:no|not|never|maybe|perhaps)\b|n['’]t\b|\bnot\s+my\s+\w+\b",
    re.IGNORECASE,
)
_NON_PERSON_NAME_EXTRA_RE = re.compile(
    r"\b(?:urgent|emergency|asap|important|help|problem|issue|stolen|lost|locked|blocked|fraud|dispute|please|thanks|thank)\b",
    re.IGNORECASE,
)
_PERSONAL_NAME_QUESTION_RE = re.compile(
    r"\b(?:your\s+(?:(?:full|registered|legal)\s+)*name|"
    r"name\s+(?:(?:listed|printed|registered)\s+)?on\s+your\s+(?:card|account))\b[^.!?]*\?",
    re.IGNORECASE,
)
_GENERIC_INTRO_RE = re.compile(r"^(?:i(?:'m| am)|this is)\s+", re.IGNORECASE)
_DISOWNED_NAME_RE = re.compile(
    r"\b(?:not my|(?:don't|do not) use (?:my|that|the))\s+(?:(?:full|registered)\s+)?name\b", re.IGNORECASE,
)
_NAME_ACK_RE = re.compile(
    r"\b(?:here|there|ready|sure|certain|confident|positive|available|waiting|listening|"
    r"right|correct|understand|understood|confirm(?:ed)?|agree(?:d)?|proceed|"
    r"got it|go ahead|all set|sounds good|that works|yes|yeah|yep|okay|ok)\b"
    r"|^i\s+(?:can|will|would|have|know|see|think|believe|do)\b",
    re.IGNORECASE,
)
_SELF_IDENTITY_AFTER_RE = re.compile(
    r"\b(?:my\s+(?:birthday|birth\s*date|date\s+of\s+birth|dob|registered|mobile|phone)|i\s+was\s+born)\b",
    re.IGNORECASE,
)
_NON_PERSON_ENTITY_RE = re.compile(
    r"\b(?:appliances|electronics|solutions|motors|foods|mart|travels|holdings|services|systems)\b",
    re.IGNORECASE,
)
_PURCHASE_CONTEXT_RE = re.compile(
    r"\b(?:purchase|charge|order|transaction|receipt|merchant|payment|statement|dispute|emi|installment|instalment|convert|foreclose)\b",
    re.IGNORECASE,
)
_CARD_CONTEXT_RE = re.compile(r"\b(?:card|debit|credit)\b", re.IGNORECASE)
_MOBILE_LABEL_RE = re.compile(
    r"(?:(?:my|the)\s+)?(?:registered\s+)?(?:mobile|phone)(?:\s+number)?"
    r"(?:\s+(?:ends?|ending)(?:\s+(?:in|with|at))?|\s*(?:ke\s+)?(?:last|final)\s+(?:four|4)(?:\s+(?:digits|numbers))?(?:\s+(?:are|is))?)"
    r"|(?:the\s+)?(?:last|final)\s+(?:four|4)(?:\s+(?:digits|numbers))?\s+(?:of|on)\s+(?:my|the)\s+(?:registered\s+)?(?:mobile|phone)(?:\s+number)?(?:\s+(?:are|is))?"
    r"|\bmobile\s+suffix(?:\s+is)?",
    re.IGNORECASE,
)
_BIRTH_QUESTIONS = {
    "month": "What month is your birthday?",
    "day": "What day of the month is your birthday?",
    "year": "What year were you born?",
}
_FULL_BIRTH_QUESTION = "Could you say your full date of birth, including the month name?"
_BIRTH_WORDS = (
    set(_MONTHS_EXTENDED)
    | set(SMALL)
    | set(TENS)
    | {w for day in _DAY_WORDS_MAP for w in day.split()}
    | {"the", "of", "and", "oh", "thousand", "hundred", "uh", "um"}
)


def _clean_month(token: str) -> int | None:
    return _MONTHS_EXTENDED.get(token.casefold().rstrip("."))


def _parse_day_token(raw: str) -> int | None:
    cleaned = re.sub(r"[-]+", " ", raw.casefold().strip())
    m = re.fullmatch(r"([0-9]{1,2})(?:st|nd|rd|th)?", cleaned)
    if m:
        val = int(m[1])
        return val if 1 <= val <= 31 else None
    val = _DAY_WORDS_MAP.get(cleaned)
    return val if val is not None and 1 <= val <= 31 else None


def _parse_birth_date_fragment(fragment: str) -> str | None:
    """Parse a single unambiguous date fragment into ISO YYYY-MM-DD (returns None if ambiguous or incomplete)."""
    text = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", fragment.casefold().strip(" ,.;!?"))
    text = re.sub(r"^(?:the|on)\s+", "", text)
    if not text:
        return None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        year, month, day = map(int, text.split("-"))
    elif match := re.fullmatch(r"([0-9]{1,2})[/.\-]([0-9]{1,2})[/.\-]([0-9]{4})", text):
        first, second, year = map(int, match.groups())
        if first != second and first <= 12 and second <= 12:
            return None  # Ambiguous numeric month/day order; must ask caller!
        month, day = (second, first) if first > 12 else (first, second)
    elif match := _DATE_RE.match(text):
        month_tok = match["m1"] or match["m2"]
        day_tok = match["d1"] or match["d2"]
        month = _clean_month(month_tok)
        day = _parse_day_token(day_tok)
        year = int(match["y"]) if match["y"] else None
        tail = text[match.end() :].strip(" ,")
        if tail and year:
            return None
        if year is None:
            year = _year(tail.split()) if tail else None
        if not (month and day and year):
            return None
    else:
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _sentence_bounds_at(text: str, pos: int) -> tuple[int, int, str]:
    """Return (start, end_exclusive, delimiter) of the sentence containing `pos`."""
    start = 0
    for match in _SENTENCE_SPLIT_RE.finditer(text):
        if match.start() >= pos:
            return start, match.end(), match[0]
        start = match.end()
    return start, len(text), ""


def _extract_birthday_clause(utterance: str, *, answering: bool) -> tuple[str | None, bool]:
    text = utterance.casefold().replace("’", "'").strip()
    if not text:
        return None, False
    labels = list(_BIRTH_LABEL_RE.finditer(text))
    if not labels:
        labels = list(_BARE_BIRTH_RE.finditer(text))
    if len(labels) == 1:
        label = labels[0]
        prefix = _SENTENCE_SPLIT_RE.split(text[: label.start()])[-1]
        if label.re is _BARE_BIRTH_RE and label[0].startswith((".", "!", "?", ";")):
            prefix = ""
        tail = text[label.end() :]
        sentence_end = _SENTENCE_SPLIT_RE.search(tail)
        if sentence_end and tail[sentence_end.start()] == "?":
            return None, True
        value = _BIRTH_BOUNDARY_RE.split(tail, maxsplit=1)[0]
        remainder = tail[len(value) :].lstrip(" ,.;!?")
        remainder_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(remainder) if s.strip()]
        same_or_followup_retraction = bool(
            remainder_sentences
            and _RETRACTION_RE.search(remainder_sentences[0])
            and not _PURCHASE_CONTEXT_RE.search(remainder_sentences[0])
        )
        if not same_or_followup_retraction and len(remainder_sentences) > 1:
            second = remainder_sentences[1]
            if not _PURCHASE_CONTEXT_RE.search(second) and _RETRACTION_RE.search(second):
                same_or_followup_retraction = True
        if (
            "?" in value
            or _UNCERTAIN_BIRTH_RE.search(prefix)
            or _UNCERTAIN_BIRTH_RE.search(value)
            or _THIRD_PARTY_PREFIX_RE.search(prefix)
            or (
                remainder
                and _RETRACTION_RE.search(remainder_sentences[0] if remainder_sentences else remainder)
                and not _PURCHASE_CONTEXT_RE.search(remainder_sentences[0] if remainder_sentences else remainder)
            )
            or same_or_followup_retraction
        ):
            return None, True
        if label.re is _BARE_BIRTH_RE and _THIRD_PARTY_PREFIX_RE.search(text):
            return None, True
        return value.strip(" ,.;!?"), True
    if not labels and (after := _AFTER_DATE_RE.search(text)):
        s_start, s_end, delim = _sentence_bounds_at(text, after.start())
        sentence = text[s_start:s_end]
        if (
            "?" in sentence
            or delim == "?"
            or _UNCERTAIN_BIRTH_RE.search(sentence)
            or _THIRD_PARTY_PREFIX_RE.search(sentence)
            or _RETRACTION_RE.search(sentence)
        ):
            return None, True
        value = re.split(r"[.!?;,]", text[: after.start()])[-1]
        return re.sub(r"^\s*(?:then|and)\s+", "", value).strip(" ,.;!?"), True
    if not labels and answering:
        if "?" in text or _UNCERTAIN_BIRTH_RE.search(text) or _THIRD_PARTY_PREFIX_RE.search(text) or _RETRACTION_RE.search(text):
            return None, False
        for clause in re.split(
            rf"{_SENTENCE_SPLIT_RE.pattern}+|,\s*|\s+(?:and|aur)\s+(?=(?:my|the|registered|mobile|phone|last)\b)",
            text,
            flags=re.IGNORECASE,
        ):
            candidate = re.sub(r"^(?:it's|it is|on|sure|yes|okay|ok)\s+", "", clause.strip()).strip(" ,")
            if not candidate or _PURCHASE_CONTEXT_RE.search(candidate):
                continue
            if _parse_birth_date_fragment(candidate) is not None or re.fullmatch(
                r"[0-9]{1,2}[/.\-][0-9]{1,2}[/.\-][0-9]{4}", candidate
            ):
                return candidate, False
        stripped = re.sub(r"^(?:it's|it is|on|in|i was born on|i was born in)\s+", "", text).strip(" ,.;!?")
        if not _PURCHASE_CONTEXT_RE.search(stripped):
            return stripped, False
    return None, False


def _partial_birthday(clause: str, *, strict_unlabeled: bool = False) -> tuple[dict, str] | None:
    if not clause:
        return None
    cleaned = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", clause.casefold().strip(" ,.;!?"))
    ambig = re.fullmatch(r"([0-9]{1,2})[/.\-]([0-9]{1,2})[/.\-]([0-9]{4})", cleaned)
    if ambig:
        first, second, year = map(int, ambig.groups())
        if year > 0 and 1 <= first <= 12 and 1 <= second <= 12 and first != second:
            return {"month_options": (first, second), "year": year}, "What is your birth month? Please say just the month name."
    month_year = re.fullmatch(r"(0?[1-9]|1[0-2])\s*/\s*(\d{4})", cleaned)
    if month_year:
        return {"day": None, "month": int(month_year[1]), "year": int(month_year[2])}, _BIRTH_QUESTIONS["day"]
    words: list[str] = []
    unconsumed = False
    for tok in re.findall(r"[a-z]+\.?|\d+(?:st|nd|rd|th)?", cleaned):
        bare = tok.rstrip(".")
        if bare not in _BIRTH_WORDS and not re.fullmatch(r"\d+(?:st|nd|rd|th)?", bare):
            unconsumed = True
            break
        if bare not in ("the", "of", "uh", "um"):
            words.append(bare)
    if not words or (strict_unlabeled and unconsumed):
        return None
    if words[-1] == "and":
        words.pop()
    year = None
    for idx in range(len(words)):
        candidate = _year(words[idx:])
        if candidate is not None and candidate >= 1000:
            year = candidate
            words = words[:idx]
            break
    months = [_MONTHS_EXTENDED[w] for w in words if w in _MONTHS_EXTENDED]
    if len(months) > 1:
        return {}, _FULL_BIRTH_QUESTION
    day_words = [w for w in words if w not in _MONTHS_EXTENDED]
    day = None
    if day_words:
        day = _parse_day_token(" ".join(day_words)) or _under_hundred(day_words)
        if day is None or not 1 <= day <= 31:
            return {}, _FULL_BIRTH_QUESTION
    parts = {"year": year, "month": months[0] if months else None, "day": day}
    missing = [k for k, v in parts.items() if v is None]
    if len(missing) == 1:
        return parts, _BIRTH_QUESTIONS[missing[0]]
    if len(missing) == 2 and (year is not None or months):
        fields = [k for k in ("month", "day", "year") if k in missing]
        return parts, "What " + " and ".join(fields) + " were you born in?"
    return None


def _complete_partial_birthday(parts: dict, answer: str) -> str | None:
    if (
        not parts
        or not answer
        or "?" in answer
        or _UNCERTAIN_BIRTH_RE.search(answer)
        or _RETRACTION_RE.search(answer)
        or _THIRD_PARTY_PREFIX_RE.search(answer)
        or _FALLBACK_NEG_RE.search(answer)
    ):
        return None
    if "month_options" in parts:
        resp = answer.strip().casefold().replace("’", "'").strip(" .!?")
        resp = re.sub(r"^(?:it's|it is|(?:the|my birth) month (?:is|was)|my birthday is in|i was born in|in)\s+", "", resp)
        resp = re.sub(r"\s+is (?:the|my birth) month$", "", resp)
        month = _clean_month(resp)
        if month not in parts["month_options"]:
            return None
        (day,) = (val for val in parts["month_options"] if val != month)
        try:
            return date(parts["year"], month, day).isoformat()
        except ValueError:
            return None
    missing = [k for k, v in parts.items() if v is None]
    if not missing:
        return None
    if len(missing) > 1:
        cleaned_multi = re.sub(r"^(?:yes|sure|okay|ok|it['’]s|it is)[,\s]+", "", answer.strip(), flags=re.IGNORECASE)
        supplied = _partial_birthday(cleaned_multi, strict_unlabeled=True)
        if not supplied or not supplied[0] or any(supplied[0].get(k) is None for k in missing):
            return None
        combined = {**parts, **{k: supplied[0][k] for k in missing}}
        try:
            return date(**combined).isoformat()
        except ValueError:
            return None
    (field,) = missing
    resp = re.sub(r"^(?:it['’]s|it is|the month (?:is|was)|in|on)\s+", "", answer.strip().casefold())
    words = re.sub(r"[,.!?-]", " ", resp).split()
    if field == "month":
        value = _clean_month(" ".join(words))
    elif field == "day":
        day_words = words[1:] if words[:1] == ["the"] else words
        value = _parse_day_token(" ".join(day_words)) or _under_hundred(day_words)
    else:
        value = _year(words)
    if value is None:
        return None
    try:
        return date(**{**parts, field: value}).isoformat()
    except ValueError:
        return None


def _fallback_name(
    text: str, last_played: str, *, has_birth_in_turn: bool, bound_name: str | None
) -> dict[str, str | None]:
    """Read each name claim separately so an assurance cannot replace or withdraw it."""
    asking_name = bool(_PERSONAL_NAME_QUESTION_RE.search(last_played))
    # The shared clause splitter separates “my name” from a preceding “not”.
    # Only words after that withdrawal can supply a replacement.
    segments = _DISOWNED_NAME_RE.split(text)
    parts = list(_clauses(segments[-1]))
    candidates: set[str | None] = set()
    withdrawn = len(segments) > 1
    for index, (part, uncertain) in enumerate(parts):
        if re.search(r"\bname\b", part, re.I) and _RETRACTION_RE.search(part):
            candidates.clear()
            withdrawn = True
            continue
        claim = _NAME_VALUE.fullmatch(part)
        label_names_caller = bool(claim and not _GENERIC_INTRO_RE.match(part))
        if claim:
            value = claim[1] or claim[2]
        else:
            next_part = parts[index + 1] if index + 1 < len(parts) else None
            paired_phone = (next_part and not next_part[1] and re.match(r"^my\b", next_part[0], re.I)
                            and _SUFFIX_VALUE.fullmatch(next_part[0]))
            paired_birth = index == 0 and has_birth_in_turn and _SELF_IDENTITY_AFTER_RE.search(text)
            if uncertain or not (asking_name or paired_phone or paired_birth):
                continue
            value = re.sub(r"^(?:it's|it is)\s+", "", part, flags=re.I)

        if (_SOCIAL.search(value) or (not label_names_caller and _NAME_ACK_RE.search(value))
                or _NON_PERSON_NAME_EXTRA_RE.search(value)
                or _NON_PERSON_ENTITY_RE.search(value) or _PURCHASE_CONTEXT_RE.search(value)):
            continue
        name = _name(value)
        if claim and _FALLBACK_NEG_RE.search(value):
            candidates.clear()
            withdrawn = True
            continue
        if uncertain:
            if claim and (label_names_caller or name):
                candidates.add(None)
            continue
        if not name or _RETRACTION_RE.search(value) or _UNCERTAIN_BIRTH_RE.search(value):
            continue
        if len(name.split()) == 1 and not (label_names_caller or (claim and asking_name)):
            continue
        candidates.add(name)

    if len(candidates) == 1:
        name = candidates.pop()
        if name and len(name.split()) == 1 and bound_name and len(bound_name.split()) > 1:
            return {"full_name": None} if withdrawn else {}
        return {"full_name": name}
    return {"full_name": None} if candidates or withdrawn else {}


def _extract_fallback_extras(
    utterance: str, last_played: str, *, has_birth_in_turn: bool, bound_name: str | None
) -> dict[str, str | None]:
    """Combine agent.identity_evidence.fallback_readings with natural multi-fact fallback parsing."""
    text = utterance.replace("’", "'").strip()
    if not text or _THIRD_PARTY_PREFIX_RE.search(text):
        return {}
    readings: dict[str, str | None] = dict(fallback_readings(utterance, last_played))
    readings.pop("full_name", None)
    readings.update(_fallback_name(text, last_played, has_birth_in_turn=has_birth_in_turn, bound_name=bound_name))
    if "mobile_last4" in readings:
        mob = readings["mobile_last4"]
        if mob:
            date_spans = [m.span() for m in _DATE_RE.finditer(text)]
            mob_match = re.search(rf"(?<!\d){re.escape(mob)}(?!\d)", text)
            if mob_match:
                s_start, s_end, delim = _sentence_bounds_at(text, mob_match.start())
                sent = text[s_start:s_end]
                in_date_span = any(ds <= mob_match.start() and mob_match.end() <= de for ds, de in date_spans)
                has_explicit_mobile_cue = bool(_MOBILE_LABEL_RE.search(sent))
                if (
                    (in_date_span and not has_explicit_mobile_cue)
                    or delim == "?"
                    or "?" in sent
                    or _FALLBACK_NEG_RE.search(sent)
                    or _UNCERTAIN_BIRTH_RE.search(sent)
                    or _RETRACTION_RE.search(sent)
                ):
                    readings.pop("mobile_last4", None)
            else:
                sents = [s.strip() for s in re.split(rf"(?<={_SENTENCE_SPLIT_RE.pattern})\s+", text) if s.strip()]
                target_sents = [
                    s
                    for s in sents
                    if _MOBILE_LABEL_RE.search(s)
                    or re.search(r"\b(?:mobile|phone|number|registered|ends?|ending|last\s+(?:four|4))\b", s, re.I)
                ] or sents
                if target_sents and all(
                    "?" in s or _FALLBACK_NEG_RE.search(s) or _UNCERTAIN_BIRTH_RE.search(s) or _RETRACTION_RE.search(s)
                    for s in target_sents
                ):
                    readings.pop("mobile_last4", None)
    # Explicit mobile_last4 label or bare 4-digit slot in a fallback reply.
    if "mobile_last4" not in readings:
        for match in _MOBILE_LABEL_RE.finditer(text):
            s_start, s_end, delim = _sentence_bounds_at(text, match.start())
            sentence = text[s_start:s_end]
            if "?" in sentence or delim == "?":
                continue
            prefix = text[s_start : match.start()]
            tail = re.split(r"[.!?;,]|(?:\s+(?:and|aur)\s+)", text[match.end() :], maxsplit=1)[0].strip()
            tail = re.sub(r"\s+hai[n]?\s*$", "", tail, flags=re.IGNORECASE)
            if (
                _UNCERTAIN_BIRTH_RE.search(prefix)
                or _RETRACTION_RE.search(prefix)
                or _FALLBACK_NEG_RE.search(prefix)
                or _UNCERTAIN_BIRTH_RE.search(tail)
                or _RETRACTION_RE.search(tail)
                or _FALLBACK_NEG_RE.search(tail)
            ):
                continue
            digits = _digit_string(tail.casefold())
            if digits and len(digits) == 4:
                readings["mobile_last4"] = digits
                break
        if "mobile_last4" not in readings and "?" in last_played and re.search(
            r"\b(?:mobile|phone)\b", last_played, re.I
        ) and not _CARD_CONTEXT_RE.search(text) and "?" not in text:
            for sent in re.split(rf"{_SENTENCE_SPLIT_RE.pattern}+", text):
                sent_s = sent.strip()
                if (
                    not sent_s
                    or _UNCERTAIN_BIRTH_RE.search(sent_s)
                    or _RETRACTION_RE.search(sent_s)
                    or _FALLBACK_NEG_RE.search(sent_s)
                ):
                    continue
                for part in sent_s.split(","):
                    part_s = part.strip()
                    if not part_s:
                        continue
                    cleaned = re.sub(
                        r"^(?:and|it's|it is|last\s+(?:four|4)(?:\s+digits)?(?:\s+(?:are|is))?)\s+",
                        "",
                        part_s,
                        flags=re.I,
                    )
                    digits = _digit_string(cleaned.casefold())
                    if digits and len(digits) == 4:
                        readings["mobile_last4"] = digits
                        break
                if "mobile_last4" in readings:
                    break
    return readings


@dataclass
class GroundingOutcome:
    updates: dict[str, tuple[str | None, list[int]]]
    followup_question: str | None = None


class IdentityGrounder:
    """Stateful per-call caller-identity extractor feeding bank.bind_identity_factors()."""

    def __init__(self) -> None:
        self._partial_dob: dict | None = None

    def reset_partial(self) -> None:
        self._partial_dob = None

    def process_turn(
        self,
        *,
        caller_text: str,
        caller_seq: int,
        trusted: bool,
        spoken: bool,
        last_played: str,
        last_played_seq: int | None,
        incoming_path: str,
        required_fields: tuple[str, ...],
        previous_caller_seq: int | None,
        bound_name: str | None = None,
    ) -> GroundingOutcome:
        if not (trusted and spoken):
            self._partial_dob = None
            return GroundingOutcome(updates={})

        if disclaims_own_identity(caller_text) or _THIRD_PARTY_ACCOUNT_RE.search(caller_text):
            self._partial_dob = None
            return GroundingOutcome(
                updates={k: (None, [caller_seq]) for k in required_fields} if disclaims_own_identity(caller_text) else {}
            )

        answering_dob = bool(
            last_played
            and ("?" in last_played or re.search(r"\b(?:repeat|give|share|provide|tell)\b", last_played, re.I))
            and re.search(r"\b(?:birth|birthday|born|dob)\b", last_played, re.I)
        )
        dob_clause, has_birth_label = _extract_birthday_clause(caller_text, answering=answering_dob)
        birthday = _parse_birth_date_fragment(dob_clause) if dob_clause else None
        source_seqs = [caller_seq]
        followup_question: str | None = None

        if birthday is None and self._partial_dob is not None:
            pending = self._partial_dob
            if (
                previous_caller_seq == pending["caller_seq"]
                and last_played == pending["question"]
                and last_played_seq is not None
                and last_played_seq > pending["caller_seq"]
            ):
                completed = _complete_partial_birthday(pending["parts"], caller_text)
                if completed is not None:
                    birthday = completed
                    source_seqs = [pending["caller_seq"], caller_seq]

        if birthday is not None:
            self._partial_dob = None
        else:
            partial = _partial_birthday(dob_clause, strict_unlabeled=not has_birth_label) if dob_clause else None
            if partial is not None:
                parts, question = partial
                self._partial_dob = {"caller_seq": caller_seq, "parts": parts, "question": question}
                followup_question = question
            else:
                incomp = incomplete_birth_date(caller_text, last_played)
                if incomp:
                    followup_question = incomp

        updates: dict[str, tuple[str | None, list[int]]] = {}
        if incoming_path == "fallback":
            fb = _extract_fallback_extras(
                caller_text,
                last_played,
                has_birth_in_turn=bool(birthday or dob_clause or mentions_birthday(caller_text)),
                bound_name=bound_name,
            )
            for field, val in fb.items():
                if field in required_fields:
                    updates[field] = (val, [caller_seq])

        dob_retracted_in_turn = any(
            (mentions_birthday(sent) or not _PURCHASE_CONTEXT_RE.search(sent)) and _RETRACTION_RE.search(sent)
            for sent in _SENTENCE_SPLIT_RE.split(caller_text)
            if sent.strip()
        )
        if birthday is not None:
            updates["date_of_birth"] = (birthday, source_seqs)
        elif followup_question is not None or ((has_birth_label or mentions_birthday(caller_text)) and dob_retracted_in_turn):
            updates["date_of_birth"] = (None, [caller_seq])

        return GroundingOutcome(updates=updates, followup_question=followup_question)
