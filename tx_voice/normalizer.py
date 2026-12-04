"""Standalone spoken-form TTS normalization for monetary amounts, acronyms, and card endings."""

from __future__ import annotations

import re

from bank.receipts import spoken_money as _receipt_money

_DIGIT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
_CARD_ENDING = re.compile(
    r"(?P<label>\bcard[ \t]+ending[ \t]+(?:in[ \t]+)?)(?P<digits>[0-9]{4})"
    r"(?!\w|\s*(?:[-/.,–—−'’]\s*)?\d|\s*[%$₹£€])",
    re.IGNORECASE,
)
_SPACE = r"[^\S\r\n]"
_MAJOR = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3}|[0-9]+)"
_QUANTITY = rf"(?P<sign>[-−+]?)(?P<rupees>{_MAJOR})(?:\.(?P<paise>[0-9]{{1,2}}))?"
_SCALES = {
    "thousand": 1_000, "lakh": 100_000, "million": 1_000_000, "crore": 10_000_000, "billion": 1_000_000_000,
}
_SCALE = rf"(?:{_SPACE}+(?P<scale>{'|'.join(_SCALES)})s?)?"
# Match a whole amount. A sentence comma is punctuation, while a comma followed by a digit belongs to the number.
_START = r"(?<![\w@/.$£€¥-])(?<![0-9],)"
_END = r"(?!\w|[.,][0-9]|[-/@]\w)"
_PREFIX_INR = re.compile(
    rf"{_START}(?P<before_sign>[-−+]?)(?:(?:INR|Rs)(?:{_SPACE}+|(?=[0-9]))|Rs\.{_SPACE}*|₹{_SPACE}*)"
    rf"{_QUANTITY}{_SCALE}(?:{_SPACE}+rupees?)?{_END}", re.IGNORECASE,
)
_SUFFIX_INR = re.compile(
    rf"{_START}{_QUANTITY}{_SCALE}(?:{_SPACE}+(?:INR|Rs|rupees?)|{_SPACE}*₹){_END}", re.IGNORECASE,
)
# Spoken references to the currency itself, e.g. “the account is in INR”. Leave identifiers and malformed amounts intact.
_CURRENCY_NAME = re.compile(
    rf"{_START}(?:INR|₹)(?![\w/@+-]|\.\w|{_SPACE}*[-−+]?[0-9])", re.IGNORECASE,
)
_EMI_ACRONYM = re.compile(r"\bEMI(?P<plural>s)?\b")


def spoken_digits(digits: str) -> str:
    """Render an ASCII digit sequence as space-separated English digit words."""
    if not digits or not digits.isascii() or not digits.isdigit():
        raise ValueError("Expected an ASCII digit string")
    return " ".join(_DIGIT_WORDS[int(ch)] for ch in digits)


def spoken_money(paise: int) -> str:
    """Format an INR amount in integer paise into unambiguous spoken rupees and paise."""
    if type(paise) is not int or paise < 0:
        raise ValueError("Expected a non-negative integer paise amount")
    return _receipt_money(paise)


def format_card_endings(text: str) -> str:
    """Expand four-digit card endings into spoken digit words (avoiding '2001 -> Hector' TTS glitches)."""
    return _CARD_ENDING.sub(lambda match: match["label"] + spoken_digits(match["digits"]), text)


def _replace_inr(match: re.Match[str]) -> str:
    signs = (match.groupdict().get("before_sign") or "") + match["sign"]
    if len(signs) > 1:
        return match[0]
    rupees = int(match["rupees"].replace(",", ""))
    paise = int((match["paise"] or "").ljust(2, "0"))
    multiplier = _SCALES[match["scale"].lower()] if match["scale"] else 1
    prefix = "minus " if signs in ("-", "−") else "plus " if signs == "+" else ""
    return prefix + spoken_money((rupees * 100 + paise) * multiplier)


def format_for_tts(
    text: str,
    *,
    expand_card_endings: bool = True,
    emi_initialism: str = "E.M.I.",
) -> str:
    """Convert canonical INR amounts, EMI acronyms, and optional card endings for speech synthesis."""
    spoken = _PREFIX_INR.sub(_replace_inr, text)
    spoken = _SUFFIX_INR.sub(_replace_inr, spoken)
    spoken = _CURRENCY_NAME.sub("Indian rupees", spoken)
    spoken = _EMI_ACRONYM.sub(
        lambda match: f"{emi_initialism}s" if match["plural"] else emi_initialism,
        spoken,
    )
    if expand_card_endings:
        spoken = format_card_endings(spoken)
    return spoken
