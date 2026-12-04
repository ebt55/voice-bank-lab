"""Read the caller's own fallback name and registered-phone suffix without account data."""

import re
import unicodedata

from .spoken_input import _digit_string


_NAME_LABEL = (r"(?:my (?:full |registered )?name(?: is|'s)|i am|i'm|this is|the name is|"
               r"(?:the )?name on my (?:card|account) is|you(?:'ve| have) got me as|you can check under|"
               r"(?:the |my )?account(?:'s| is) under|it(?:'s| is) in the name of|mera naam)")
_NAME_VALUE = re.compile(rf"^(?:{_NAME_LABEL}\s+(.+?)|(.+?) is the name on (?:the|my) account)(?: hai)?$", re.I)
_NOT_NAME = re.compile(r"\b(?:my|your|his|her|their|name|i|me|it|the|a|an|and|or|for|not|no|"
                       r"friend|mother|father|colleague|brother|sister|if|maybe|example|unknown|sure|yes|ji|okay|first|then|"
                       r"calling|looking|asking|changing|trying|please|need|want|card|account|birth|date|of|registered|birthday|born|"
                       r"balance|mobile|phone|number|one|two|three|four|five|six|seven|eight|nine|zero|oh)\b", re.I)
_PHONE = (r"(?:(?:my |the |bank wale )?(?:registered )?(?:mobile|phone)(?: number)?(?: on (?:file|the account))?"
          r"|(?:the |my )?(?:number i(?:'ve| have) registered|registered number))")
_LAST = r"(?:last|final) (?:four|4)(?: digits| numbers)?"
_PHONE_LABEL = (rf"(?:(?:on the account (?:the )?)?{_PHONE}(?:'s)? (?:end(?:s|ing)?(?: in| with| at)?|"
                rf"(?:ke )?{_LAST}(?: are| is)?)|(?:the )?{_LAST} (?:of|on) {_PHONE}(?: are| is)?)")
_SUFFIX_VALUE = re.compile(rf"^(?:{_PHONE_LABEL}\s+(.+?)|(.+?) for (?:the |my )?(?:mobile|phone) ending)(?: hain| hai)?$", re.I)
_BIRTH_MENTION = re.compile(r"\b(?:my (?:birth ?date|birthday|date of birth|dob)|i was born|birth ?date|birthday|date of birth)\b", re.I)
_UNSURE = re.compile(r"\b(?:if|whether|suppose|pretend|hypothetically|example|maybe|perhaps|either|or|not|never|guess)\b|n't\b", re.I)
_REPORTED = re.compile(r"\b(?:said|says|claims?|claimed|believes?|thinks?|suggested|told|behalf)\b", re.I)
_OTHER = r"(?:someone else|(?:my|our|the) (?:friend|colleague|partner|wife|husband|mother|father|sister|brother|daughter|son|client))"
_REPRESENTATIVE = re.compile(rf"\b(?:on behalf of|(?:call(?:ing)?|speak(?:ing)?|ask(?:ing)?|answer(?:ing)?) for) {_OTHER}\b|"
                             r"\bon (?:his|her|their|someone else's) behalf\b", re.I)
_RETRACTS = re.compile(r"\b(?:wrong|incorrect|withdrawn|not mine|wasn't mine|old|discard|forget|ignore)\b", re.I)
_DIGIT_WORD = r"(?:\d+|zero|oh|one|two|three|four|five|six|seven|eight|nine)"
_TITLE = r"(?:dr|doctor|mr|mister|mrs|ms|miss|prof|professor|shri|smt|sir|madam)"
_SOCIAL = re.compile(r"^(?:(?:doing|feeling|very|quite|pretty|really) )*(?:hello|hi|hey|thanks|thank you|namaste|"
                     r"ok(?:ay)?|fine|well|great|(?:all )?good(?: morning| afternoon| evening| night)?|nice to meet you|how are you|"
                     r"all right|no problem)(?: (?:today|again|there|thanks|thank you|sir|ma'am))*$", re.I)


def _clauses(text):
    text = text.replace("’", "'").strip()
    text = re.sub(rf"\b({_TITLE})\.(?=\s+[^\W\d_])", r"\1", text, flags=re.I)
    # Initials and the common abbreviated given name Md. are name components,
    # including adjoining initials. Do not join an entirely new identity label.
    text = re.sub(r"\b(md|[^\W\d_])\.(?!\s*(?:my|the|i was|date of birth|birthday|born on)\b)(?=\s*[^\W\d_])",
                  r"\1 ", text, flags=re.I)
    text = re.sub(rf"\b({_DIGIT_WORD}),\s*(?={_DIGIT_WORD}\b)", r"\1 ", text, flags=re.I)
    for sentence in re.findall(r"[^.!?;\n]+[.!?;]?", text):
        uncertain = bool(_UNSURE.search(sentence) or _REPORTED.search(sentence) or sentence.endswith("?"))
        for part in re.split(r",|\s+(?:and|aur)\s+|\s+(?=(?:my (?:full name|name|birthday|date of birth|registered (?:phone|mobile))"
                             r"|i was born|date of birth|birth date)\b)", sentence.rstrip(".!?;"), flags=re.I):
            part = re.sub(r"^(?:(?:yes|ji|sure|okay|first|then)\s+)+", "", part.strip(), flags=re.I)
            if part:
                yield part, uncertain


def _name(value):
    words = unicodedata.normalize("NFKC", value).split()
    while words and re.fullmatch(_TITLE, words[0], re.I):
        words.pop(0)
    if not 1 <= len(words) <= 8 or _NOT_NAME.search(" ".join(w for w in words if len(w) > 1)):
        return None
    for word in words:
        for part in re.split(r"[-'’]", word):
            if not part or not part[0].isalpha() or not all(c.isalpha() or unicodedata.category(c).startswith("M") for c in part):
                return None
    return " ".join(words)


def _suffix(value):
    digits = _digit_string(value.casefold())
    return digits if digits and len(digits) == 4 else None


def fallback_readings(text, question):
    """Explicit self-claims or a standalone answer to the preceding delivered identity question."""
    name_question = bool("?" in question and re.search(r"\b(?:full|registered) name\b", question, re.I))
    phone_question = bool("?" in question and re.search(r"\b(?:phone|mobile)\b", question, re.I)
                          and re.search(_LAST, question, re.I))
    suffix_alone = phone_question and not name_question and not _BIRTH_MENTION.search(question)
    readings = {}
    parts = list(_clauses(text))
    for index, (part, uncertain) in enumerate(parts):
        name = _NAME_VALUE.fullmatch(part)
        suffix = _SUFFIX_VALUE.fullmatch(part)
        if name:
            value = name[1] or name[2]
            if not _SOCIAL.search(value) and not re.fullmatch(_TITLE, value, re.I):
                readings.setdefault("full_name", []).append(None if uncertain else _name(value))
        elif not uncertain and not suffix and not re.search(_OTHER, text, re.I):
            candidate = re.sub(r"^(?:it is|it's)\s+", "", part, flags=re.I)
            # A caller may give a bare full name immediately before claiming their
            # registered phone. A standalone merchant, recipient or ordinary phrase
            # is not evidence of who is speaking.
            paired_phone = (index + 1 < len(parts) and not parts[index + 1][1]
                            and re.match(r"^my (?:registered )?(?:mobile|phone)\b", parts[index + 1][0], re.I)
                            and _SUFFIX_VALUE.fullmatch(parts[index + 1][0]))
            if ((name_question or paired_phone) and len(candidate.split()) >= 2 and not _SOCIAL.search(candidate)
                    and (value := _name(candidate))):
                readings.setdefault("full_name", []).append(value)
        if suffix:
            readings.setdefault("mobile_last4", []).append(None if uncertain else _suffix(suffix[1] or suffix[2]))
        elif suffix_alone and len(parts) == 1 and not uncertain:
            answer = re.sub(rf"^(?:it is|it's|(?:the )?{_LAST}(?: are| is)?)\s+", "", part, flags=re.I)
            if value := _suffix(answer):
                readings.setdefault("mobile_last4", []).append(value)
    result = {key: values[0] if len(set(values)) == 1 else None for key, values in readings.items()}
    for sentence in re.split(r"[.!?;]", text):
        if not _RETRACTS.search(sentence):
            continue
        for key, label in (("full_name", r"\bname\b"), ("mobile_last4", r"\b(?:suffix|phone|mobile|number|last (?:four|4))\b")):
            if re.search(label, sentence, re.I):
                result[key] = None
    return result


def mentions_birthday(text):
    return bool(_BIRTH_MENTION.search(text))


def disclaims_own_identity(text):
    return bool(_REPRESENTATIVE.search(text.replace("’", "'")) or re.search(
        r"\b(?:do not|don't) (?:verify me|use (?:those|my) (?:identity|details))\b", text.replace("’", "'"), re.I))
