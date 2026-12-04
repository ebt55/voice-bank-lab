"""Normalize canonical bank text into unambiguous spoken prose for TTS synthesis."""

import re

from bank.otp import spoken_digits
from bank.receipts import spoken_money


_CARD_ENDING = re.compile(
    r"(?P<label>\bcard[ \t]+ending[ \t]+(?:in[ \t]+)?)(?P<digits>[0-9]{4})"
    r"(?!\w|\s*(?:[-/.,–—−'’]\s*)?\d|\s*[%$₹£€])",
    re.IGNORECASE,
)
_INR_AMOUNT = re.compile(r"\bINR[ \t]+(?P<rupees>[0-9][0-9,]*)(?:\.(?P<paise>[0-9]{1,2}))?\b")
_EMI_ACRONYM = re.compile(r"\bEMI(?P<plural>s)?\b")


def format_card_endings(text: str) -> str:
    return _CARD_ENDING.sub(lambda match: match["label"] + spoken_digits(match["digits"]), text)


def _replace_inr(match: re.Match[str]) -> str:
    rupees = int(match["rupees"].replace(",", ""))
    frac = match["paise"]
    paise = int(frac.ljust(2, "0")) if frac is not None else 0
    return spoken_money(rupees * 100 + paise)


def _replace_emi(match: re.Match[str]) -> str:
    return "E M Is" if match["plural"] else "E M I"


def format_for_tts(text: str, *, expand_card_endings: bool = True) -> str:
    """Convert canonical INR amounts, EMI acronyms and optional card endings for speech synthesis."""
    spoken = _INR_AMOUNT.sub(_replace_inr, text)
    spoken = _EMI_ACRONYM.sub(_replace_emi, spoken)
    if expand_card_endings:
        spoken = format_card_endings(spoken)
    return spoken
