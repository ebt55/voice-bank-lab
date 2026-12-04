"""Shared deterministic code and speech helpers for fictional messages."""

from functools import lru_cache
import json
from pathlib import Path
import re


_DIGITS = "zero one two three four five six seven eight nine".split()
OTHER_NUMBER = "+910999999999"
_BOOK_PATH = Path(__file__).with_name("otp_codes.json")


class CodebookUnavailable(RuntimeError):
    """The measured fictional-code directory is absent or invalid."""


def otp_candidate(customer_id: str, issue: int = 1, attempt: int = 1) -> str:
    """Nominate an unrepeated six-digit code for an account, issue, and probe wave."""
    if (not isinstance(customer_id, str) or re.fullmatch(r"C0(?:0[1-9]|[1-4][0-9]|50)", customer_id) is None
            or type(issue) is not int or issue not in (1, 2) or type(attempt) is not int or not 1 <= attempt <= 10_000):
        raise ValueError("Invalid OTP candidate coordinates")
    ordinal = 100 * (attempt - 1) + 2 * (int(customer_id[1:]) - 1) + issue - 1
    # A permutation over all six-digit strings keeps replacement candidates globally unique.
    return f"{(704_827 * ordinal + 920_431) % 1_000_000:06d}"


@lru_cache(maxsize=1)
def _approved_codes() -> dict[str, tuple[str, str]]:
    try:
        data = json.loads(_BOOK_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CodebookUnavailable("The approved demo codebook is unavailable") from error
    subjects = {f"C{number:03d}" for number in range(1, 51)}
    if (not isinstance(data, dict) or data.keys() != subjects or any(
            not isinstance(pair, list) or len(pair) != 2 or any(
                not isinstance(code, str) or re.fullmatch(r"[0-9]{6}", code) is None for code in pair)
            for pair in data.values())):
        raise CodebookUnavailable("The approved demo codebook has invalid entries")
    if len({code for pair in data.values() for code in pair}) != 100:
        raise CodebookUnavailable("The approved demo codebook repeats a code")
    return {subject: (pair[0], pair[1]) for subject, pair in data.items()}


def otp_code(customer_id: str, issue: int = 1) -> str:
    """Return the code for this account and issue from the measured directory."""
    if type(issue) is not int or issue not in (1, 2):
        raise ValueError("Expected OTP issue 1 or 2")
    return _approved_codes()[customer_id][issue - 1]


def spoken_digits(digits: str) -> str:
    if re.fullmatch(r"[0-9]+", digits) is None:
        raise ValueError("Expected a nonempty string of ASCII digits")
    return " ".join(_DIGITS[int(digit)] for digit in digits)
