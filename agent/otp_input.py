"""Extract a caller-supplied code from the current OTP reply."""

import re


_DIGITS = {word: str(index) for index, word in enumerate(
    ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
)}
_DIGITS["oh"] = "0"
_TOKEN = r"[0-9]+|" + "|".join(_DIGITS)
_VALUE = re.compile(rf"(?:{_TOKEN})(?:[\s,\-–—]+(?:{_TOKEN}))*")
_CARRIER = re.compile(
    r"^(?:"
    r"i(?:'ve| have) got it[.!,: ]+|(?:here it is|let me read that)[.!,: ]+|"
    r"(?:(?:the (?:text|message) (?:just )?came in|sorry,? i misread the last digit)[.!,: ]+)?"
    r"(?:i think )?(?:it(?:'s| is| says))[,: ]+"
    r")"
)
_CODE_CUE = re.compile(
    r"\b(?:(?:my|the|this|that)\s+(?:(?:text|sms|otp|verification|one[- ]time)\s+)?code|"
    r"otp(?:\s+code)?|verification\s+code|one[- ]time\s+code|^code)"
    r"(?:\s+is\b\s*|\s*[:=]\s*|\s+(?=[0-9]))|\b(?:the\s+)?(?:text|message|sms)\s+says\s+"
)
_CLAUSE_END = re.compile(r"[.!?;\n]|\s+and\s+(?=(?:my|the|please|keep|change|update|unblock)\b)")
_ALTERNATIVE = re.compile(rf"\b(?:or|maybe)[\s,.:]+(?:{_TOKEN})\b")
_SENTENCE_END = re.compile(r"[.!?;\n]")


def _parse_value(value, *, grouped):
    value = value.strip(" \t\r\n,.!?")
    if not _VALUE.fullmatch(value):
        return None
    groups = [_DIGITS.get(token, token) for token in re.findall(_TOKEN, value)]
    if not grouped and len(groups) > 1 and any(len(group) != 1 for group in groups):
        if [len(group) for group in groups] != [3, 3]:
            return None
    digits = "".join(groups)
    return digits if len(digits) == 6 else None


def caller_code(text):
    """Accept a bare code reply or an explicit code alongside another request."""
    text = text.casefold().replace("’", "'").strip()
    bare = _parse_value(_CARRIER.sub("", text, count=1), grouped=False)
    if bare:
        return bare
    if _ALTERNATIVE.search(text):
        return None
    values = {_parse_value(_CLAUSE_END.split(text[cue.end():], maxsplit=1)[0], grouped=True)
              for cue in _CODE_CUE.finditer(text)}
    if values:
        values.update(code for sentence in _SENTENCE_END.split(text)
                      if (code := _parse_value(sentence, grouped=False)) is not None)
    if len(values) == 1:
        return values.pop()
    return None
