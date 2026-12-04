"""Cross-vendor local Whisper role- and order-aware spoken-commitment gate for proposal read-backs."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Callable

from agent.voice.readback_fidelity import (
    LocalWhisperReadbackAuditor,
    WHISPER_BEAM_SIZE,
    WHISPER_COMPUTE_TYPE,
    WHISPER_FALLBACK_MODEL,
    WHISPER_MODEL,
    _DIGIT_WORDS,
    _ORDINALS,
    _WORD_NUMBER_SEQ,
    _parse_day,
    _parse_word_int,
    _tokens_to_digits,
)

_MONTH_MAP: dict[str, int] = {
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
_MONTH_RE = "(?:" + "|".join(sorted(_MONTH_MAP, key=len, reverse=True)) + r")\.?"

_PAISE_WORDS = r"(?:paise|paisa|pays|pace|pase|pesa|pesos|pice)"
_EXPECTED_PAISE_WORDS = r"(?:paise|paisa|pice)"
_SINGLE_DIGIT_TOKEN = r"(?:[0-9]|zero|oh|one|two|three|four|five|six|seven|eight|nine)"
_DIGIT_GROUP_TOKEN = r"(?:(?:double|triple)\s+)?" + _SINGLE_DIGIT_TOKEN
_EXT_WORD_NUM = (
    r"(?:(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|lakh|lakhs|crore|crores)"
    r"(?:[\s-]+(?:and[\s-]+)?(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|lakh|lakhs|crore|crores))*)"
)
_YEAR_TAIL_RE = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|"
    r"ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-]+(?:one|two|three|four|five|six|seven|eight|nine))?)"
)
_SPOKEN_YEAR_RE = re.compile(
    rf"\b(?:(nineteen|twenty)\s+(?:(oh|zero)\s+)?({_YEAR_TAIL_RE})|(two\s+thousand)(?:\s+(?:and\s+)?({_YEAR_TAIL_RE}))?)\b",
    re.IGNORECASE,
)

_COMPOUND_ORDINALS = [
    f"{tens}{sep}{unit}"
    for tens in ("twenty", "thirty")
    for sep in (" ", "-")
    for unit in ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth")
    if not (tens == "thirty" and unit != "first")
]
_DAY_ALT = "|".join(sorted({*_COMPOUND_ORDINALS, *_ORDINALS}, key=len, reverse=True))
_DAY_PATTERN = rf"[0-9]{{1,2}}(?:st|nd|rd|th)?|{_DAY_ALT}|{_WORD_NUMBER_SEQ}"

_EMI_DOTTED = re.compile(r"\bE\.?\s*M\.?\s*I\.?(s)?\b", re.IGNORECASE)
_DATE_ISO_RE = re.compile(r"\b(19[0-9]{2}|20[0-9]{2})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])\b")
_NUMERIC_DATE_RE = re.compile(r"\b[0-9]{1,2}[/-][0-9]{1,2}[/-](?:[12][0-9]{3}|[0-9]{2})\b")
_DATE_DMY_RE = re.compile(
    rf"\b({_DAY_PATTERN})\s+(?:of\s+)?({_MONTH_RE})(?:[,\s]+([12][0-9]{{3}}|{_SPOKEN_YEAR_RE.pattern}))?\b",
    re.IGNORECASE,
)
_DATE_MDY_RE = re.compile(
    rf"\b({_MONTH_RE})\s+(?:the\s+)?({_DAY_PATTERN})(?:[,\s]+([12][0-9]{{3}}|{_SPOKEN_YEAR_RE.pattern}))?\b",
    re.IGNORECASE,
)
_PCT_RE = re.compile(
    rf"(?<![0-9.])([0-9]+(?:\.[0-9]+)?|{_WORD_NUMBER_SEQ})(?:\s*%|\s+(?:percent|per\s+cent)\b)",
    re.IGNORECASE,
)
_TERM_RE = re.compile(
    rf"\b([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})[\s-]+months?\b"
    rf"|\b([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})[\s-]+(?:monthly\s+)?(?:emi|installment)s?\b",
    re.IGNORECASE,
)

# Monetary amount patterns (longest / scale-aware / most explicit first; non-overlapping span consumption).
_COMMA_INT = r"(?:[0-9]{1,2}(?:,[0-9]{2})*,[0-9]{3}|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_NUMERIC_START = r"(?<![0-9.,])"
_NUMERIC_END = r"(?![0-9]|[.,]+[0-9])"
_SCALE_NO_WORD_FOLLOW = r"(?!\s*(?:thousands?|millions?|billions?|lakhs?|crores?)\b)"
_FOREIGN_SYMBOL_OR_CODE = r"(?:\bEUR\b|\bGBP\b|\bCAD\b|\bAUD\b|\bNZD\b|\bSGD\b|\bAED\b|\bCHF\b|\bJPY\b|\bCNY\b|\bHKD\b|\bSAR\b|€|£|¥)"
_FOREIGN_UNIT_WORD = (
    r"(?:euros?|pounds?|canadian\s+dollars?|australian\s+dollars?|singapore\s+dollars?|"
    r"yen|dirhams?|francs?|yuan|eur|gbp|cad|aud|nzd|sgd|aed|chf|jpy|cny|hkd|sar)"
)
_INR_NUM_PREFIX = r"(?:\bINR\s*|\bRs\.?\s*|₹\s*)"
_INR_NUM_SUFFIX = r"(?:\s+(?:(?:rupees?|inr)\b|rs\b\.?)|\s*₹)"
_NEGATIVE_INR_PREFIX = re.compile(rf"{_INR_NUM_PREFIX}[-−]", re.IGNORECASE)
_EXPLICIT_CURRENCY_UNIT = re.compile(
    rf"(?P<INR>₹|INR|Rs\.?|rupees?|{_EXPECTED_PAISE_WORDS})|(?P<USD>\$|USD|dollars?|cents?)|"
    rf"(?P<FOREIGN>{_FOREIGN_SYMBOL_OR_CODE}|{_FOREIGN_UNIT_WORD})", re.IGNORECASE,
)
_SCALE_NUM_RE = re.compile(
    rf"(?:(?P<pre_inr>\bINR\b|\bRs\.?|₹)\s*|(?P<pre_usd>\bUSD\b|\$)\s*|"
    rf"(?P<pre_foreign>{_FOREIGN_SYMBOL_OR_CODE})\s*|{_NUMERIC_START})"
    rf"(?P<num>{_COMMA_INT}(?:\.[0-9]+)?)\s*(?P<scale>lakhs?|crores?|millions?|thousands?|billions?)\b"
    rf"(?:\s*(?P<post_inr>rupees?|rs\.?|inr)\b|\s*(?P<post_usd>dollars?|usd)\b|\s*(?P<post_foreign>{_FOREIGN_UNIT_WORD})\b)?",
    re.IGNORECASE,
)
_DEC_WORD_PREFIX = rf"{_WORD_NUMBER_SEQ}\s+point\s+(?:[0-9]+|{_WORD_NUMBER_SEQ})"
_LAKH_CRORE_WORD_RE = re.compile(
    rf"(?:(?P<pre_inr>\bINR\b|\bRs\.?|₹)\s*|(?P<pre_usd>\bUSD\b|\$)\s*)?"
    rf"\b(?P<full>(?:(?P<num>{_DEC_WORD_PREFIX}|{_WORD_NUMBER_SEQ})\s+(?P<scale>lakhs?|crores?))"
    rf"(?:\s+(?:and\s+)?{_EXT_WORD_NUM})?)"
    r"(?:\s*(?P<post_inr>rupees?|rs\.?|inr)\b|\s*(?P<post_usd>dollars?|usd)\b)?",
    re.IGNORECASE,
)
_PREFIX_FOREIGN_RE = re.compile(
    rf"{_FOREIGN_SYMBOL_OR_CODE}\s*({_COMMA_INT})(?:\.([0-9]{{1,2}}))?{_NUMERIC_END}{_SCALE_NO_WORD_FOLLOW}",
    re.IGNORECASE,
)
_SUFFIX_FOREIGN_RE = re.compile(
    rf"{_NUMERIC_START}(?<![0-9]\s)({_COMMA_INT})(?:\.([0-9]{{1,2}}))?{_SCALE_NO_WORD_FOLLOW}\s+{_FOREIGN_UNIT_WORD}\b",
    re.IGNORECASE,
)
_PREFIX_INR_DEC_RE = re.compile(
    rf"{_INR_NUM_PREFIX}[+−-]?({_COMMA_INT})\.([0-9]{{1,2}})(?!\w){_NUMERIC_END}{_SCALE_NO_WORD_FOLLOW}",
    re.IGNORECASE,
)
_PREFIX_USD_DEC_RE = re.compile(
    rf"(?:\bUSD\s+|\$\s*)({_COMMA_INT})\.([0-9]{{1,2}}){_NUMERIC_END}{_SCALE_NO_WORD_FOLLOW}",
    re.IGNORECASE,
)
_SUFFIX_INR_DEC_RE = re.compile(
    rf"{_NUMERIC_START}({_COMMA_INT})\.([0-9]{{1,2}}){_INR_NUM_SUFFIX}",
    re.IGNORECASE,
)
_SUFFIX_USD_DEC_RE = re.compile(
    rf"{_NUMERIC_START}({_COMMA_INT})\.([0-9]{{1,2}})\s+(?:dollars?|usd)\b",
    re.IGNORECASE,
)
_PREFIX_INR_INT_RE = re.compile(
    rf"{_INR_NUM_PREFIX}[+−-]?({_COMMA_INT})(?!\w){_NUMERIC_END}{_SCALE_NO_WORD_FOLLOW}"
    rf"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})\s+{_PAISE_WORDS}\b)?",
    re.IGNORECASE,
)
_PREFIX_USD_INT_RE = re.compile(
    rf"(?:\bUSD\s+|\$\s*)({_COMMA_INT}){_NUMERIC_END}{_SCALE_NO_WORD_FOLLOW}"
    rf"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})\s+cents?\b)?",
    re.IGNORECASE,
)
_SUFFIX_INR_INT_RE = re.compile(
    rf"{_NUMERIC_START}(?<![0-9]\s)({_COMMA_INT}){_SCALE_NO_WORD_FOLLOW}{_INR_NUM_SUFFIX}"
    rf"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})\s+{_PAISE_WORDS}\b)?(?=\s|$|[.,;!?])",
    re.IGNORECASE,
)
_SUFFIX_USD_INT_RE = re.compile(
    rf"{_NUMERIC_START}(?<![0-9]\s)({_COMMA_INT}){_SCALE_NO_WORD_FOLLOW}\s+(?:dollars?|usd)"
    rf"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})\s+cents?\b)?(?=\s|$|[.,;!?])",
    re.IGNORECASE,
)
_WORD_INR_RE = re.compile(
    rf"\b({_EXT_WORD_NUM})\s+rupees?"
    rf"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})\s+{_PAISE_WORDS}\b)?",
    re.IGNORECASE,
)
_WORD_USD_RE = re.compile(
    rf"\b({_EXT_WORD_NUM})\s+dollars?"
    rf"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})\s+cents?\b)?",
    re.IGNORECASE,
)
_STANDALONE_PAISE_RE = re.compile(
    rf"{_NUMERIC_START}({_COMMA_INT}|{_WORD_NUMBER_SEQ})\s+{_PAISE_WORDS}\b",
    re.IGNORECASE,
)
_STANDALONE_CENTS_RE = re.compile(
    rf"{_NUMERIC_START}({_COMMA_INT}|{_WORD_NUMBER_SEQ})\s+cents?\b",
    re.IGNORECASE,
)
_BARE_DECIMAL_RE = re.compile(
    rf"{_NUMERIC_START}({_COMMA_INT})\.([0-9]{{2}}){_NUMERIC_END}"
)
_CUED_BARE_INT_RE = re.compile(
    r"\b(?:for|of|paying|paid|total(?:\s+due)?(?:\s+is|\s+of)?|including|inner|nr)\s+"
    rf"({_COMMA_INT})(?!\.){_NUMERIC_END}{_SCALE_NO_WORD_FOLLOW}",
    re.IGNORECASE,
)
_AMOUNT_DIGIT_GAP = re.compile(r"[\s,+\-−–—]*")
_NON_MONEY_FOLLOW_RE = re.compile(
    rf"^\s*(?:%|percent\b|per\s+cent\b|months?\b|monthly\b|payments?\b|installments?\b|emi\b|"
    rf"items?\b|reasons?\b|cards?\b|digits?\b|attempts?\b|turns?\b|accounts?\b|factors?\b|times?\b|"
    rf"{_PAISE_WORDS}\b|cents?\b|dollars?\b|rupees?\b|rs\.?\b|years?\b|days?\b|{_MONTH_RE}\b)",
    re.IGNORECASE,
)

_CARD_ENDING_EXPECTED_RE = re.compile(
    rf"\bcard\s+ending\s+(?:in\s+)?([0-9]{{4}}|{_SINGLE_DIGIT_TOKEN}(?:[\s-]+{_SINGLE_DIGIT_TOKEN}){{3}})\b",
    re.IGNORECASE,
)
_MOBILE_EXPECTED_RE = re.compile(
    rf"\bmobile\s+number\s+to\s+(?:plus\s+|\+)?([0-9](?:[()\s-]?[0-9]){{9,11}}|{_DIGIT_GROUP_TOKEN}(?:[()\s-]+{_DIGIT_GROUP_TOKEN}){{9,11}})\b"
    r"|\+([0-9](?:[()\s-]?[0-9]){9,11})\b",
    re.IGNORECASE,
)
_OTP_EXPECTED_RE = re.compile(
    rf"\b(?:otp|one[- ]time\s+code|code)\s+(?:is\s+)?([0-9]{{6}}|{_DIGIT_GROUP_TOKEN}(?:[\s-]+{_DIGIT_GROUP_TOKEN}){{5}})\b",
    re.IGNORECASE,
)

_LITERAL_EMAIL_RE = re.compile(r"\b[a-z0-9][a-z0-9._+\-]{0,63}@[a-z0-9-]+(?:\.[a-z0-9-]+)+\b", re.IGNORECASE)
_EMAIL_CONTEXT_RE = re.compile(
    r"\bemail(?:\s+address)?(?:\s+to|\s+is|\s+as)?\s+(.+?)(?=\s+and\s+(?:the\s+)?mobile\b|[?!]|\.\s+(?:do\s+you|please|your|and\s+)|$)",
    re.IGNORECASE,
)
_EMAIL_SYMBOL_WORDS = {
    "at": "@",
    "dot": ".",
    "period": ".",
    "point": ".",
    "underscore": "_",
    "hyphen": "-",
    "dash": "-",
    "plus": "+",
}
_GENERIC_SPOKEN_EMAIL_RE = re.compile(
    r"\b(?:(?:or|and|to)\s+)?([a-z0-9][a-z0-9._+\-\s]{0,80}?)\s+at\s+([a-z0-9][a-z0-9\-\s]{0,60}?)\s+(?:dot|\.)\s*"
    r"([a-z]{2,10}|[a-z](?:\s+[a-z]){1,6})\b",
    re.IGNORECASE,
)

_CURRENCY_MARKER_RE = re.compile(
    rf"(?:₹|\$|€|£|¥|\b(?:INR|USD|EUR|GBP|CAD|AUD|NZD|SGD|AED|CHF|JPY|CNY|HKD|SAR|Rs\.?|rupees?|dollars?|euros?|pounds?|yen|dirhams?|francs?|yuan|lakhs?|crores?|{_PAISE_WORDS}|cents?)\b)",
    re.IGNORECASE,
)
_EXPECTED_CURRENCY_MARKER_RE = re.compile(
    rf"(?:₹|\$|€|£|¥|\b(?:INR|USD|EUR|GBP|CAD|AUD|NZD|SGD|AED|CHF|JPY|CNY|HKD|SAR|Rs\.?|rupees?|dollars?|euros?|pounds?|yen|dirhams?|francs?|yuan|lakhs?|crores?|{_EXPECTED_PAISE_WORDS}|cents?)\b)",
    re.IGNORECASE,
)
_SPOKEN_CURRENCY_MARKER_RE = re.compile(
    rf"(?:₹|\$|€|£|¥|\b(?:INR|USD|EUR|GBP|CAD|AUD|NZD|SGD|AED|CHF|JPY|CNY|HKD|SAR|Rs\.?|rupees?|dollars?|euros?|pounds?|yen|dirhams?|francs?|yuan|lakhs?|crores?|{_EXPECTED_PAISE_WORDS}|cents?)\b)",
    re.IGNORECASE,
)
_CARD_SPOKEN_CONTEXT_RE = re.compile(
    r"\b(?:card(?:\s+(?:ending|number|no\.?))?(?:\s+in)?|ending(?:\s+in)?|debit\s+card|credit\s+card)\b",
    re.IGNORECASE,
)
_CARD_COMMITMENT_RE = re.compile(r"\bcard\s+ending\b", re.IGNORECASE)
_MOBILE_COMMITMENT_RE = re.compile(r"\bmobile\s+number\s+to\b", re.IGNORECASE)
_EMAIL_CUE_RE = re.compile(r"\bemail(?:\s+address)?\s+to\b", re.IGNORECASE)
_EMAIL_COMMITMENT_RE = re.compile(r"\bemail(?:\s+address)?\s+to\b|@", re.IGNORECASE)


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < s_end and end > s_start for s_start, s_end in spans)


def _parse_extended_word_int(phrase: str) -> int | None:
    cleaned = phrase.casefold().replace("-", " ").strip()
    if not cleaned:
        return None
    if re.fullmatch(r"[0-9]+", cleaned):
        return int(cleaned)
    tokens = [t for t in cleaned.split() if t != "and"]
    if not tokens:
        return None
    base = _parse_word_int(cleaned)
    if base is not None:
        return base
    # Support crore/crores in addition to base _parse_word_int.
    total = 0
    current = 0
    for token in tokens:
        sub = _parse_word_int(token)
        if sub is not None and token not in ("hundred", "thousand", "lakh", "lakhs", "million"):
            current += sub
        elif token == "hundred":
            current = (current or 1) * 100
        elif token == "thousand":
            total += (current or 1) * 1_000
            current = 0
        elif token in ("lakh", "lakhs"):
            total += (current or 1) * 100_000
            current = 0
        elif token == "million":
            total += (current or 1) * 1_000_000
            current = 0
        elif token in ("crore", "crores"):
            total += (current or 1) * 10_000_000
            current = 0
        else:
            return None
    return total + current


def _parse_day_token(raw: str) -> int | None:
    val = _parse_day(raw)
    if val is not None:
        return val
    return _parse_day(re.sub(r"\s+", "-", raw.strip()))


def _parse_year_token(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if re.fullmatch(r"(?:19|20)[0-9]{2}", cleaned):
        return int(cleaned)
    m = _SPOKEN_YEAR_RE.fullmatch(cleaned)
    if not m:
        return None
    if m[4]:  # "two thousand [and] <tail>"
        if not m[5]:
            return 2000
        tail = _parse_word_int(m[5])
        return 2000 + tail if tail is not None and 0 <= tail <= 99 else None
    century = 1900 if m[1].casefold() == "nineteen" else 2000
    tail = _parse_word_int(m[3])
    if tail is not None and 0 <= tail <= 99:
        return century + tail
    return None


def _infer_amount_role(text: str, start: int, end: int) -> str:
    before = text[max(0, start - 95) : start].casefold()
    after = text[end : min(len(text), end + 20)].casefold()
    if re.search(r"^\s*(?:in\s+)?interest\b", after) or re.search(r"\bincluding\s+(?:inner\s+|nr\s+)?$", before):
        return "interest"
    if re.search(r"\btotal(?:\s+due|\s+amount)?(?:\s+(?:of|is))?\s*(?:inner\s+|nr\s+)?$", before):
        return "total_due"
    if re.search(r"\b(?:final|last)\s+(?:installment|payment)s?(?:\s+(?:of|is))?\s*$", before) or re.search(
        r"\bfinal\s*$", before
    ):
        return "final_installment"
    if re.search(r"\b(?:regular|monthly)\s+(?:installment|payment)s?(?:\s+(?:of|are|is))?\s*$", before) or re.search(
        r"\bpayments?\s+of\s*$", before
    ) or re.search(r"^\s*each\b", after):
        return "regular_installment"
    if re.search(r"\b(?:by\s+paying|you\s+paid|paying|payoff(?:\s+of)?)\s*$", before):
        return "payoff_amount"
    if re.search(r"\bavailable\s+balance(?:\s+is)?\s*$", before):
        return "available_balance"
    if re.search(r"\bdispute\b.{0,95}\bfor\s*$", before):
        return "dispute_amount"
    if re.search(r"\b(?:purchase|convert(?:ing)?)\b.{0,95}\bfor\s*$", before) or re.search(r"\bprincipal(?:\s+of)?\s*$", before):
        return "principal"
    return "amount"


def _normalize_acronyms(text: str) -> str:
    return _EMI_DOTTED.sub(lambda m: "EMIs" if m[1] else "EMI", text)


def _extract_dates(text: str) -> tuple[list[dict], list[tuple[int, int]]]:
    dates: list[dict] = []
    spans: list[tuple[int, int]] = []
    for match in _DATE_ISO_RE.finditer(text):
        spans.append(match.span())
        dates.append({
            "day": int(match[3]),
            "month": int(match[2]),
            "year": int(match[1]),
            "span": list(match.span()),
        })
    for match in _DATE_DMY_RE.finditer(text):
        if _overlaps(*match.span(), spans):
            continue
        day = _parse_day_token(match[1])
        month = _MONTH_MAP.get(match[2].casefold().rstrip("."))
        year = _parse_year_token(match[3])
        if day is not None and month is not None:
            spans.append(match.span())
            dates.append({"day": day, "month": month, "year": year, "span": list(match.span())})
    for match in _DATE_MDY_RE.finditer(text):
        if _overlaps(*match.span(), spans):
            continue
        month = _MONTH_MAP.get(match[1].casefold().rstrip("."))
        day = _parse_day_token(match[2])
        year = _parse_year_token(match[3])
        if day is not None and month is not None:
            spans.append(match.span())
            dates.append({"day": day, "month": month, "year": year, "span": list(match.span())})
    dates.sort(key=lambda item: item["span"][0])
    return dates, spans


def _extract_percentages(text: str, blocked: list[tuple[int, int]]) -> tuple[list[str], list[tuple[int, int]]]:
    pcts: list[str] = []
    spans: list[tuple[int, int]] = []
    for match in _PCT_RE.finditer(text):
        if _overlaps(*match.span(), blocked) or _overlaps(*match.span(), spans):
            continue
        raw = match[1].strip()
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
            pcts.append(f"{float(raw):g}")
            spans.append(match.span())
        else:
            val = _parse_word_int(raw)
            if val is not None:
                pcts.append(str(val))
                spans.append(match.span())
    return pcts, spans


def _extract_terms(text: str, blocked: list[tuple[int, int]]) -> tuple[list[int], list[tuple[int, int]]]:
    terms: list[int] = []
    spans: list[tuple[int, int]] = []
    for match in _TERM_RE.finditer(text):
        if _overlaps(*match.span(), blocked) or _overlaps(*match.span(), spans):
            continue
        raw = (match[1] or match[2]).strip()
        val = int(raw) if raw.isdigit() else _parse_word_int(raw)
        if val is not None and 1 <= val <= 99:
            terms.append(val)
            spans.append(match.span())
    return terms, spans


def _parse_minor_units(raw: str | None) -> int | None:
    if raw is None:
        return 0
    cleaned = raw.strip()
    if cleaned.isdigit():
        val = int(cleaned)
    else:
        val = _parse_word_int(cleaned)
    return val if val is not None and 0 <= val <= 99 else None


_SCALE_MULTIPLIERS: dict[str, int] = {
    "thousand": 1_000,
    "thousands": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "million": 1_000_000,
    "millions": 1_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "billion": 1_000_000_000,
    "billions": 1_000_000_000,
}


def _has_negative_sign(text: str, start: int) -> bool:
    before = text[max(0, start - 14) : start].casefold()
    return bool(re.search(r"(?:^|[\s(\[])(?:[-−]\s*|minus\s+|negative\s+)$", before)
                or _NEGATIVE_INR_PREFIX.match(text, start))


def _parse_decimal_word_qty(raw: str) -> Decimal | None:
    parts = re.split(r"\s+point\s+", raw.casefold().strip(), maxsplit=1)
    if len(parts) != 2:
        return None
    whole = _parse_word_int(parts[0])
    if whole is None:
        return None
    frac_raw = parts[1].strip()
    if frac_raw.isdigit():
        frac_digits = frac_raw
    else:
        frac_words = frac_raw.split()
        single_digits = {
            "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
            "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
        }
        if len(frac_words) == 1:
            val = _parse_word_int(frac_words[0])
            if val is None:
                return None
            frac_digits = str(val)
        elif all(w in single_digits for w in frac_words):
            frac_digits = "".join(single_digits[w] for w in frac_words)
        else:
            val = _parse_word_int(frac_raw)
            if val is None:
                return None
            frac_digits = str(val)
    try:
        return Decimal(f"{whole}.{frac_digits}")
    except InvalidOperation:
        return None


def _extract_amounts(
    text: str,
    *,
    blocked: list[tuple[int, int]],
    allow_bare_decimal: bool,
    allow_cued_bare_int: bool,
    allow_foreign_amounts: bool = False,
) -> tuple[list[dict], list[tuple[int, int]]]:
    found: list[dict] = []
    spans: list[tuple[int, int]] = []

    def add(start: int, end: int, minor: int, currency: str) -> None:
        if _overlaps(start, end, blocked) or _overlaps(start, end, spans):
            return
        signed_minor = -minor if _has_negative_sign(text, start) else minor
        spans.append((start, end))
        found.append({
            "minor": signed_minor,
            "currency": currency,
            "role": _infer_amount_role(text, start, end),
            "span": [start, end],
        })

    # 1. Numeric scaled forms (lakh, crore, thousand, million, billion).
    for match in _SCALE_NUM_RE.finditer(text):
        if _overlaps(*match.span(), blocked) or _overlaps(*match.span(), spans):
            continue
        if (match["pre_foreign"] or match["post_foreign"]) and not allow_foreign_amounts:
            continue
        scale_key = match["scale"].casefold()
        has_currency = bool(
            match["pre_inr"]
            or match["post_inr"]
            or match["pre_usd"]
            or match["post_usd"]
            or (allow_foreign_amounts and (match["pre_foreign"] or match["post_foreign"]))
            or scale_key.startswith(("lakh", "crore"))
        )
        if not has_currency and not allow_bare_decimal:
            continue
        try:
            qty = Decimal(match["num"].replace(",", ""))
        except InvalidOperation:
            continue
        mult = Decimal(_SCALE_MULTIPLIERS[scale_key])
        minor = int((qty * mult * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if match["pre_foreign"] or match["post_foreign"]:
            currency = "FOREIGN"
        elif match["pre_usd"] or match["post_usd"]:
            currency = "USD"
        elif match["pre_inr"] or match["post_inr"] or scale_key.startswith(("lakh", "crore")):
            currency = "INR"
        else:
            currency = "UNKNOWN"
        add(*match.span(), minor, currency)

    # 2. Compound word currency forms ("one lakh ninety nine thousand rupees") BEFORE bare lakh/crore.
    for pattern, currency in ((_WORD_INR_RE, "INR"), (_WORD_USD_RE, "USD")):
        for match in pattern.finditer(text):
            if _overlaps(*match.span(), blocked) or _overlaps(*match.span(), spans):
                continue
            prefix_ctx = text[max(0, match.start(1) - 10) : match.start(1)].casefold()
            if prefix_ctx.endswith("point "):
                continue
            major = _parse_extended_word_int(match[1])
            if major is None:
                continue
            minor_part = _parse_minor_units(match[2])
            if minor_part is None:
                continue
            add(*match.span(), major * 100 + minor_part, currency)

    # 3. Standalone Indian lakh / crore word scales (supports decimals & trailing thousands without 'rupees').
    for match in _LAKH_CRORE_WORD_RE.finditer(text):
        if _overlaps(*match.span(), blocked) or _overlaps(*match.span(), spans):
            continue
        currency = "USD" if (match["pre_usd"] or match["post_usd"]) else "INR"
        dec_qty = _parse_decimal_word_qty(match["num"]) if "point" in match["num"].casefold() else None
        if dec_qty is not None:
            mult = 100_000 if match["scale"].casefold().startswith("lakh") else 10_000_000
            minor = int((dec_qty * Decimal(mult) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            add(*match.span(), minor, currency)
            continue
        extended = _parse_extended_word_int(match["full"])
        if extended is not None:
            add(*match.span(), extended * 100, currency)
            continue
        qty = _parse_word_int(match["num"])
        if qty is None:
            continue
        mult = 100_000 if match["scale"].casefold().startswith("lakh") else 10_000_000
        add(*match.span(), qty * mult * 100, currency)

    # 3b. Explicit foreign currencies (EUR, GBP, CAD, AUD, JPY, etc.) in spoken output must tag FOREIGN.
    if allow_foreign_amounts:
        for pattern in (_PREFIX_FOREIGN_RE, _SUFFIX_FOREIGN_RE):
            for match in pattern.finditer(text):
                major = int(match[1].replace(",", ""))
                minor_part = int(match[2].ljust(2, "0")) if match[2] is not None else 0
                add(*match.span(), major * 100 + minor_part, "FOREIGN")

    # 4. Explicit currency decimal forms.
    for pattern, currency in (
        (_PREFIX_INR_DEC_RE, "INR"),
        (_PREFIX_USD_DEC_RE, "USD"),
        (_SUFFIX_INR_DEC_RE, "INR"),
        (_SUFFIX_USD_DEC_RE, "USD"),
    ):
        for match in pattern.finditer(text):
            major = int(match[1].replace(",", ""))
            minor_part = int(match[2].ljust(2, "0"))
            add(*match.span(), major * 100 + minor_part, currency)

    # 5. Explicit currency integer + optional paise/cents forms.
    for pattern, currency in (
        (_PREFIX_INR_INT_RE, "INR"),
        (_PREFIX_USD_INT_RE, "USD"),
        (_SUFFIX_INR_INT_RE, "INR"),
        (_SUFFIX_USD_INT_RE, "USD"),
    ):
        for match in pattern.finditer(text):
            major = int(match[1].replace(",", ""))
            minor_part = _parse_minor_units(match[2])
            if minor_part is None:
                continue
            add(*match.span(), major * 100 + minor_part, currency)

    # 6. Standalone minor-unit amounts ("500 paise" -> 500 minor units, NOT 50,000!).
    for pattern, currency in ((_STANDALONE_PAISE_RE, "INR"), (_STANDALONE_CENTS_RE, "USD")):
        for match in pattern.finditer(text):
            raw = match[1].replace(",", "").strip()
            val = int(raw) if raw.isdigit() else _parse_word_int(raw)
            if val is not None:
                add(*match.span(), val, currency)

    # 7. Bare decimal amounts in ASR output (e.g. "inner 16,391.47", "NR756.23", "1,25,000.50").
    if allow_bare_decimal:
        for match in _BARE_DECIMAL_RE.finditer(text):
            if _overlaps(*match.span(), blocked) or _overlaps(*match.span(), spans):
                continue
            after = text[match.end() : match.end() + 16]
            if re.match(r"^\s*(?:%|percent\b|per\s+cent\b)", after, re.IGNORECASE):
                continue
            before = text[max(0, match.start() - 10) : match.start()].casefold()
            if re.search(r"(?:\binner|\bnr|\binr|\brs\.?|₹)\s*$", before):
                currency = "INR"
            elif re.search(r"(?:\busd|\$)\s*$", before):
                currency = "USD"
            else:
                currency = "UNKNOWN"
            major = int(match[1].replace(",", ""))
            minor_part = int(match[2])
            add(*match.span(), major * 100 + minor_part, currency)

    # 8. Context-cued bare whole integers in ASR output (never overlapping dates/terms/paise/units).
    if allow_cued_bare_int:
        for match in _CUED_BARE_INT_RE.finditer(text):
            num_start, num_end = match.span(1)
            if _overlaps(num_start, num_end, blocked) or _overlaps(num_start, num_end, spans):
                continue
            if _NON_MONEY_FOLLOW_RE.match(text[num_end : num_end + 24]):
                continue
            major = int(match[1].replace(",", ""))
            add(num_start, num_end, major * 100, "UNKNOWN")

    found.sort(key=lambda item: item["span"][0])
    spans.sort()
    return found, spans


def _normalize_spelled_email_fragment(fragment: str) -> tuple[str, int] | None:
    """Convert bank _spell() or Whisper spoken email forms into (canonical email, consumed_end)."""
    literal = _LITERAL_EMAIL_RE.search(fragment)
    if literal:
        return literal[0].casefold(), literal.end()
    work = fragment.replace("’", "'")
    raw_matches = list(re.finditer(r"[a-zA-Z0-9]+(?:\.(?=\s|$|[?!,;]))?|[@._+\-]", work))
    if not raw_matches:
        return None
    tokens: list[tuple[str, int]] = []
    idx = 0
    while idx < len(raw_matches):
        raw_tok = raw_matches[idx][0]
        low = raw_tok.casefold()
        if raw_tok.endswith(".") and len(raw_tok) > 1:
            if len(raw_tok) == 2 and raw_tok[0].isalnum():
                low = raw_tok[0].casefold()
            else:
                tokens.append((raw_tok[:-1].casefold(), max(0, raw_matches[idx].end() - 1)))
                tokens.append((".", raw_matches[idx].end()))
                idx += 1
                continue
        if low == "under" and idx + 1 < len(raw_matches) and raw_matches[idx + 1][0].casefold() == "score":
            tokens.append(("underscore", raw_matches[idx + 1].end()))
            idx += 2
            continue
        tokens.append((low, raw_matches[idx].end()))
        idx += 1

    at_idx = next((i for i, (tok, _) in enumerate(tokens) if tok in ("at", "@")), len(tokens))
    spelled_local = any(
        (len(tok) == 1 and tok.isalpha()) or tok.isdigit()
        for tok, _ in tokens[:at_idx]
    )

    parts: list[str] = []
    seen_at = False
    seen_dot_after_at = False
    consumed_end = 0
    for tok, tok_end in tokens:
        if tok in _EMAIL_SYMBOL_WORDS:
            sym = _EMAIL_SYMBOL_WORDS[tok]
            if sym == "@":
                if seen_at:
                    return None
                seen_at = True
            elif sym == "." and seen_at:
                seen_dot_after_at = True
            parts.append(sym)
            consumed_end = tok_end
        elif tok in ("@", ".", "_", "-", "+"):
            if tok == "@":
                if seen_at:
                    return None
                seen_at = True
            elif tok == "." and seen_at:
                seen_dot_after_at = True
            parts.append(tok)
            consumed_end = tok_end
        elif spelled_local and tok in _DIGIT_WORDS and tok not in ("o", "oh"):
            parts.append(_DIGIT_WORDS[tok])
            consumed_end = tok_end
        elif re.fullmatch(r"[a-z0-9]+", tok):
            if seen_dot_after_at and len(tok) > 1 and parts and parts[-1] not in (".", "-", "_"):
                break
            parts.append(tok)
            consumed_end = tok_end
        else:
            break
    candidate = "".join(parts).strip(".")
    if not _LITERAL_EMAIL_RE.fullmatch(candidate):
        return None
    return candidate, consumed_end


def _extract_emails(text: str) -> tuple[list[str], list[tuple[int, int]]]:
    emails: list[str] = []
    spans: list[tuple[int, int]] = []
    for match in _LITERAL_EMAIL_RE.finditer(text):
        emails.append(match[0].casefold())
        spans.append(match.span())
    for match in _EMAIL_CONTEXT_RE.finditer(text):
        if _overlaps(*match.span(1), spans):
            continue
        parsed = _normalize_spelled_email_fragment(match[1])
        if parsed:
            email, consumed_end = parsed
            emails.append(email)
            spans.append((match.start(1), match.start(1) + max(consumed_end, 1)))
    masked = list(text)
    for s_start, s_end in spans:
        for pos in range(s_start, min(s_end, len(masked))):
            masked[pos] = "|"
    for match in _GENERIC_SPOKEN_EMAIL_RE.finditer("".join(masked)):
        if _overlaps(*match.span(1), spans):
            continue
        frag_start = match.start(1)
        parsed = _normalize_spelled_email_fragment(match.string[frag_start : match.end()])
        if parsed:
            email, consumed_end = parsed
            emails.append(email)
            spans.append((frag_start, frag_start + max(consumed_end, 1)))
    return emails, spans


def _has_card_context(text: str, seq_start: int) -> bool:
    before = text[max(0, seq_start - 56) : seq_start]
    clause = re.split(r"[.!?]", before)[-1]
    return bool(_CARD_SPOKEN_CONTEXT_RE.search(clause))


def _spoken_digit_sequences(text: str, excluded: list[tuple[int, int]]) -> tuple[list[str], list[dict]]:
    """Extract contiguous digit sequences outside date/amount/percentage/email spans."""
    word_or_num = re.compile(
        r"(?:double|triple)\s+(?:[0-9]|zero|oh|one|two|three|four|five|six|seven|eight|nine)\b"
        r"|[0-9]+"
        r"|\b(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)\b",
        re.IGNORECASE,
    )
    items: list[dict] = []
    cur: list[str] = []
    cur_start: int | None = None
    last_end: int | None = None

    def flush() -> None:
        nonlocal cur, cur_start, last_end
        if cur and cur_start is not None and last_end is not None:
            val = "".join(cur)
            items.append({
                "value": val,
                "span": [cur_start, last_end],
                "has_card_context": _has_card_context(text, cur_start),
            })
        cur = []
        cur_start = None
        last_end = None

    for match in word_or_num.finditer(text):
        if _overlaps(*match.span(), excluded):
            flush()
            continue
        gap = text[last_end : match.start()] if last_end is not None else ""
        if cur and not re.fullmatch(r"[()\s,\-–—+]*", gap):
            flush()
        if cur_start is None:
            cur_start = match.start()
        cur.append(_tokens_to_digits(match[0]))
        last_end = match.end()
    flush()
    return [item["value"] for item in items], items


def extract_expected_numbers(text: str) -> dict:
    """Extract role-bound, ordered numeric & contact commitments from proposal read-back text."""
    norm = _normalize_acronyms(text)
    dates, date_spans = _extract_dates(norm)
    percentages, pct_spans = _extract_percentages(norm, date_spans)
    terms_months, term_spans = _extract_terms(norm, date_spans + pct_spans)
    non_money = date_spans + pct_spans + term_spans
    amount_slots, amount_spans = _extract_amounts(
        norm,
        blocked=non_money,
        allow_bare_decimal=False,
        allow_cued_bare_int=False,
        allow_foreign_amounts=False,
    )
    emails, email_spans = _extract_emails(norm)

    card_endings: list[str] = []
    for match in _CARD_ENDING_EXPECTED_RE.finditer(norm):
        digits = _tokens_to_digits(match[1])
        if len(digits) == 4:
            card_endings.append(digits)

    mobiles: list[str] = []
    for match in _MOBILE_EXPECTED_RE.finditer(norm):
        digits = _tokens_to_digits(match[1] or match[2])
        if 10 <= len(digits) <= 12:
            mobiles.append(digits)

    otps: list[str] = []
    for match in _OTP_EXPECTED_RE.finditer(norm):
        digits = _tokens_to_digits(match[1])
        if len(digits) == 6:
            otps.append(digits)

    # Detect unparsed commitments in expected_text so the gate NEVER fails open.
    unparsed: list[dict] = []
    for marker in _EXPECTED_CURRENCY_MARKER_RE.finditer(norm):
        if not _overlaps(*marker.span(), amount_spans):
            unparsed.append({"kind": "unparsed_currency", "token": marker[0], "span": list(marker.span())})
    for num_date in _NUMERIC_DATE_RE.finditer(norm):
        if not _overlaps(*num_date.span(), date_spans):
            unparsed.append({"kind": "unparsed_date", "token": num_date[0], "span": list(num_date.span())})
    if len(card_endings) < len(_CARD_COMMITMENT_RE.findall(norm)):
        unparsed.append({"kind": "unparsed_card_ending"})
    if len(mobiles) < len(_MOBILE_COMMITMENT_RE.findall(norm)):
        unparsed.append({"kind": "unparsed_mobile"})
    stray_at = any(not _overlaps(m.start(), m.end(), email_spans) for m in re.finditer(r"@", norm))
    if len(emails) < len(_EMAIL_CUE_RE.findall(norm)) or stray_at:
        unparsed.append({"kind": "unparsed_email"})

    return {
        "amounts_paise": [slot["minor"] for slot in amount_slots],
        "amount_slots": amount_slots,
        "card_endings": card_endings,
        "mobiles": mobiles,
        "otps": otps,
        "emails": emails,
        "terms_months": terms_months,
        "dates": dates,
        "days": [d["day"] for d in dates],
        "years": [d["year"] for d in dates if d["year"] is not None],
        "percentages": percentages,
        "unparsed": unparsed,
    }


def extract_spoken_numbers(transcript: str) -> dict:
    """Extract non-overlapping, role-bound numeric & contact commitments from an ASR transcript."""
    norm = _normalize_acronyms(transcript)
    dates, date_spans = _extract_dates(norm)
    percentages, pct_spans = _extract_percentages(norm, date_spans)
    terms_months, term_spans = _extract_terms(norm, date_spans + pct_spans)
    non_money = date_spans + pct_spans + term_spans
    amount_slots, amount_spans = _extract_amounts(
        norm,
        blocked=non_money,
        allow_bare_decimal=True,
        allow_cued_bare_int=True,
        allow_foreign_amounts=True,
    )
    emails, email_spans = _extract_emails(norm)
    digit_sequences, digit_sequence_items = _spoken_digit_sequences(
        norm, non_money + amount_spans + email_spans
    )
    unparsed_currencies = [
        {"token": marker[0], "span": list(marker.span())}
        for marker in _SPOKEN_CURRENCY_MARKER_RE.finditer(norm)
        if not _overlaps(*marker.span(), amount_spans)
    ]
    return {
        "amounts_paise": [slot["minor"] for slot in amount_slots],
        "amount_slots": amount_slots,
        "digit_sequences": digit_sequences,
        "digit_sequence_items": digit_sequence_items,
        "emails": emails,
        "terms_months": terms_months,
        "dates": dates,
        "days": [d["day"] for d in dates],
        "years": [d["year"] for d in dates if d["year"] is not None],
        "percentages": percentages,
        "unparsed_currencies": unparsed_currencies,
    }


def _display_amount(minor: int, currency: str) -> str:
    major, fraction = divmod(abs(minor), 100)
    sign = "-" if minor < 0 else ""
    return f"{currency} {sign}{major}.{fraction:02d}"


def _exact_digit_sequence_present(target: str, sequences: list[str]) -> bool:
    """Require exact whole-sequence equality after grouping normalization (no substring containment)."""
    return any(seq == target for seq in sequences)


def compare_readback_numbers(expected_text: str, transcript: str) -> dict:
    """Verify every numeric & contact commitment in expected_text appears in exact role & order in transcript."""
    expected = extract_expected_numbers(expected_text)
    spoken = extract_spoken_numbers(transcript)
    missing: list[dict] = []

    if expected["unparsed"]:
        return {
            "verified": False,
            "expected": expected,
            "spoken": spoken,
            "missing": list(expected["unparsed"]),
            "transcript": transcript,
            "reason": "unparsed_expected_commitments",
        }

    # 1. Semantic role-bound & ordered 1-to-1 monetary matching.
    exp_amounts = expected["amount_slots"]
    spk_amounts = spoken["amount_slots"]
    if len(exp_amounts) == len(spk_amounts):
        for idx, (exp_slot, spk_slot) in enumerate(zip(exp_amounts, spk_amounts, strict=True)):
            currency_conflict = spk_slot["currency"] != "UNKNOWN" and spk_slot["currency"] != exp_slot["currency"]
            role_conflict = (
                exp_slot["role"] != "amount"
                and spk_slot["role"] != "amount"
                and exp_slot["role"] != spk_slot["role"]
                and not (
                    {exp_slot["role"], spk_slot["role"]} <= {"dispute_amount", "principal"}
                    and exp_slot["role"] == "dispute_amount"
                )
            )
            if spk_slot["minor"] != exp_slot["minor"] or currency_conflict or role_conflict:
                mismatch_reason = (
                    "currency_mismatch"
                    if currency_conflict
                    else "role_mismatch"
                    if role_conflict
                    else "amount_order_or_value_mismatch"
                )
                missing.append({
                    "kind": "amount_paise",
                    "index": idx,
                    "role": exp_slot["role"],
                    "value": exp_slot["minor"],
                    "currency": exp_slot["currency"],
                    "display": _display_amount(exp_slot["minor"], exp_slot["currency"]),
                    "observed_value": spk_slot["minor"],
                    "observed_currency": spk_slot["currency"],
                    "observed_role": spk_slot["role"],
                    "detail": mismatch_reason,
                })
    else:
        # Compare aligned prefix and report missing or extra hallucinated amounts clearly.
        matched_spk = Counter((s["minor"], s["currency"]) for s in spk_amounts)
        for idx, exp_slot in enumerate(exp_amounts):
            exact_key = (exp_slot["minor"], exp_slot["currency"])
            unknown_key = (exp_slot["minor"], "UNKNOWN")
            if matched_spk[exact_key] > 0:
                matched_spk[exact_key] -= 1
            elif matched_spk[unknown_key] > 0:
                matched_spk[unknown_key] -= 1
            else:
                missing.append({
                    "kind": "amount_paise",
                    "index": idx,
                    "role": exp_slot["role"],
                    "value": exp_slot["minor"],
                    "currency": exp_slot["currency"],
                    "display": _display_amount(exp_slot["minor"], exp_slot["currency"]),
                })
        if len(spk_amounts) > len(exp_amounts):
            for (minor, currency), count in matched_spk.items():
                for _ in range(count):
                    missing.append({
                        "kind": "extra_amount",
                        "value": minor,
                        "currency": currency,
                        "display": _display_amount(minor, currency),
                    })
            if not any(m["kind"] == "extra_amount" for m in missing):
                missing.append({
                    "kind": "extra_amount",
                    "expected_count": len(exp_amounts),
                    "observed_count": len(spk_amounts),
                })

    # 2. Exact whole-sequence digit commitments (consumed per target; context-checked & extra-rejected).
    remaining_items = list(spoken["digit_sequence_items"])
    for ending in expected["card_endings"]:
        matched_idx = next(
            (i for i, item in enumerate(remaining_items) if item["value"] == ending and item["has_card_context"]),
            None,
        )
        if matched_idx is not None:
            remaining_items.pop(matched_idx)
        else:
            missing.append({"kind": "card_ending", "value": ending})

    for mobile in expected["mobiles"]:
        matched_idx = next((i for i, item in enumerate(remaining_items) if item["value"] == mobile), None)
        if matched_idx is not None:
            remaining_items.pop(matched_idx)
        else:
            missing.append({"kind": "mobile", "value": mobile})

    for otp in expected["otps"]:
        matched_idx = next((i for i, item in enumerate(remaining_items) if item["value"] == otp), None)
        if matched_idx is not None:
            remaining_items.pop(matched_idx)
        else:
            missing.append({"kind": "otp", "value": otp})

    normalized_transcript = _normalize_acronyms(transcript)
    for extra_item in remaining_items:
        val = extra_item["value"]
        if expected["card_endings"] and len(val) == 4:
            missing.append({"kind": "extra_card_ending", "value": val})
        elif expected["mobiles"] and 10 <= len(val) <= 12:
            missing.append({"kind": "extra_mobile", "value": val})
        elif expected["otps"] and len(val) == 6:
            missing.append({"kind": "extra_otp", "value": val})
        else:
            start, end = extra_item["span"]
            for amount in spk_amounts:
                amount_start, amount_end = amount["span"]
                gap = (normalized_transcript[end:amount_start] if end <= amount_start
                       else normalized_transcript[amount_end:start])
                if _AMOUNT_DIGIT_GAP.fullmatch(gap):
                    missing.append({"kind": "extra_digits_next_to_amount", "value": val})
                    break

    for extra_cur in spoken.get("unparsed_currencies", ()):
        missing.append({"kind": "extra_unparsed_currency", "token": extra_cur["token"]})

    # 3. Email commitments (exact canonical match, no extra wrong emails).
    spk_emails = Counter(spoken["emails"])
    for email in expected["emails"]:
        if spk_emails[email] > 0:
            spk_emails[email] -= 1
        else:
            missing.append({"kind": "email", "value": email})
    for extra_email, count in spk_emails.items():
        if count > 0 and expected["emails"]:
            missing.append({"kind": "extra_email", "value": extra_email})

    # 4. Term-months strictly bound to month/EMI/installment context (never stolen from dates).
    spk_terms = Counter(spoken["terms_months"])
    for term in expected["terms_months"]:
        if spk_terms[term] > 0:
            spk_terms[term] -= 1
        else:
            missing.append({"kind": "term_months", "value": term})
    for extra_term, count in spk_terms.items():
        if count > 0 and expected["terms_months"]:
            missing.append({"kind": "extra_term_months", "value": extra_term})

    # 5. Dates strictly bound to date context (day + month + optional year).
    remaining_dates = list(spoken["dates"])
    for exp_date in expected["dates"]:
        matched_idx = None
        for idx, spk_date in enumerate(remaining_dates):
            if spk_date["day"] == exp_date["day"] and spk_date["month"] == exp_date["month"]:
                if exp_date["year"] is None or spk_date["year"] == exp_date["year"]:
                    matched_idx = idx
                    break
        if matched_idx is not None:
            remaining_dates.pop(matched_idx)
        else:
            missing.append({
                "kind": "date",
                "day": exp_date["day"],
                "month": exp_date["month"],
                "year": exp_date["year"],
            })
    if expected["dates"]:
        for extra_date in remaining_dates:
            missing.append({
                "kind": "extra_date",
                "day": extra_date["day"],
                "month": extra_date["month"],
                "year": extra_date["year"],
            })

    # 6. Percentages.
    spk_pcts = Counter(spoken["percentages"])
    for pct in expected["percentages"]:
        if spk_pcts[pct] > 0:
            spk_pcts[pct] -= 1
        else:
            missing.append({"kind": "percentage", "value": pct})
    if expected["percentages"]:
        for extra_pct, count in spk_pcts.items():
            if count > 0:
                missing.append({"kind": "extra_percentage", "value": extra_pct})

    verified = not missing
    return {
        "verified": verified,
        "expected": expected,
        "spoken": spoken,
        "missing": missing,
        "transcript": transcript,
        "reason": "" if verified else "readback_number_mismatch",
    }


@dataclass(frozen=True)
class ReadbackAuditResult:
    """Typed outcome of a spoken read-back numeric fidelity audit."""

    verified: bool
    reason: str
    transcript: str
    expected: dict = field(default_factory=dict)
    spoken: dict = field(default_factory=dict)
    missing: list[dict] = field(default_factory=list)
    auditor: str = ""
    primary_transcript: str | None = None
    fallback_checked: str | None = None
    error: str | None = None

    @classmethod
    def from_dict(cls, data: dict) -> ReadbackAuditResult:
        return cls(
            verified=bool(data.get("verified")),
            reason=str(data.get("reason", "")),
            transcript=str(data.get("transcript", "")),
            expected=dict(data.get("expected") or {}),
            spoken=dict(data.get("spoken") or {}),
            missing=list(data.get("missing") or ()),
            auditor=str(data.get("auditor", "")),
            primary_transcript=data.get("primary_transcript"),
            fallback_checked=data.get("fallback_checked"),
            error=data.get("error"),
        )

    def to_dict(self) -> dict:
        payload = {
            "verified": self.verified,
            "reason": self.reason,
            "transcript": self.transcript,
            "expected": self.expected,
            "spoken": self.spoken,
            "missing": self.missing,
            "auditor": self.auditor,
        }
        if self.primary_transcript is not None:
            payload["primary_transcript"] = self.primary_transcript
        if self.fallback_checked is not None:
            payload["fallback_checked"] = self.fallback_checked
        if self.error is not None:
            payload["error"] = self.error
        return payload


class ReadbackNumberGate:
    """Two-tier local CPU faster-whisper gate verifying rendered TTS commitments before commit."""

    def __init__(
        self,
        transcribe_pcm: Callable[[bytes, int], str] | None = None,
        *,
        model_name: str = WHISPER_MODEL,
        fallback_model: str | None = WHISPER_FALLBACK_MODEL,
    ) -> None:
        self._model_name = model_name
        self._fallback_model = fallback_model
        self._auditor = LocalWhisperReadbackAuditor(
            transcribe_pcm=transcribe_pcm,
            fallback_model=fallback_model,
        )
        self.auditor_id = (
            "injected"
            if transcribe_pcm is not None
            else f"faster-whisper/{self._model_name}/{WHISPER_COMPUTE_TYPE}/beam{WHISPER_BEAM_SIZE}"
        )

    def verify_transcript(self, expected_text: str, transcript: str) -> ReadbackAuditResult:
        result = compare_readback_numbers(expected_text, transcript)
        result["auditor"] = self.auditor_id
        return ReadbackAuditResult.from_dict(result)

    @staticmethod
    def _has_currency_conflict(result: dict) -> bool:
        """A second transcription cannot clear an explicit conflicting currency in the first."""
        expected = {slot["currency"] for slot in result["expected"]["amount_slots"]}
        if not expected:
            return False
        if any(item.get("detail") == "currency_mismatch" for item in result["missing"]):
            return True
        spoken = result["spoken"]
        currencies = {slot["currency"] for slot in spoken["amount_slots"] if slot["currency"] != "UNKNOWN"}
        for marker in spoken["unparsed_currencies"]:
            unit = _EXPLICIT_CURRENCY_UNIT.fullmatch(marker["token"])
            if unit:
                currencies.add(unit.lastgroup)
        return bool(currencies - expected)

    def audit_pcm_sync(self, expected_text: str, pcm16: bytes, sample_rate: int = 24_000) -> dict:
        try:
            transcript = self._auditor._transcribe(pcm16, sample_rate, model_name=self._model_name)
            result = compare_readback_numbers(expected_text, transcript)
            result["auditor"] = self.auditor_id
            if (
                not result["verified"]
                and result.get("reason") != "unparsed_expected_commitments"
                and self._auditor._transcribe_pcm is None
                and self._fallback_model
                and self._fallback_model != self._model_name
                and not self._has_currency_conflict(result)
            ):
                try:
                    second_tx = self._auditor._transcribe(pcm16, sample_rate, model_name=self._fallback_model)
                    second = compare_readback_numbers(expected_text, second_tx)
                    second["primary_transcript"] = transcript
                    second["auditor"] = (
                        f"faster-whisper/{self._fallback_model}/{WHISPER_COMPUTE_TYPE}/beam{WHISPER_BEAM_SIZE}"
                    )
                    if not second["verified"]:
                        second["fallback_checked"] = self._fallback_model
                    return second
                except Exception:
                    pass
            return result
        except Exception as exc:
            return {
                "verified": False,
                "expected": extract_expected_numbers(expected_text),
                "spoken": {},
                "missing": [],
                "transcript": "",
                "reason": "readback_audit_error",
                "error": type(exc).__name__,
                "auditor": self.auditor_id,
            }

    def audit_result_sync(self, expected_text: str, pcm16: bytes, sample_rate: int = 24_000) -> ReadbackAuditResult:
        return ReadbackAuditResult.from_dict(self.audit_pcm_sync(expected_text, pcm16, sample_rate))

    async def audit_pcm(self, expected_text: str, pcm16: bytes, sample_rate: int = 24_000) -> dict:
        return await asyncio.to_thread(self.audit_pcm_sync, expected_text, pcm16, sample_rate)

    async def audit_result(self, expected_text: str, pcm16: bytes, sample_rate: int = 24_000) -> ReadbackAuditResult:
        return ReadbackAuditResult.from_dict(await self.audit_pcm(expected_text, pcm16, sample_rate))
