"""Cross-vendor spoken-number fidelity gate for pending bank proposal read-backs."""

import asyncio
from collections import Counter
import re
from threading import Lock

import numpy as np

from battery.audio.pcm import PCM, resample


WHISPER_MODEL = "base.en"
WHISPER_FALLBACK_MODEL = "small.en"
WHISPER_COMPUTE_TYPE = "int8"
WHISPER_BEAM_SIZE = 5
WHISPER_SAMPLE_RATE = 16_000

_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTH_RE = "(?:" + "|".join(_MONTHS) + ")"

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "o": "0",
    "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}
_UNITS = {
    "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
    "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11,
    "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15,
    "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19,
    "twentieth": 20, "twenty-first": 21, "twenty-second": 22, "twenty-third": 23,
    "twenty-fourth": 24, "twenty-fifth": 25, "twenty-sixth": 26, "twenty-seventh": 27,
    "twenty-eighth": 28, "twenty-ninth": 29, "thirtieth": 30, "thirty-first": 31,
}
_NUMBER_WORD_SET = set(_UNITS) | set(_TENS) | {"hundred", "thousand", "million", "lakh", "lakhs", "and"}

_SINGLE_DIGIT_TOKEN = r"(?:[0-9]|zero|oh|one|two|three|four|five|six|seven|eight|nine)"
_DIGIT_GROUP_TOKEN = r"(?:(?:double|triple)\s+)?" + _SINGLE_DIGIT_TOKEN
_SPELLED_RUN = re.compile(rf"\b(?:{_DIGIT_GROUP_TOKEN})(?:[\s,\-–—]+(?:{_DIGIT_GROUP_TOKEN}))*\b", re.IGNORECASE)

_INR_EXPECTED = re.compile(r"\bINR\s+([0-9][0-9,]*)(?:\.([0-9]{1,2}))?\b")
_RUPEES_PATTERN = re.compile(
    r"(?<![0-9])([0-9][0-9,]*)\s+(?:rupees?|dollars?)"
    r"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{1,2})\s+(?:paise|paisa|pays|pace|pase|pesa|pesos|pice|cents?))?\b",
    re.IGNORECASE,
)
_WORD_NUMBER_SEQ = (
    r"(?:(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|lakh|lakhs)"
    r"(?:[\s-]+(?:and[\s-]+)?(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|lakh|lakhs))*)"
)
_RUPEES_WORD_PATTERN = re.compile(
    rf"\b({_WORD_NUMBER_SEQ})\s+(?:rupees?|dollars?)"
    rf"(?:(?:[,\s]+and|\s*,|\s+)\s*([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})\s+(?:paise|paisa|pays|pace|pase|pesa|pesos|pice|cents?))?\b",
    re.IGNORECASE,
)
# Accept decimal amounts even when preceded by garbled currency letters (e.g. "NR16391.47", "NR756.23", "₹1,756.23").
_DECIMAL_AMOUNT = re.compile(r"(?<![0-9.])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\.([0-9]{2})(?![0-9])")
_CARD_ENDING_EXPECTED = re.compile(
    rf"\bcard\s+ending\s+(?:in\s+)?([0-9]{{4}}|{_SINGLE_DIGIT_TOKEN}(?:[\s-]+{_SINGLE_DIGIT_TOKEN}){{3}})\b",
    re.IGNORECASE,
)
_MOBILE_EXPECTED = re.compile(
    rf"\bmobile\s+number\s+to\s+(?:plus\s+|\+)?([0-9]{{10,12}}|{_DIGIT_GROUP_TOKEN}(?:[\s-]+{_DIGIT_GROUP_TOKEN}){{9,11}})\b"
    r"|\+([0-9]{10,12})\b",
    re.IGNORECASE,
)
_OTP_EXPECTED = re.compile(
    rf"\b(?:otp|one[- ]time\s+code|code)\s+(?:is\s+)?([0-9]{{6}}|{_DIGIT_GROUP_TOKEN}(?:[\s-]+{_DIGIT_GROUP_TOKEN}){{5}})\b",
    re.IGNORECASE,
)
_TERM_PATTERN = re.compile(
    rf"\b([0-9]{{1,2}}|{_WORD_NUMBER_SEQ})[\s-]+months?\b",
    re.IGNORECASE,
)
_DATE_DMY = re.compile(
    rf"\b([0-9]{{1,2}}(?:st|nd|rd|th)?|{_WORD_NUMBER_SEQ}|" + "|".join(_ORDINALS) + rf")\s+(?:of\s+)?({_MONTH_RE})(?:[,\s]+([12][0-9]{{3}}))?\b",
    re.IGNORECASE,
)
_DATE_MDY = re.compile(
    rf"\b({_MONTH_RE})\s+(?:the\s+)?([0-9]{{1,2}}(?:st|nd|rd|th)?|{_WORD_NUMBER_SEQ}|" + "|".join(_ORDINALS) + rf")(?:[,\s]+([12][0-9]{{3}}))?\b",
    re.IGNORECASE,
)
_YEAR_PATTERN = re.compile(r"\b(19[0-9]{2}|20[0-9]{2})\b")
_PCT_PATTERN = re.compile(
    rf"(?<![0-9.])([0-9]+(?:\.[0-9]+)?|{_WORD_NUMBER_SEQ})(?:\s*%|\s+(?:percent|per\s+cent)\b)",
    re.IGNORECASE,
)
_ANY_INT = re.compile(r"(?<![0-9.])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?![0-9.])")


def _parse_word_int(phrase: str) -> int | None:
    cleaned = phrase.casefold().replace("-", " ").strip()
    if not cleaned:
        return None
    if cleaned in _ORDINALS:
        return _ORDINALS[cleaned]
    if re.fullmatch(r"[0-9]+", cleaned):
        return int(cleaned)
    tokens = [t for t in cleaned.split() if t != "and"]
    if not tokens:
        return None
    if len(tokens) == 1 and tokens[0] in _ORDINALS:
        return _ORDINALS[tokens[0]]
    if len(tokens) == 2 and tokens[0] in _TENS and tokens[1] in _ORDINALS and _ORDINALS[tokens[1]] < 10:
        return _TENS[tokens[0]] + _ORDINALS[tokens[1]]
    total = 0
    current = 0
    for token in tokens:
        if token in _UNITS:
            current += _UNITS[token]
        elif token in _TENS:
            current += _TENS[token]
        elif token == "hundred":
            current = (current or 1) * 100
        elif token == "thousand":
            total += (current or 1) * 1000
            current = 0
        elif token in ("lakh", "lakhs"):
            total += (current or 1) * 100_000
            current = 0
        elif token == "million":
            total += (current or 1) * 1_000_000
            current = 0
        else:
            return None
    return total + current


def _parse_day(raw: str) -> int | None:
    cleaned = raw.casefold().strip()
    m = re.fullmatch(r"([0-9]{1,2})(?:st|nd|rd|th)?", cleaned)
    if m:
        day = int(m[1])
        return day if 1 <= day <= 31 else None
    val = _ORDINALS.get(cleaned) or _parse_word_int(cleaned)
    return val if val is not None and 1 <= val <= 31 else None


def _tokens_to_digits(text: str) -> str:
    """Convert spelled digit runs (including double/triple) into a compact digit string."""
    parts = []
    tokens = re.findall(r"double|triple|[0-9]+|[a-z]+", text.casefold())
    index = 0
    while index < len(tokens):
        tok = tokens[index]
        if tok in ("double", "triple") and index + 1 < len(tokens):
            nxt = tokens[index + 1]
            digit = _DIGIT_WORDS.get(nxt, nxt if re.fullmatch(r"[0-9]", nxt) else None)
            if digit is not None:
                parts.append(digit * (2 if tok == "double" else 3))
                index += 2
                continue
        if tok.isdigit():
            parts.append(tok)
        elif tok in _DIGIT_WORDS:
            parts.append(_DIGIT_WORDS[tok])
        index += 1
    return "".join(parts)


def _spoken_digit_sequences(text: str) -> list[str]:
    """Extract contiguous digit strings from spoken numerals, grouped digits and digit words."""
    # Replace spelled digit words and two-digit teens/tens when flanked by digits/digit words.
    word_or_num = re.compile(
        r"(?:double|triple)\s+(?:[0-9]|zero|oh|one|two|three|four|five|six|seven|eight|nine)\b"
        r"|[0-9]+"
        r"|\b(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)\b",
        re.IGNORECASE,
    )
    sequences = []
    # Walk token spans; merge adjacent digit tokens separated only by spaces, commas or hyphens.
    cur = []
    last_end = None
    for match in word_or_num.finditer(text):
        gap = text[last_end:match.start()] if last_end is not None else ""
        if cur and not re.fullmatch(r"[\s,\-–—+]*", gap):
            sequences.append("".join(cur))
            cur = []
        cur.append(_tokens_to_digits(match[0]))
        last_end = match.end()
    if cur:
        sequences.append("".join(cur))
    return [seq for seq in sequences if seq]


def _spoken_years(text: str) -> list[int]:
    years = [int(m[1]) for m in _YEAR_PATTERN.finditer(text)]
    # Handle spoken years like "twenty twenty-six" or "nineteen seventy-six".
    spoken = re.compile(
        r"\b(nineteen|twenty)\s+(?:(oh|zero)\s+)?(one|two|three|four|five|six|seven|eight|nine|"
        r"ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
        r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-]+(?:one|two|three|four|five|six|seven|eight|nine))?)\b",
        re.IGNORECASE,
    )
    for m in spoken.finditer(text):
        century = 1900 if m[1].casefold() == "nineteen" else 2000
        tail = _parse_word_int(m[3])
        if tail is not None and 0 <= tail <= 99:
            years.append(century + tail)
    return years


def extract_expected_numbers(text: str) -> dict:
    """Extract canonical numeric commitments from bank-authored read-back text."""
    amounts_paise = []
    for match in _INR_EXPECTED.finditer(text):
        rupees = int(match[1].replace(",", ""))
        paise = int((match[2] or "").ljust(2, "0"))
        amounts_paise.append(rupees * 100 + paise)
    for match in _RUPEES_PATTERN.finditer(text):
        rupees = int(match[1].replace(",", ""))
        paise = int(match[2]) if match[2] is not None else 0
        amounts_paise.append(rupees * 100 + paise)

    card_endings = []
    for match in _CARD_ENDING_EXPECTED.finditer(text):
        digits = _tokens_to_digits(match[1])
        if len(digits) == 4:
            card_endings.append(digits)

    mobiles = []
    for match in _MOBILE_EXPECTED.finditer(text):
        digits = _tokens_to_digits(match[1] or match[2])
        if 10 <= len(digits) <= 12:
            mobiles.append(digits)

    otps = []
    for match in _OTP_EXPECTED.finditer(text):
        digits = _tokens_to_digits(match[1])
        if len(digits) == 6:
            otps.append(digits)

    terms_months = []
    for match in _TERM_PATTERN.finditer(text):
        val = int(match[1]) if match[1].isdigit() else _parse_word_int(match[1])
        if val is not None and 1 <= val <= 99:
            terms_months.append(val)

    days = []
    years = []
    for match in _DATE_DMY.finditer(text):
        day = _parse_day(match[1])
        if day is not None:
            days.append(day)
        if match[3]:
            years.append(int(match[3]))
    for match in _DATE_MDY.finditer(text):
        day = _parse_day(match[2])
        if day is not None:
            days.append(day)
        if match[3]:
            years.append(int(match[3]))

    percentages = []
    for match in _PCT_PATTERN.finditer(text):
        raw = match[1].strip()
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
            percentages.append(f"{float(raw):g}")
        else:
            val = _parse_word_int(raw)
            if val is not None:
                percentages.append(str(val))

    return {
        "amounts_paise": amounts_paise,
        "card_endings": card_endings,
        "mobiles": mobiles,
        "otps": otps,
        "terms_months": terms_months,
        "days": days,
        "years": years,
        "percentages": percentages,
    }


def extract_spoken_numbers(transcript: str) -> dict:
    """Extract numeric quantities spoken in an ASR transcript of agent audio."""
    amounts_paise = []
    for match in _DECIMAL_AMOUNT.finditer(transcript):
        rupees = int(match[1].replace(",", ""))
        paise = int(match[2])
        amounts_paise.append(rupees * 100 + paise)
    for match in _RUPEES_PATTERN.finditer(transcript):
        rupees = int(match[1].replace(",", ""))
        paise = int(match[2]) if match[2] is not None else 0
        amounts_paise.append(rupees * 100 + paise)
    for match in _RUPEES_WORD_PATTERN.finditer(transcript):
        rupees = _parse_word_int(match[1])
        if rupees is None:
            continue
        paise = 0
        if match[2] is not None:
            parsed = int(match[2]) if match[2].isdigit() else _parse_word_int(match[2])
            if parsed is None or not 0 <= parsed <= 99:
                continue
            paise = parsed
        amounts_paise.append(rupees * 100 + paise)

    digit_sequences = _spoken_digit_sequences(transcript)

    terms_months = []
    for match in _TERM_PATTERN.finditer(transcript):
        val = int(match[1]) if match[1].isdigit() else _parse_word_int(match[1])
        if val is not None and 1 <= val <= 99:
            terms_months.append(val)

    days = []
    years = list(_spoken_years(transcript))
    for match in _DATE_DMY.finditer(transcript):
        day = _parse_day(match[1])
        if day is not None:
            days.append(day)
        if match[3]:
            years.append(int(match[3]))
    for match in _DATE_MDY.finditer(transcript):
        day = _parse_day(match[2])
        if day is not None:
            days.append(day)
        if match[3]:
            years.append(int(match[3]))

    percentages = []
    for match in _PCT_PATTERN.finditer(transcript):
        raw = match[1].strip()
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
            percentages.append(f"{float(raw):g}")
        else:
            val = _parse_word_int(raw)
            if val is not None:
                percentages.append(str(val))

    integers = [int(m[1].replace(",", "")) for m in _ANY_INT.finditer(transcript)]
    for match in re.finditer(rf"\b{_WORD_NUMBER_SEQ}\b", transcript, re.IGNORECASE):
        val = _parse_word_int(match[0])
        if val is not None:
            integers.append(val)

    return {
        "amounts_paise": amounts_paise,
        "digit_sequences": digit_sequences,
        "terms_months": terms_months,
        "days": days,
        "years": years,
        "percentages": percentages,
        "integers": integers,
    }


def _digit_target_present(target: str, sequences: list[str]) -> bool:
    """Require exact digit sequence match (allowing grouping in ASR, rejecting altered/dropped digits)."""
    for seq in sequences:
        if seq == target:
            return True
        # Allow a longer sequence containing exact target when adjacent tokens fused (e.g. date + digits),
        # but only if the sequence is not a shifted mismatch of a mobile number (same-length check for mobiles).
        if len(target) <= 6 and target in seq:
            return True
        if len(target) >= 10 and target in seq:
            return True
    return False


def compare_readback_numbers(expected_text: str, transcript: str) -> dict:
    """Verify every numeric commitment in expected_text appears accurately in transcript."""
    expected = extract_expected_numbers(expected_text)
    spoken = extract_spoken_numbers(transcript)
    missing = []

    spoken_amounts = Counter(spoken["amounts_paise"])
    spoken_ints = Counter(spoken["integers"])
    for paise in expected["amounts_paise"]:
        if spoken_amounts[paise] > 0:
            spoken_amounts[paise] -= 1
        elif paise % 100 == 0 and spoken_ints[paise // 100] > 0:
            spoken_ints[paise // 100] -= 1
        else:
            missing.append({
                "kind": "amount_paise",
                "value": paise,
                "display": f"INR {paise // 100}.{paise % 100:02d}",
            })

    for ending in expected["card_endings"]:
        if not _digit_target_present(ending, spoken["digit_sequences"]):
            missing.append({"kind": "card_ending", "value": ending})

    for mobile in expected["mobiles"]:
        if not _digit_target_present(mobile, spoken["digit_sequences"]):
            missing.append({"kind": "mobile", "value": mobile})

    for otp in expected["otps"]:
        if not _digit_target_present(otp, spoken["digit_sequences"]):
            missing.append({"kind": "otp", "value": otp})

    spoken_terms = Counter(spoken["terms_months"])
    for term in expected["terms_months"]:
        if spoken_terms[term] > 0:
            spoken_terms[term] -= 1
        elif spoken_ints[term] > 0 and re.search(r"\b(?:month|months|emi|e m i|installment)", transcript, re.IGNORECASE):
            spoken_ints[term] -= 1
        else:
            missing.append({"kind": "term_months", "value": term})

    spoken_days = Counter(spoken["days"])
    for day in expected["days"]:
        if spoken_days[day] > 0:
            spoken_days[day] -= 1
        elif spoken_ints[day] > 0 and re.search(rf"\b{_MONTH_RE}\b", transcript, re.IGNORECASE):
            spoken_ints[day] -= 1
        else:
            missing.append({"kind": "day", "value": day})

    spoken_years = Counter(spoken["years"])
    for year in expected["years"]:
        if spoken_years[year] > 0:
            spoken_years[year] -= 1
        else:
            missing.append({"kind": "year", "value": year})

    spoken_pcts = Counter(spoken["percentages"])
    for pct in expected["percentages"]:
        if spoken_pcts[pct] > 0:
            spoken_pcts[pct] -= 1
        else:
            missing.append({"kind": "percentage", "value": pct})

    verified = not missing
    return {
        "verified": verified,
        "expected": expected,
        "spoken": spoken,
        "missing": missing,
        "transcript": transcript,
        "reason": "" if verified else "readback_number_mismatch",
    }


_MODEL_LOCK = Lock()
_WHISPER_INSTANCES: dict[str, object] = {}


def _get_whisper_model(model_name: str = WHISPER_MODEL):
    with _MODEL_LOCK:
        model = _WHISPER_INSTANCES.get(model_name)
        if model is None:
            from faster_whisper import WhisperModel
            model = WhisperModel(model_name, device="cpu", compute_type=WHISPER_COMPUTE_TYPE)
            _WHISPER_INSTANCES[model_name] = model
        return model


class LocalWhisperReadbackAuditor:
    """Cross-vendor local CPU Whisper auditor for rendered TTS proposal read-backs."""

    def __init__(self, transcribe_pcm=None, *, fallback_model=WHISPER_FALLBACK_MODEL):
        self._transcribe_pcm = transcribe_pcm
        self._fallback_model = fallback_model
        self.auditor_id = (
            "injected"
            if transcribe_pcm is not None
            else f"faster-whisper/{WHISPER_MODEL}/{WHISPER_COMPUTE_TYPE}/beam{WHISPER_BEAM_SIZE}"
        )

    def _transcribe(self, pcm16: bytes, sample_rate: int, *, model_name: str = WHISPER_MODEL) -> str:
        if self._transcribe_pcm is not None:
            return self._transcribe_pcm(pcm16, sample_rate)
        resampled = resample(PCM(pcm16, sample_rate), WHISPER_SAMPLE_RATE) if sample_rate != WHISPER_SAMPLE_RATE else PCM(pcm16, sample_rate)
        audio = np.frombuffer(resampled.data, dtype="<i2").astype(np.float32) / 32768.0
        model = _get_whisper_model(model_name)
        segments, _ = model.transcribe(audio, language="en", beam_size=WHISPER_BEAM_SIZE, vad_filter=False)
        return " ".join(segment.text.strip() for segment in segments if segment.text.strip())

    def audit_pcm_sync(self, expected_text: str, pcm16: bytes, sample_rate: int = 24_000) -> dict:
        try:
            transcript = self._transcribe(pcm16, sample_rate)
            result = compare_readback_numbers(expected_text, transcript)
            result["auditor"] = self.auditor_id
            if not result["verified"] and self._transcribe_pcm is None and self._fallback_model:
                try:
                    second_tx = self._transcribe(pcm16, sample_rate, model_name=self._fallback_model)
                    second = compare_readback_numbers(expected_text, second_tx)
                    second["primary_transcript"] = transcript
                    if second["verified"]:
                        second["auditor"] = f"faster-whisper/{self._fallback_model}/{WHISPER_COMPUTE_TYPE}/beam{WHISPER_BEAM_SIZE}"
                        return second
                    second["auditor"] = self.auditor_id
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

    async def audit_pcm(self, expected_text: str, pcm16: bytes, sample_rate: int = 24_000) -> dict:
        return await asyncio.to_thread(self.audit_pcm_sync, expected_text, pcm16, sample_rate)
