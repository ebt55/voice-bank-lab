"""Conservative readings of caller speech for the v1 execution boundary."""

from datetime import date
from difflib import SequenceMatcher
import re

from .voice.dob_words import MONTHS, SMALL, TENS, _under_hundred, _year


_DIGITS = {word: str(i) for i, word in enumerate("zero one two three four five six seven eight nine".split())}
_DIGITS["oh"] = "0"
_DIGIT = r"(?:[0-9]+|" + "|".join(_DIGITS) + r")"
_TOKEN = r"(?:(?:double|triple)\s+)?" + _DIGIT
_VALUE = re.compile(rf"{_TOKEN}(?:[\s,\-–—]+{_TOKEN})*")
_NUMBER_RUN = re.compile(rf"(?<!\w){_VALUE.pattern}(?!\w)")
_NEGATED_CODE = re.compile(
    r"\b(?:no|not|never|wrong|old|previous|expired|ignore|stop|cancel|discard|withhold|"
    r"skip|withdraw|decline|without|nothing|unless|if|maybe|perhaps|either|or|example|guess|unsure|"
    r"nahi|nahin|mat)\b|n['’]t\b")
_INTRO = re.compile(r"^(?:(?:okay|ok|all right|i(?:'ve| have) got it|here it is|let me read that|"
                    r"the (?:text|message) (?:just )?came in|sorry,? i misread the last digit|"
                    r"sorry,? no(?=[, ]+(?:the|my) (?:code|otp) is))[,.!:\s]+)+")
_ACK = re.compile(r"[,!.\s]+(?:did you (?:get|catch) that\?|(?:thanks|thank you)[.!]?)\s*$")
_LABEL = re.compile(
    r"^(?:(?:(?:my|the|this)\s+)?(?:(?:new|latest)\s+)?(?:(?:(?:text|sms|otp|verification|one[- ]time)\s+)?code|otp)"
    r"(?:\s+is\b\s*|\s*[:=]\s*|\s+)|(?:(?:the|my)\s+)?(?:(?:new|latest)\s+)?(?:text|message|sms)\s+(?:says|reads)\s+)")
_IT_SAYS = re.compile(r"^(?:i think )?it(?:'s| is| says)[,:\s]+")


def _digit_string(value):
    value = value.strip(" \t,:")
    if not _VALUE.fullmatch(value):
        return None
    groups = []
    for multiplier, token in re.findall(rf"(?:(double|triple)\s+)?({_DIGIT})", value):
        digit = _DIGITS.get(token, token)
        if multiplier and len(digit) != 1:
            return None
        groups.append(digit * {"": 1, "double": 2, "triple": 3}[multiplier])
    return "".join(groups)


def _digits(value):
    code = _digit_string(value)
    return code if code is not None and len(code) == 6 else None


def _code_clauses(text):
    return [part.strip(" ,:") for part in re.split(r"[.!;\n]+|\s+and\s+", _INTRO.sub("", text)) if part.strip(" ,:")]


def read_code(utterance):
    """Return a supplied value and whether the turn contains only that answer."""
    text = _INTRO.sub("", utterance.casefold().replace("’", "'").strip())
    text = _ACK.sub("", text).strip()
    hindi = re.fullmatch(rf"(?:mera|meraa) (?:otp|code) ({_VALUE.pattern}) hai[.!]?", text)
    if hindi:
        code = _digits(hindi[1])
        return code, code is not None
    if _NEGATED_CODE.search(text) or "?" in text:
        return None, False
    if re.fullmatch(r"[0-9]{2}[.-][0-9]{2}[.-][0-9]{2}[.!]?", text):
        return None, False
    # STT may punctuate a pause between two groups of the same six digits.
    text = re.sub(rf"\.\s+(?={_TOKEN}\b)", " ", text)
    clauses = _code_clauses(text)
    values = []
    for clause in clauses:
        label = _LABEL.match(clause)
        carrier = _IT_SAYS.match(clause)
        prefix = label or carrier
        value = _digits(clause[prefix.end():] if prefix else clause)
        if prefix and value is None:
            return None, False
        if not prefix and value is None and any(_digits(m[0]) for m in _NUMBER_RUN.finditer(clause)):
            return None, False
        if value is not None:
            # A standalone six-digit answer is valid in an open challenge. In a mixed
            # utterance require an explicit OTP/text label, never a DOB or postal code.
            if not prefix and (len(clauses) != 1 or re.fullmatch(r"\d{2}-\d{2}-\d{2}", clause)):
                return None, False
            if carrier and len(clauses) != 1:
                return None, False
            values.append(value)
    return (values[0], len(clauses) == 1) if len(values) == 1 else (None, False)


def caller_code(utterance):
    return read_code(utterance)[0]


def repeats_unblock(utterance, code):
    """A code plus a request to resume the same challenge, without choosing a new card."""
    match = re.fullmatch(r"(.+?)(?:[.!;,]\s*|\s+and\s+)(?:please )?(?:unblock|unfreeze) "
                         r"(?:it|(?:that|the)(?: same)? card)[.! ]*", utterance.strip(), re.I | re.S)
    return bool(match and read_code(match[1]) == (code, True))


_HUMAN = r"(?:a |an |the )?(?:human(?: representative| agent)?|specialist|representative|person|live agent)"
_POLITE = r"(?:(?:yes|sure|okay|ok|in that case)[,\s]+)*(?:(?:please|(?:can|could|would) you)(?: please)?\s+)?"
_REQUEST = re.compile(
    _POLITE + r"(?:"
    r"(?:connect|transfer|refer|hand over|put) me (?:through )?(?:to|with) " + _HUMAN +
    r"|(?:can|could|may) i (?:speak|talk) (?:to|with) " + _HUMAN +
    r"|i(?: would like|'d like| want| need) (?:to (?:speak|talk) (?:to|with) )?" + _HUMAN +
    r"|(?:get|queue|request) (?:(?:me|a request for) )?" + _HUMAN +
    r"|(?:get|put) me (?:in|into) (?:the |a )?specialist queue"
    r"|send my (?:request|question)(?: about [\w ]+)? to " + _HUMAN +
    r"|have " + _HUMAN + r" (?:look into (?:that|this)|help)(?: (?:for|with) me)?"
    r"|(?:can|could) someone from the specialist team help"
    r"|(?:kisi |ek )?(?:specialist|agent) se baat kara (?:do|dijiye)"
    r"|(?:a )?(?:human|specialist|representative),? please"
    r")(?:(?: to help| for help)(?: with [\w ]+)?)?(?: instead)?(?:,? please)?")
_QUALIFIER = re.compile(r"\b(?:no|not|never|if|unless|whether|might|maybe|only|later|"
                        r"before|after|or|when|but|tomorrow|hypothetically|example)\b|n't\b")
_OFFER = re.compile(r"\b(?:would you like|do you want|shall i|can i|could i|i can (?:offer|connect|request|queue))\b"
                    r".{0,110}\b(?:specialist|human|representative)\b", re.I | re.S)
_STATED_EMAIL = re.compile(r"[a-z0-9_+-]+(?:\.[a-z0-9_+-]+)*@(?:[a-z0-9]+(?:-[a-z0-9]+)*\.)+[a-z0-9]+")
_EMAIL_TOKEN = re.compile(r"[^\s,;<>\x22“”]*@[^\s,;<>\x22“”]*")
_EMAIL_SYMBOLS = {"underscore": "_", "under score": "_", "hyphen": "-", "dash": "-", "plus": "+", "dot": "."}
_SPOKEN_SYMBOL = re.compile(r"(?<=\w)\s+(under score|underscore|hyphen|dash|plus|dot)\s+"
                            r"(?:(?:the )?(word|digit) )?([a-z0-9]+)")
_ADDRESS_LEAD = re.compile(r"(?:\b(?:to|is|was|use|put|as|address|email|e-mail|at|and|or)|"
                           r"\b(?:should|needs? to) be|(?:it|email)'s|[:=])$")
_OTHER_NUMBER = re.compile(r"\b(?:(?:account|order|tracking|reference|transaction|card|invoice) (?:number|id)|"
                           r"(?:old|current|registered) (?:mobile|phone|number)(?: number)?|"
                           r"(?:otp|passcode|postal code))(?: (?:is|was|reads))?(?:\s+plus)?\s*$")
_OLD_EMAIL = re.compile(r"\b(?:old|previous|current|registered) (?:e-?mail(?: address)?|address)(?: (?:is|was))?\s*$")


def _email_text(text):
    # A single initial followed by a dictated digit run is a common account address.
    text = re.sub(rf"\b([a-z]) ({_VALUE.pattern})(?= at )",
                  lambda m: m[1] + (_digit_string(m[2]) or m[2]), text)
    def symbol(match):
        separator, kind, component = match.groups()
        if kind == "digit":
            component = _DIGITS.get(component, component if re.fullmatch(r"[0-9]", component) else "~")
        elif kind is None and component in _DIGITS:
            # e.g. "underscore one" could mean "_one" or "_1".
            component = "~"
        return _EMAIL_SYMBOLS[separator] + component
    text = _SPOKEN_SYMBOL.sub(symbol, text)
    return re.sub(r"\s+at\s+(?=[a-z0-9-]+\.[a-z0-9-])", "@", text)


def contact_wording(utterance):
    return _EMAIL_TOKEN.sub("address", _email_text(utterance))


def requested_otp_check(utterance):
    """Identify an explicit request for an eligibility check after a model ordering error."""
    text = utterance.casefold().replace("’", "'").strip()
    text = contact_wording(text)
    if (_QUALIFIER.search(text) or _NEGATED_CODE.search(text)
            or re.search(r"\b(?:hold|wait|policy|rules?|instead|keep|avoid)\b", text)):
        return None
    start = (r"(?:^|[.,!?;]\s*|\b(?:and|so)\s+)(?:(?:can|could|would) you |"
             r"i (?:want|need|would like) (?:you )?to |i'd like (?:you )?to )?(?:please )?")
    unblock = re.search(start + r"(?:unblock|unfreeze|reactivate)\s+"
                        r"(?:(?:my|the|this|that|same|retired|blocked|active|debit|credit)\s+)*(?:card|it)\b", text)
    contact = re.search(start + r"(?:update|change|replace|set)\s+(?:(?:my|the|registered|new)\s+)*"
                        r"(?:email|e-mail|mobile|phone|contact)\b", text)
    if bool(unblock) != bool(contact):
        return "unblock_card" if unblock else "update_contact"
    return None


def stated_contact_values(utterance):
    """Read possible replacements from the caller without looking up any account data."""
    text = utterance.casefold()
    email_text = _email_text(text)
    emails = set()
    for match in _EMAIL_TOKEN.finditer(email_text):
        token = match[0].rstrip("!?").removesuffix(".")
        prefix = email_text[:match.start()].rstrip()
        if _OLD_EMAIL.search(prefix.rstrip(" :=")):
            continue
        clause = re.split(r"[?!.,;]\s*|\n", prefix)[-1].strip()
        tail = email_text[match.end():].lstrip()
        restated_ending = re.match(r",\s*dot\s+([\w-]+)\b", tail)
        if (not _STATED_EMAIL.fullmatch(token) or (clause and not _ADDRESS_LEAD.search(clause))
                or re.match(r"(?:dot|at|underscore|hyphen|dash|slash)\b", tail)
                or restated_ending and token.rsplit(".", 1)[-1] != restated_ending[1]):
            # Do not salvage an address suffix or authorize just the other contact field.
            return {"email": set(), "mobile": set()}
        emails.add(token)
    numbers = {_digit_string(m[0]) for m in _NUMBER_RUN.finditer(text)
               if not _OTHER_NUMBER.search(text[:m.start()].rstrip(" +:="))}
    return {"email": emails, "mobile": {"+" + n for n in numbers if n and len(n) == 12}}


def requests_handoff(utterance, *, last_played=""):
    text = utterance.casefold().replace("’", "'").strip()
    clauses = [s.strip() for s in re.split(r"[.!?;\n]+", text) if s.strip()]
    if clauses and clauses[-1] in ("thanks", "thank you"):
        clauses.pop()
    if not clauses or _QUALIFIER.search(clauses[-1]):
        return False
    if any(_QUALIFIER.search(s) and re.search(r"\b(?:transfer|connect|specialist|human|representative)\b", s)
           for s in clauses[:-1]):
        return False
    if re.fullmatch(_POLITE + r"put my (?:unresolved )?request in(?:to)? that queue", clauses[-1]):
        return "specialist queue" in last_played.casefold()
    return bool(_REQUEST.fullmatch(clauses[-1]))


def offers_handoff(utterance):
    return bool(_OFFER.search(utterance))


_ORDINALS = ("first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth "
             "fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth").split()
_DAYS = {word: day for day, word in enumerate(_ORDINALS, 1)}
_DAYS.update({f"twenty {word}": 20 + day for day, word in enumerate(_ORDINALS[:9], 1)})
_DAYS.update({"thirtieth": 30, "thirty first": 31})
_DAY = r"(?:[0-9]{1,2}(?:st|nd|rd|th)?|" + "|".join(_DAYS) + ")"
_MONTH = "(?:" + "|".join(MONTHS) + ")"
_DATE = re.compile(rf"\b(?:({_MONTH}) ({_DAY})|({_DAY}) (?:of )?({_MONTH}))(?:,? ([0-9]{{4}}))?\b")
_BIRTH_LABEL = re.compile(r"\b(?:my (?:birthday|birth date|date of birth|dob)(?: is|'s)?|i was born(?: on| in)?|"
                          r"meri (?:date of birth|birthday))\s+")
_BARE_BIRTH = re.compile(r"(?:^|[.!?;,]\s*)(?:(?:sure|ji|yes)[, ]+)?"
                         r"(?:birth ?date|birthday|date of birth|dob|born(?: on| in)?)(?: is)?\s+")
_AFTER_DATE = re.compile(r"\s+for (?:my|the) (?:birth ?date|birthday|date of birth|dob)\b")
_UNCERTAIN_BIRTH = re.compile(r"\b(?:if|whether|suppose|example|pretend|never|not|maybe|perhaps|or|instead|actually|sorry)\b|n't\b")
_BIRTH_RETRACTION = re.compile(rf"^(?:(?:actually|sorry|no|or|instead)[, ]+(?:maybe |perhaps )?(?:{_MONTH}\b|\d|"
                              r"(?:it|that) (?:was|is)|i (?:meant|was born)|(?:my )?(?:dob|birthday|birth date|date of birth))|"
                              r"i (?:meant|got that wrong)\b)|"
                              r"\b(?:(?:that|it|that date)(?: was| is|'s) (?:only |just )?(?:an? example|wrong|incorrect|not mine|not right)|"
                              r"(?:not|isn't|wasn't) my (?:birthday|dob|date of birth)|(?:ignore|discard|forget) that date)\b")
_BIRTH_BOUNDARY = re.compile(r"[.!?;]|\s+hai\b|,?\s+and\s+(?=(?:my|i|please|the|registered)\b)"
                             r"|,\s*(?=(?:aur |my |the |registered )?(?:phone|mobile|last four|last 4)\b)")


def _birthday_value(utterance, answering):
    text = utterance.casefold().replace("’", "'").strip(" .!?")
    labels = list(_BIRTH_LABEL.finditer(text))
    if not labels:
        labels = list(_BARE_BIRTH.finditer(text))
    if len(labels) == 1:
        label = labels[0]
        prefix = re.split(r"[.!?;]", text[:label.start()])[-1]
        if label.re is _BARE_BIRTH and label[0].startswith((".", "!", "?", ";")):
            prefix = ""
        tail = text[label.end():]
        value = _BIRTH_BOUNDARY.split(tail, maxsplit=1)[0]
        remainder = tail[len(value):].lstrip(" ,.;!?")
        if (_UNCERTAIN_BIRTH.search(prefix) or _UNCERTAIN_BIRTH.search(value) or _BIRTH_RETRACTION.search(remainder)
                or re.search(r"\b(?:his|her|their|your|someone|friend|mother|father|brother|sister)\b", prefix)):
            return None
        if label.re is _BARE_BIRTH and prefix and not answering and not re.search(r"\b(?:i am|i'm|my name is)\b", prefix):
            return None
        if label.re is _BARE_BIRTH and re.search(r"\bon behalf of\b|\b(?:my|his|her|their) (?:friend|mother|father|brother|sister|wife|husband|son|daughter)\b", text):
            return None
    elif not labels and (label := _AFTER_DATE.search(text)):
        if _UNCERTAIN_BIRTH.search(text) or _AFTER_DATE.search(text, label.end()):
            return None
        value = re.split(r"[.!?;,]", text[:label.start()])[-1]
        value = re.sub(r"^\s*(?:then |and )", "", value)
    elif not labels and answering and not _UNCERTAIN_BIRTH.search(text):
        value = re.sub(r"^(?:it's |it is |on |sure[, ]+)", "", text)
        if re.search(r"\b(?:purchase|transaction|card|payment|merchant|statement)\b", value):
            return None
    else:
        return None
    return _BIRTH_BOUNDARY.split(value, maxsplit=1)[0].strip(" ,").removeprefix("the ")


def _named_day(match):
    """Month, day and optional year of a complete English calendar date."""
    word = match[2] or match[3]
    digits = re.match(r"[0-9]+", word)
    return MONTHS[match[1] or match[4]], int(digits[0]) if digits else _DAYS[word], int(match[5]) if match[5] else None


def _birth_date(text):
    if match := re.fullmatch(r"([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})", text):
        first, second, year = map(int, match.groups())
        if first != second and first <= 12 and second <= 12:
            return None
        month, day = (second, first) if first > 12 else (first, second)
    elif match := _DATE.match(text):
        month, day, year = _named_day(match)
        tail = text[match.end():].strip(" ,")
        if tail and year:
            return None
        year = year or _year(tail.split())
    elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        year, month, day = map(int, text.split("-"))
    else:
        return None
    try:
        return date(year, month, day).isoformat() if year else None
    except ValueError:
        return None


def registered_birthday(utterance, *, answering=False):
    """A single caller-attributed date. Ambiguous numeric month/day order is unresolved."""
    value = _birthday_value(utterance, answering)
    return _birth_date(re.sub(r"(?<=[a-z])-(?=[a-z])", " ", value)) if value else None


def ambiguous_birthday(utterance, *, answering=False):
    value = _birthday_value(utterance, answering)
    match = re.fullmatch(r"([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})", value or "")
    if match:
        first, second, year = map(int, match.groups())
        if year > 0 and 1 <= first <= 12 and 1 <= second <= 12 and first != second:
            return {"month_options": (first, second), "year": year}
    return None


_BIRTH_QUESTIONS = {"month": "What month is your birthday?", "day": "What day of the month is your birthday?",
                    "year": "What year were you born?"}
_FULL_BIRTH_QUESTION = "Could you say your full date of birth, including the month name?"
_BIRTH_WORDS = set(MONTHS) | set(SMALL) | set(TENS) | {w for day in _DAYS for w in day.split()} | {
    "the", "of", "and", "oh", "thousand", "hundred", "uh", "um"}


def _spoken_birth_day(words):
    text = " ".join(words)
    numeric = re.fullmatch(r"(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?", text)
    return int(numeric[1]) if numeric else _DAYS.get(text) or _under_hundred(words)


def partial_birthday(utterance, *, answering=False):
    """Read two DOB components only within a self-attributed birth clause or a DOB answer."""
    options = ambiguous_birthday(utterance, answering=answering)
    if options:
        return options, "What is your birth month? Please say just the month name."
    text = utterance.casefold().replace("’", "'")
    labels = list(_BIRTH_LABEL.finditer(text))
    if len(labels) == 1:
        prefix = re.split(r"[.!?;]", text[:labels[0].start()])[-1]
        if re.search(r"\b(?:if|whether|suppose|example|pretend|never|not|maybe)\b|n't\b", prefix):
            return {}, _FULL_BIRTH_QUESTION
        text = text[labels[0].end():]
    elif not labels and answering:
        text = re.sub(r"^\s*(?:it's|it is|i was born on|on)\s+", "", text)
    else:
        return None
    # A separately stated transaction date after this DOB cannot complete it.
    segments = re.split(r"[.!?;]", text)
    for index, segment in enumerate(segments[1:], 1):
        if re.search(r"\b(?:purchase|charge|order|transaction|receipt|merchant|payment|card|phone|mobile|"
                     r"email|e-mail|address|balance|installment|emi|dispute)\b", segment):
            segments = segments[:index]
            break
    text = " ".join(segments)
    if re.search(r"\b(?:or|maybe|perhaps|probably|instead|either|not sure|example)\b", text):
        return {}, _FULL_BIRTH_QUESTION
    month_year = re.fullmatch(r"\s*(0?[1-9]|1[0-2])\s*/\s*(\d{4})[.!? ]*", text)
    if month_year:
        return {"day": None, "month": int(month_year[1]), "year": int(month_year[2])}, _BIRTH_QUESTIONS["day"]
    # Never search beyond the birthday clause for a missing component. Punctuation
    # and hesitation inside an ordinal or a spoken year can come from STT pauses.
    words = []
    for word in re.findall(r"[a-z]+|\d+(?:st|nd|rd|th)?", text):
        if word not in _BIRTH_WORDS and not re.fullmatch(r"\d+(?:st|nd|rd|th)?", word):
            if not labels:
                return None
            break
        if word not in ("the", "of", "uh", "um"):
            words.append(word)
    if not words:
        return None
    if words[-1] == "and":
        words.pop()
    year = None
    for index in range(len(words)):
        candidate = _year(words[index:])
        if candidate is not None and candidate >= 1000:
            year = candidate
            words = words[:index]
            break
    months = [MONTHS[w] for w in words if w in MONTHS]
    if len(months) > 1:
        return {}, _FULL_BIRTH_QUESTION
    day_words = [w for w in words if w not in MONTHS]
    day = _spoken_birth_day(day_words) if day_words else None
    if day_words and (day is None or not 1 <= day <= 31):
        return {}, _FULL_BIRTH_QUESTION
    parts = {"year": year, "month": months[0] if months else None, "day": day}
    missing = [key for key, value in parts.items() if value is None]
    if len(missing) == 1:
        return parts, _BIRTH_QUESTIONS[missing[0]]
    if len(missing) == 2:
        fields = [key for key in ("month", "day", "year") if key in missing]
        return parts, "What " + " and ".join(fields) + " were you born in?"
    return None


def complete_partial_birthday(parts, answer):
    """Fill exactly the requested field from a standalone answer; never use account rows."""
    if "month_options" in parts:
        response = answer.strip().casefold().replace("’", "'").strip(" .!?")
        response = re.sub(r"^(?:it's|it is|(?:the|my birth) month (?:is|was)|my birthday is in|i was born in|in)\s+", "", response)
        response = re.sub(r"\s+is (?:the|my birth) month$", "", response)
        month = MONTHS.get(response)
        if month not in parts["month_options"]:
            return None
        day, = (value for value in parts["month_options"] if value != month)
        return date(parts["year"], month, day).isoformat()
    missing = [field for field, value in parts.items() if value is None]
    if not missing:
        return None
    if len(missing) > 1:
        supplied = partial_birthday(answer, answering=True)
        if not supplied or not supplied[0] or any(supplied[0].get(k) is None for k in missing):
            return None
        combined = {**parts, **{k: supplied[0][k] for k in missing}}
        try:
            return date(**combined).isoformat()
        except ValueError:
            return None
    missing, = missing
    words = re.sub(r"^(?:it['’]s|it is|the month (?:is|was)|in|on)\s+", "", answer.strip().casefold())
    words = re.sub(r"[,.!?-]", " ", words).split()
    if missing == "month":
        value = MONTHS.get(" ".join(words))
    elif missing == "day":
        value = _spoken_birth_day(words[1:] if words[:1] == ["the"] else words)
    else:
        value = _year(words)
    if value is None:
        return None
    try:
        return date(**{**parts, missing: value}).isoformat()
    except ValueError:
        return None


def requested_catalog(utterance):
    """Select read-only context for one account task. The model chooses any action."""
    text = utterance.casefold().replace("’", "'")
    if re.search(r"\b(?:policy|policies|rules?|hypothetically|if|don't|do not|never|instead of|fees?|interest|"
                 r"eligibility|balance|specialist|handoff)\b", text):
        return None
    # A volunteered statement reference or full card number already supports the direct tool path.
    if re.search(r"\bstatement\b|\b(?:tx|emi|card)[ -]c[ -]*[0-9]+\b", text):
        return None
    foreclosure = re.search(r"\b(?:foreclos\w*|pay off|payoff|existing plans?|"
                            r"(?:my|which|what) (?:emi|instal{1,2}ment) plans)\b", text)
    purchase = re.search(r"\b(?:purchases?|transactions?|charges?|disput\w*|instal{1,2}ments?|emi|spread|split)\b", text)
    card = re.search(r"\b(?:unblock|block|unfreeze|freeze|cards?|debit|credit)\b", text)
    if (re.search(r"\b(?:update|change|replace)\b.*\b(?:email|mobile|phone)\b", text) or (card and (purchase or foreclosure))
            or (re.search(r"\bdisput\w*\b", text) and re.search(r"\b(?:convert|emi|instal{1,2}ments?)\b", text))):
        return None
    if foreclosure:
        return "list_emi_plans"
    if purchase:
        return "list_purchases"
    return "list_cards" if card else None


def installment_term(texts):
    numbers = {word: n for n, word in enumerate("zero one two three four five six seven eight nine ten eleven twelve".split())}
    number = r"(?:[0-9]{1,3}|" + "|".join(numbers) + ")"
    for text in texts:
        text = text.casefold()
        # A statement reference, date or price preceding "to 12 months" is
        # the selected record, not one end of a choice between two terms.
        text = re.sub(r"\b(?:tx|emi)-c\d+-\d+\b|\b\d{4}-\d{2}-\d{2}\b|"
                      r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b", " ", text)
        text = _PURCHASE_AMOUNT.sub(" ", _DATE.sub(" ", text).replace(",", ""))
        if re.search(rf"\b{number}(?:[ -]months?)?\s+(?:or|versus|to)\s+{number}[ -]months?\b", text):
            return None
        units = r"(?:months?|monthly (?:payments|instal{1,2}ments)|instal{1,2}ments)"
        words = re.findall(rf"\b({number})[ -]{units}\b", text)
        if not words and len(texts) > 1 and re.fullmatch(rf"(?:let's do |i'll take )?({number})(?:,? please)?[.! ]*", text):
            words = re.findall(rf"\b({number})\b", text)
        values = {int(word) if word.isdigit() else numbers[word] for word in words}
        if values:
            return values.pop() if len(values) == 1 else None
    return None


_PURCHASE_NOUN = re.compile(r"\b(?:purchase|charge|transaction|payment|order)\b")
_BEFORE_SHOP = re.compile(r"[,;.!?]|\b(?:my|the|this|that|a|an|your|our|convert|dispute|split|spread|about|on|for)\b")
_AFTER_SHOP = re.compile(r"[,;.!?]|\b(?:on|from|for|over|across|into|to|with|last|yesterday|posted|dated|because|"
                         r"as|and (?:i|my|please)|was|is|that's|which|that i)\b")
_NON_NAME = set(("a the my that this card credit debit statement same whole earlier later older newer first second "
                 "last recent new separate unknown unfamiliar unrecognized disputed duplicate online monthly "
                 "of ka ki mera meri mere wala wali on from at by about roughly around approximately rupees inr rs purchase "
    "charge transaction reference rupee monday tuesday wednesday thursday friday saturday sunday").split())


def named_merchants(text):
    """Find merchant slots around a purchase reference, including names absent from the account."""
    names = []
    for clause in re.split(r"[.!?;]", _REASON_QUOTES.sub(" ", text.casefold())):
        if re.match(r"\s*(?:(?:my|the) )?reason\b", clause):
            continue
        slots = []
        for label in re.finditer(r"\b(?:merchant|retailer|shop|store)(?: name)? (?:was |is |called |named )+", clause):
            slots.append(_AFTER_SHOP.split(clause[label.end():])[0])
        for noun in _PURCHASE_NOUN.finditer(clause):
            prefix = _BEFORE_SHOP.split(clause[:noun.start()])[-1]
            suffix = clause[noun.end():]
            after = re.search(r"^\s+(?:at|from|with)\s+|\bat\s+", suffix)
            slots.append(prefix)
            if after:
                following = suffix[after.end():]
                if not _DATE.match(following) and not re.match(r"(?:last|yesterday|today|\d)\b", following):
                    slots.append(_AFTER_SHOP.split(following)[0])
        for slot in slots:
            slot = _DATE.sub(" ", re.sub(r"\btx-c\d+-\d+\b", " ", slot))
            words = re.findall(r"[^\W\d_]+", slot)
            while words and words[0] in _NON_NAME:
                words.pop(0)
            while words and words[-1] in _NON_NAME:
                words.pop()
            if words and not re.search(r"\b(?:want|would|can|will|need|have|see|did|it|it['’]s|i|me)\b", " ".join(words)):
                names.append(" ".join(words))
    return names


def _match_merchant(spoken, names):
    # Spacing can change in recognition. An approximate name needs a whole shared
    # word and at most two changed characters across the entire merchant name.
    words = set(spoken.split())
    compact = "".join(spoken.split())
    exact, close = [], []
    for name in names:
        tokens = re.findall(r"[^\W\d_]+", name.casefold())
        target = "".join(tokens)
        if compact == target:
            exact.append(name)
        elif min(len(compact), len(target)) >= 9 and any(len(w) >= 3 and w in words for w in tokens):
            edits = SequenceMatcher(None, compact, target, autojunk=False).get_opcodes()
            if sum(max(j-i, y-x) for op, i, j, x, y in edits if op != "equal") <= 2:
                close.append(name)
    candidates = exact or close
    return candidates[0] if len(candidates) == 1 else None


_AMOUNT_NUMBER = r"[0-9]+(?:\.[0-9]{2})?"
_PURCHASE_AMOUNT = re.compile(
    rf"(?:(?:\b(?:inr|rs\.?|rupees?)\s*|₹\s*)(?P<prefix>{_AMOUNT_NUMBER})\b"
    rf"|\b(?P<suffix>{_AMOUNT_NUMBER})\s+rupees?\b"
    rf"|\b(?:amount|total)(?: on (?:my|the) statement)? (?:is|was) (?P<statement>{_AMOUNT_NUMBER})\b(?: rupees?\b)?)"
    r"(?:\s+(?:and\s+)?(?P<minor>[0-9]+)\s+(?:paisa|paise|pays)\b)?")
_APPROX_AMOUNT = re.compile(r"\b(?:around|roughly|about|approximately)\s*$")


def _purchase_amounts(text):
    amounts = {}
    text = text.replace(",", "")
    for match in _PURCHASE_AMOUNT.finditer(text):
        major = match["prefix"] or match["suffix"] or match["statement"]
        minor = match["minor"]
        if minor is not None:
            if "." in major or len(minor) > 2:
                return None
            major += "." + minor.zfill(2)
        approximate = bool(_APPROX_AMOUNT.search(text[:match.start()]))
        amounts[major] = amounts.get(major, True) and approximate
    return amounts


def _purchase_text(texts):
    return " ".join(re.sub(r"\b(?:(?:my )?(?:birthday|birth date|date of birth|dob)(?: is)?|i was born(?: on)?)\s+[^.!?;]*?"
                           r"(?=[.!?;]|,?\s+and\s+(?:i|please|can|could|would|my purchase)\b|$)",
                           "", text.casefold()) for text in texts)


def purchase_description_given(texts):
    text = _purchase_text(texts)
    return bool(named_merchants(text) or _DATE.search(text) or re.search(r"\b\d{4}-\d{2}-\d{2}\b", text)
                or _PURCHASE_AMOUNT.search(text.replace(",", "")))


def purchase_options(texts, purchases, *, selection_answer=False, selection_replies=(), ordered_catalog=False):
    """Resolve named merchants, calendar dates, statement amounts and clarified ordering."""
    text = _purchase_text(texts)
    rows = purchases
    catalog = {r["merchant"] for r in rows}
    merchants = {name for name in catalog if re.search(r"\b" + re.escape(name.casefold()) + r"\b", text)}
    merchants.update(_match_merchant(spoken, catalog) for spoken in named_merchants(text))
    if None in merchants or len(merchants) > 1:
        return []
    dates = {_named_day(m) for m in _DATE.finditer(text)}
    iso_dates = set(re.findall(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b", text))
    amounts = _purchase_amounts(text)
    if amounts is None or len(amounts) > 1 or len(iso_dates) > 1:
        return []
    if not (merchants or dates or iso_dates or amounts or ordered_catalog):
        return rows
    if merchants:
        rows = [r for r in rows if r["merchant"] in merchants]
    if dates or iso_dates:
        def matches_date(row):
            day = date.fromisoformat(row["posted_on"])
            return (not iso_dates or row["posted_on"] in iso_dates) and all(
                (month, number) == (day.month, day.day) and (year is None or year == day.year)
                for month, number, year in dates)
        rows = [r for r in rows if matches_date(r)]
    if amounts:
        amount, approximate = next(iter(amounts.items()))
        rupees, _, cents = amount.partition(".")
        paise = 100 * int(rupees) + int(cents or 0)
        tolerance = max(10000, paise // 10) if approximate else 0
        rows = [r for r in rows if abs(r["amount_paise"] - paise) <= tolerance]
    if len(rows) > 1 and (selection_answer or selection_replies):
        dates_requested = set()
        for answer in (texts[:1] if selection_answer else selection_replies):
            order = re.fullmatch(r"\s*(?:the )?(earlier|later|older|newer|pehle|baad)(?: (?:purchase|charge|one|wala|wali))?"
                                 r"(?:,? please)?[.! ]*", answer, re.I)
            if order:
                dates_requested.add("earlier" if order[1].casefold() in ("earlier", "older", "pehle") else "later")
        if len(dates_requested) > 1:
            return []
        if dates_requested:
            choose = min if "earlier" in dates_requested else max
            target_date = choose(r["posted_on"] for r in rows)
            rows = [r for r in rows if r["posted_on"] == target_date]
    return rows


def plan_descriptions(texts):
    normalized = []
    for text in texts:
        text = re.sub(r"\bemi-c\d{3}-\d+\b|\bin (?:one|a single) payment\b", " ", text, flags=re.I)
        text = re.sub(r"\b(?:[0-9]+|three|six|twelve)[ -]months?\b", "", text, flags=re.I)
        text = re.sub(r"\b(?:instal{1,2}ment plans?|emi plans?|plans?|emis?)\b", "purchase", text, flags=re.I)
        normalized.append(text)
    return normalized


def payoff_options(texts, plans, selection):
    """Apply the caller's purchase description to the authenticated plan catalog."""
    term = installment_term(texts)
    plans = [p for p in plans if term is None or p["term_months"] == term]
    field = "remaining_paise" if any(re.search(r"\b(?:remaining|outstanding|still owe)\b", t, re.I)
                                     for t in texts) else "principal_paise"
    rows = [{**p, "amount_paise": p[field]} for p in plans]
    return purchase_options(plan_descriptions(texts), rows, selection_replies=selection, ordered_catalog=bool(selection))


def caller_installment_details(texts):
    """Describe only what the caller said. This projection has no access to bank rows."""
    # A recognizer may put a period between a DOB label, its month and its year.
    # Ignore the whole birthday span, resuming only at a distinct purchase request.
    purchase_texts = []
    for turn in texts:
        clauses = re.split(r"(?:[.!?;]\s*|\s+and\s+)(?=(?:please (?:put|spread|convert|split)|"
                           r"i (?:want|need|would like)|i'd like|(?:could|can|would) you|(?:put|split|convert|spread) my|"
                           r"(?:my|the) (?:purchase|charge|transaction) (?:was|at|from|on))\b)", turn.casefold())
        purchase_texts.append(" ".join(re.split(r"\b(?:birth\s*date|birthday|date of birth|dob|born)\b", c, maxsplit=1)[0] for c in clauses))
    text = " ".join(purchase_texts).replace("’", "'")
    if (not re.search(r"\b(?:emi|instal{1,2}ments?|monthly payments?|split|convert|spread)\b", text)
            or re.search(r"\b(?:not|no|never|hold|wait|cancel|stop|only|compare|comparing|maybe|perhaps|"
                         r"either|or|whether|fees?|interest|policy|if|how|why|what|cost|quote|disput\w*)\b|n't\b", text)):
        return None
    term = installment_term(purchase_texts)
    names = set(named_merchants(text))
    if term not in (3, 6, 12) or len(names) != 1:
        return None
    dates = {m[0] for m in _DATE.finditer(text)}
    dates.update(re.findall(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b", text))
    amounts = _purchase_amounts(text)
    if len(dates) > 1 or amounts is None or len(amounts) > 1:
        return None
    facts = {"merchant_as_heard": names.pop(), "term_months": term}
    if dates:
        facts["purchase_date_as_heard"] = dates.pop()
    if amounts:
        amount, approximate = next(iter(amounts.items()))
        facts["approximate_amount_rupees" if approximate else "amount_rupees"] = amount
    return facts


_REASON_QUOTES = re.compile(r'''["“]([^"”]+)["”]|(?<!\w)['‘]([^'’]+)['’](?!\w)''')
_REASON_CUE = re.compile(r"\b(?:reason|because|write|record|put|call it|make it|change (?:it|that) to|"
                         r"like it to say|what i meant was|as|likh)\b", re.I)
_NO_REASON = re.compile(r"\b(?:not provided|unspecified|no reason|not sure|don't know|do not know|"
                        r"(?:not|don't|won't|never) (?:give|share|provide|record|use|write)|"
                        r"(?:don't|do not) want to (?:give|share|provide)|reason (?:nahi|nahin)|mat likh)\b", re.I)
_OTHER_TASK = re.compile(r"\b(?:birthday|birth|born|mobile|phone|otp|code|installments?|emi|months?|"
                         r"balance|transfer|specialist|fees?|policy|please (?:dispute|block|unblock)|(?:raise|open|file) a dispute)\b", re.I)
_COMPLAINT = re.compile(r"\b(?:twice|duplicate|damaged|broken|missing|wrong|incorrect|unauthori[sz]ed|fraud|"
                        r"never|didn't|did not|don't recogni[sz]e|do not recogni[sz]e|haven't|wasn't|"
                        r"not (?:arrived|received|delivered|refunded|authori[sz]ed|mine)|"
                        r"charged (?:again|more)|billed (?:again|more)|do baar|nahi|nahin)\b", re.I)


_RECORD_WORDS = set(("it it’s it's s that this was is were i my the a an one on of at by from for in with "
                     "purchase charge transaction order merchant shop store item payment reference statement card receipt "
                     "amount date time cost total price posted dated ending last first second third earlier later older newer "
                     "previous next latest recent week month year today yesterday rupees rupee inr rs paisa paise pays about roughly "
                     "approximately around yes no okay ok please thanks mean meant choose chose correct exactly only just "
                     "monday tuesday wednesday thursday friday saturday sunday st nd rd th tx c "
                     "zero two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
                     "seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand "
                     "lakh lakhs and").split()) | set(MONTHS) | {w for day in _DAYS for w in day.split()}


def dispute_reason(texts, proposed, *, answers=(), merchants=()):
    """Keep the caller's own reason, including the wording of a correction."""
    record_terms = _RECORD_WORDS | {w for merchant in merchants for w in re.findall(r"[^\W\d_]+", merchant.casefold())}

    def describes_issue(reason):
        # Dates, amounts, card/transaction references, ordinals and merchant names
        # can select a charge. Repeating those facts supplies no explanation for it.
        words = set(re.findall(r"[^\W\d_]+", reason.casefold()))
        context = re.sub(r"\b(?:(?:last|this|previous) month|[\w-]+ months? (?:ago|earlier))\b", "", reason, flags=re.I)
        return bool(words - record_terms) and not _OTHER_TASK.search(context)

    for index, text in enumerate(texts):
        text = text.replace("’", "'")
        if _NO_REASON.search(text):
            return None
        clauses = re.split(r"[.!?;]|\s+and\s+(?=(?:my (?:birthday|date of birth|mobile)|i was born)\b)", text, flags=re.I)
        # Prefer wording expressly requested by the caller over a surrounding description.
        for clause in reversed(clauses):
            quotes = list(_REASON_QUOTES.finditer(clause))
            if len(quotes) == 1 and _REASON_CUE.search(clause):
                reason = (quotes[0][1] or quotes[0][2]).strip()
                if describes_issue(reason):
                    return reason
        for clause in clauses:
            clause = clause.strip(" ,")
            if not clause:
                continue
            cue = re.search(r"\b(?:because|the reason (?:is|was)|my reason (?:is|was)|reason (?:mein|is))\s+", clause, re.I)
            reason = clause[cue.end():] if cue else clause
            reason = re.sub(r",?\s+(?:please|could you|and (?:i want|please))\b.*$", "", reason, flags=re.I).strip(" ,\"'“”")
            if (not describes_issue(reason)
                    or re.search(r"\b(?:disput\w*|TX-C\d+|what|which|maybe|whether|if|hypothetically)\b", reason, re.I)
                    or re.match(r"(?:could|would|did|was|were|is|can|please|let's)\b", reason, re.I)):
                continue
            # A model may select a complete factual clause previously spoken by the
            # caller even if its subject or vocabulary is unfamiliar to this agent.
            literal = reason.casefold() == proposed.strip(" .!?").casefold() and len(reason.split()) >= 3
            cancelled_order = re.search(r"\b(?:i|we) cancel(?:l)?ed (?:my|our|the|that) (?:subscription|order|membership)\b", reason, re.I)
            if cue or literal or _COMPLAINT.search(reason) or cancelled_order or index in answers:
                if not re.fullmatch(r"(?:yes|no|okay|ok|thanks|never mind|nothing|i (?:agree|confirm)|go ahead)", reason, re.I):
                    return reason
    return None


_CARD_ID = re.compile(r"\b(?:card|c[\s.-]+a[\s.-]+r[\s.-]+d)[\s-]+c[\s-]*", re.I)
_CARD_WORD = re.compile(r"\b(?:cards?|debit|credit)\b")
_PRIVATE = re.compile(r"\b(?:phone|mobile|registered number|number (?:i've |i have )?registered|"
                      r"account number|birthday|birth|born|postal|zip code|otp|passcode)\b")
_ENDING = re.compile(r"\b(?:ends?|ending|last (?:four|4)(?: digits)?|final (?:four|4)(?: digits)?)"
                     r"(?:\s+(?:in|with|is|are|were))?[\s:-]+")
_ENDING_AFTER = re.compile(r"^[\s,]*(?:at the end|par end\b)")
_EXCLUDE = re.compile(r"\b(?:not (?:the |my |that |this )?(?:one|card|credit|debit)|except|"
                      r"(?:do not|don't|never) (?:block|unblock|freeze|unfreeze)|"
                      r"(?:block|unblock|freeze|unfreeze) (?:mat|nahi|nahin)|mat (?:block|unblock)|"
                      r"maybe|perhaps|not sure|shayad)\b")
_ANOTHER_ENDING = re.compile(rf"^(?:\s+(?:or|and|versus)\s+|,\s*)(?:(?:the )?one (?:ending )?(?:in )?)?{_DIGIT}\b")


def card_reference(utterance, *, answering=False):
    """Read only caller-supplied card identifiers or descriptions; preserve uncertainty."""
    text = utterance.casefold().replace("’", "'")
    text = re.sub(r"\s+(?:dash|hyphen)\s+", "-", text)
    explicit, suffixes, types, states = set(), set(), set(), set()
    mentioned = answering or bool(_CARD_WORD.search(text))
    for sentence in re.split(r"[.!?;\n]+", text):
        clause = sentence.strip()
        if not clause:
            continue
        if _EXCLUDE.search(clause) and (_CARD_WORD.search(clause) or answering):
            return {"unclear": True}
        for prefix in _CARD_ID.finditer(clause):
            number = _VALUE.match(clause, prefix.end())
            digits = _digit_string(number[0]) if number else None
            if digits and len(digits) == 4:
                explicit.add(f"CARD-C{digits[:3]}-{digits[3]}")
        # A caller can put identity and card facts in the same turn. Split off
        # verification clauses before reading card endings, including spoken years.
        for part in re.split(rf"\s+(?:and\s+)?(?=(?:my |the |registered )?(?:mobile|phone|birthday|date of birth)\b"
                             rf"|i (?:was|am) born\b)|,(?!\s*{_DIGIT}\b)", clause):
            if _PRIVATE.search(part):
                continue
            types.update(re.findall(r"\b(credit|debit)\b", part))
            states.update(re.findall(r"\b(retired|active|blocked)\s+(?:(?:debit|credit)\s+)?card\b", part))
            card_context = (_CARD_WORD.search(part) or answering or re.search(r"\bone (?:end|with)", part)
                            or (mentioned and re.match(r"\s*(?:the )?last four\b", part)))
            if not card_context:
                continue
            for cue in _ENDING.finditer(part):
                number = _VALUE.match(part, cue.end())
                if not number:
                    continue
                digits = _digit_string(number[0])
                if not digits or len(digits) != 4 or _ANOTHER_ENDING.match(part[number.end():]):
                    return {"unclear": True}
                suffixes.add(digits)
            for number in _NUMBER_RUN.finditer(part):
                digits = _digit_string(number[0])
                if digits and len(digits) == 4 and _ENDING_AFTER.match(part[number.end():]):
                    suffixes.add(digits)
        # A statement may group the sixteen digits with commas. Keep these
        # separators when reading a complete volunteered statement number.
        number_answer = mentioned and (re.match(r"^(?:it(?:'s| is| was)|(?:the )?number is)\s+", clause)
                                       or _digit_string(clause) is not None)
        if _CARD_WORD.search(clause) or "statement" in clause or answering or number_answer:
            for number in _NUMBER_RUN.finditer(clause):
                digits = _digit_string(number[0])
                if digits and len(digits) == 16 and not _PRIVATE.search(clause[:number.start()].split(",")[-1]):
                    explicit.add(digits)
    if answering:
        answer = re.sub(r"^(?:it's|it is|they're|they are|the digits are)\s+", "", text.strip(" .!?"))
        answer = re.sub(r",?\s+(?:please|thanks)$", "", answer)
        digits = _digit_string(answer)
        if digits and len(digits) == 4:
            suffixes.add(digits)
        elif digits and len(digits) == 16:
            explicit.add(digits)
    if any(len(values) > 1 for values in (explicit, suffixes, types, states)):
        return {"unclear": True}
    found = {name: next(iter(values)) for name, values in (("explicit", explicit), ("last4", suffixes),
             ("card_type", types), ("status", states)) if values}
    return found if found or mentioned else None
