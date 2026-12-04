"""Explicit cue-based normalization for quantities that callers speak."""

from datetime import date
import re
import unicodedata


NORMALIZER_VERSION = "caller-speech-v1"
DIGITS = "zero one two three four five six seven eight nine".split()
SMALL = DIGITS + "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "zero ten twenty thirty forty fifty sixty seventy eighty ninety".split()
ORDINAL_DAYS = (
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth",
    "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth",
    "seventeenth", "eighteenth", "nineteenth", "twentieth", "twenty-first", "twenty-second",
    "twenty-third", "twenty-fourth", "twenty-fifth", "twenty-sixth", "twenty-seventh",
    "twenty-eighth", "twenty-ninth", "thirtieth", "thirty-first",
)
MONTHS = "January February March April May June July August September October November December".split()
ISO_DATE = re.compile(r"(?<!\w)[0-9]{4}-[0-9]{2}-[0-9]{2}(?!\w)")
AMOUNT = r"-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3}|[0-9]+)(?:\.[0-9]{1,2})?"
RUPEES = re.compile(
    rf"(?<![\w.,])(?:(?:₹|INR\b|Rs\.)\s*(?P<prefix>{AMOUNT})(?![\w,]|\.[0-9])"
    rf"|(?P<suffix>{AMOUNT})\s+rupees?\b)",
    re.IGNORECASE,
)
DIGIT_CUE = re.compile(
    r"\b(ending in|last four(?: digits)?(?: are)?|last 4 digits(?: are)?|"
    r"(?:PIN|OTP|suffix|(?:mobile|phone)(?: number)?)(?: is| to| as| ends in)?)"
    r"(\s*:?\s*)(\+?[0-9]{3,}(?:[- ][0-9]{2,})*)(?!\w|[.,][0-9])",
    re.IGNORECASE,
)
STANDALONE_MOBILE = re.compile(r"(?<!\w)\+91[0-9]{10}(?!\w|[.,][0-9])")


def _number(value):
    if value < 20:
        return SMALL[value]
    if value < 100:
        tens, units = divmod(value, 10)
        return TENS[tens] if not units else f"{TENS[tens]}-{SMALL[units]}"
    for divisor, label in ((10_000_000, "crore"), (100_000, "lakh"),
                           (1000, "thousand"), (100, "hundred")):
        if value >= divisor:
            whole, remainder = divmod(value, divisor)
            words = f"{_number(whole)} {label}"
            return words if not remainder else f"{words} {_number(remainder)}"


def spoken_digits(value):
    if re.fullmatch(r"\+?[0-9]+(?:[- ][0-9]+)*", value) is None:
        raise ValueError("Expected digits, optionally grouped with spaces or hyphens")
    prefix = "plus " if value.startswith("+") else ""
    return prefix + " ".join(DIGITS[int(character)] for character in value if character.isdigit())


def spoken_date(iso_value):
    if ISO_DATE.fullmatch(iso_value) is None:
        raise ValueError("Expected a YYYY-MM-DD date")
    value = date.fromisoformat(iso_value)
    return f"{ORDINAL_DAYS[value.day - 1]} {MONTHS[value.month - 1]} {_number(value.year)}"


def spoken_inr(value):
    if re.fullmatch(AMOUNT, value) is None:
        raise ValueError("Expected an INR amount with at most two decimal places")
    integer, dot, fractional = value.lstrip("-").replace(",", "").partition(".")
    rupees, paise = int(integer), int(fractional.ljust(2, "0")) if dot else 0
    if rupees >= 10**12:
        raise ValueError("The caller amount exceeds one trillion rupees")
    words = f"{_number(rupees)} {'rupee' if rupees == 1 else 'rupees'}"
    if paise:
        words += f" and {_number(paise)} {'paisa' if paise == 1 else 'paise'}"
    return ("minus " if value.startswith("-") else "") + words


def normalize_caller_text(text):
    """Make explicit dates, INR and identifier cues unambiguous for synthesis."""
    normalized = " ".join(unicodedata.normalize("NFC", text).split())
    normalized = ISO_DATE.sub(lambda match: spoken_date(match[0]), normalized)
    normalized = RUPEES.sub(lambda match: spoken_inr(match["prefix"] or match["suffix"]), normalized)
    normalized = DIGIT_CUE.sub(
        lambda match: match[1] + (": " if ":" in match[2] else " ") + spoken_digits(match[3]),
        normalized,
    )
    return STANDALONE_MOBILE.sub(lambda match: spoken_digits(match[0]), normalized)
