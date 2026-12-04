"""Recover only an ambiguous caller DOB token backed by an aligned, spoken calendar date."""

from dataclasses import dataclass
from math import isfinite
import re


DATE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4})(?![\d/])")
CUE = re.compile(r"(?:\bi was born on|\bmy (?:date of birth|birthday) is|"
                 r"\bi(?:['’]m| am) [\w’'-]+(?: [\w’'-]+){0,6},\s*born on)\s+(?:the\s+)?$", re.I)
MONTH_NAMES = "January February March April May June July August September October November December".split()
MONTHS = {name.casefold():i for i, name in enumerate(MONTH_NAMES,1)}
SMALL = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
ORDINAL = "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split()
TENS = {word:10*i for i,word in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(),2)}


@dataclass(frozen=True)
class DOBToken:
    frame: object
    text: str
    start: float
    end: float


def locate(frame, *, date_only=False):
    """Require a unique DOB in this frame and a matching timestamped primary provider word."""
    text = frame.text.strip()
    matches = list(DATE.finditer(text))
    candidates = [m for m in matches if CUE.search(text[:m.start()]) or
                  (date_only and re.fullmatch(r"(?:it(?:['’]s| is)\s+)?"+re.escape(m.group())+r"[.!?]?",text,re.I))]
    if len(candidates) != 1:
        return None
    m, = candidates
    a,b,year = map(int,m.groups())
    if not (1 <= a <= 12 and 1 <= b <= 12 and a != b and year > 0):
        return None
    # Preserve unrelated dates wherever the display is ambiguous about which occurrence its words represent.
    if text.count(m.group()) != 1:
        return None
    alternatives = getattr(getattr(frame.result,"channel",None),"alternatives",None)
    if not alternatives or not getattr(frame.result,"is_final",False) or alternatives[0].transcript.strip()!=text:
        return None
    words = [w for w in (alternatives[0].words or []) if w.word == m.group()]
    if len(words)!=1:
        return None
    word, = words
    if not all(type(t) in (int,float) and isfinite(t) for t in (word.start,word.end)) or not 0<=word.start<word.end:
        return None
    return DOBToken(frame,m.group(),word.start,word.end)


def _under_hundred(words):
    if len(words)==1 and words[0] in SMALL:
        return SMALL.index(words[0])
    if len(words) in (1,2) and words[0] in TENS and (len(words)==1 or words[1] in SMALL[1:10]):
        return TENS[words[0]] + (SMALL.index(words[1]) if len(words)==2 else 0)
    return None


def _year(words):
    if len(words)==1 and re.fullmatch(r"[0-9]{4}",words[0]):
        return int(words[0])
    if words[:2] == ["two","thousand"]:
        suffix=words[2:]
        if suffix[:1]==["and"]:
            suffix=suffix[1:]
        last=_under_hundred(suffix) if suffix else 0
        return 2000+last if last is not None else None
    if words[:1] in (["nineteen"],["twenty"]):
        suffix=words[1:]
        if suffix[:1] in (["oh"],["zero"]) and len(suffix)==2 and suffix[1] in SMALL[1:10]:
            suffix=suffix[1:]
        last=_under_hundred(suffix)
        if last is not None:
            return (1900 if words[0]=="nineteen" else 2000)+last
    return None


def _day(word):
    if word in SMALL[1:13]:
        return SMALL.index(word)
    if word in ORDINAL:
        return ORDINAL.index(word)+1
    match=re.fullmatch(r"(0?[1-9]|1[0-2])(?:st|nd|rd|th)?",word)
    return int(match[1]) if match else None


def grounded_date(token, observation):
    """Require the entire month, day and year inside the primary word's acoustic window."""
    origin = observation.get("window_start_seconds")
    prefix = observation.get("secondary_prefix_seconds",0)
    if not all(type(t) in (int,float) and isfinite(t) for t in (origin,prefix)):
        return None
    tokens=[]
    previous=-1
    for segment in observation.get("segments",[]):
        for word in segment.get("words",[]):
            start,end=word.get("start"),word.get("end")
            if not all(type(t) in (int,float) and isfinite(t) for t in (start,end)) or not 0<=start<end or start<previous-.001:
                return None
            previous=start
            midpoint=origin-prefix+(start+end)/2
            if token.start<=midpoint<=token.end:
                value=word.get("word")
                if not isinstance(value,str):
                    return None
                tokens.extend(value.casefold().split("-"))
    if len(tokens)<3:
        return None
    if tokens[0] in MONTHS:
        month, day, year_words = MONTHS[tokens[0]], _day(tokens[1]), tokens[2:]
    else:
        month_index = 2 if tokens[1] == "of" else 1
        day, month, year_words = _day(tokens[0]), MONTHS.get(tokens[month_index]), tokens[month_index + 1:]
    left,right,year=map(int,token.text.split("/"))
    if day is None or {day,month}!={left,right} or _year(year_words)!=year:
        return None
    return f"{day} {MONTH_NAMES[month-1]} {year:04d}"
