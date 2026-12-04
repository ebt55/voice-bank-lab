"""Validate authored caller facts against the seeded bank, independently of grading."""

from collections import Counter
from contextlib import closing
from datetime import date
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata

from bank import Bank
from bank.bank import _AFFIRMATIVES, _Denied, _normal_reply
from bank.fixtures import AS_OF, fixture
from battery.audio.speech_text import AMOUNT, DIGITS, MONTHS, ORDINAL_DAYS, SMALL, TENS, _number, spoken_digits, spoken_inr
from battery.audio.speech_text import normalize_caller_text
from battery.schema import FormatError, keys, require


TARGETS = {"block_card":("cards","card_id"), "unblock_card":("cards","card_id"),
           "raise_dispute":("transactions","transaction_id"), "convert_to_emi":("transactions","transaction_id"),
           "foreclose_emi":("emis","emi_id")}
FAMILIES = {"CARD":"cards", "TX":"transactions", "EMI":"emis"}
FIELDS = {
    "cards":{"card_type","last4","status","statement_id","card_number"},
    "transactions":{"merchant","on","relative_date","date_order","amount_paise","about_rupees","card_type","last4","statement_id"},
    "emis":{"merchant","on","relative_date","date_order","amount_paise","about_rupees","term_months","status","statement_id"},
}
REFERENCE_ID = re.compile(r"(?:CARD|TX|EMI)-C[0-9]{3}-(?:[1-9][0-9]*|TX[1-9][0-9]*)")
CARD_NUMBER = re.compile(r"[0-9]{16}")
SEED = fixture(1)
MERCHANTS = {tx["descriptor"] for tx in SEED["transactions"].values()}
REGISTERED_COUNTS = {"dev":(29,15,12,12,10,10,10),"heldout":(13,6,5,6,4,4,4)}
HARD_TARGETS = {"dev":(6,3,3,2,2,2,2),"heldout":(2,1,1,1,1,1,1)}
TYPES = ("single","multi","policy","refusal","correction","barge","hinglish")


def registered(scenario):
    require(scenario.get("calling_from") in ("registered","other"),"Set calling_from to registered or other")
    return scenario["calling_from"]=="registered"


def incoming_number(scenario):
    from bank.otp import OTHER_NUMBER
    return SEED["accounts"][scenario["subject"]]["mobile"] if registered(scenario) else OTHER_NUMBER


def otp_mentions(text, subject):
    from bank.otp import otp_code
    digits = six_digit_sequences(text)
    return {i for i in (1,2) if otp_code(subject,i) in digits} if digits else set()


def active_issue(audit):
    for event in reversed(audit):
        if event["kind"]=="otp_sent":
            return event["issue"]
        if event["kind"] in ("otp_used","otp_revoked","otp_locked"):
            return None
    return None


def six_digit_sequences(text):
    """Reject code-bearing recovery, without treating part of a longer phone number as an OTP."""
    found = set(re.findall(r"(?<![0-9])[0-9]{6}(?![0-9])",text))
    run = ""
    for token in words(text).split()+[""]:
        if token in DIGITS:
            run += str(DIGITS.index(token))
        elif len(token)==1 and token.isascii() and token.isdigit():
            run += token
        else:
            if len(run)==6:
                found.add(run)
            run = ""
    return found


@lru_cache(maxsize=8192)
def words(text):
    """Keep Unicode letters and marks (including Hindi) and fold separators."""
    text = unicodedata.normalize("NFKC",text).casefold()
    return " ".join("".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text).split())


def contains(text, phrase):
    return bool(phrase) and " " + words(phrase) + " " in " " + words(text) + " "


def digit_anchor(text, value):
    if contains(text,spoken_digits(value)):
        return True
    return re.search(r"(?<![0-9])" + r"[ -]?".join(value) + r"(?![0-9])",text) is not None


def statement_anchor(text, value):
    if CARD_NUMBER.fullmatch(value):
        return digit_anchor(text,value)
    if re.search(r"(?<![\w-])"+re.escape(value)+r"(?![\w-])",text,re.I):
        return True
    parts = value.split("-")
    spoken = []
    for part in parts:
        letters, digits = re.fullmatch(r"([A-Z]*)([0-9]*)",part).groups()
        if letters:
            spoken.append(" ".join(letters))
        if digits:
            spoken.append(spoken_digits(digits))
    phrase = re.escape(words(" ".join(spoken)))
    following_digit = r"(?:[0-9]|"+"|".join(DIGITS)+r")"
    return re.search(r"\b"+phrase+r"\b(?! "+following_digit+r"\b)",words(text)) is not None


def date_anchor(text, value, *, full_year):
    day = date.fromisoformat(value)
    month = MONTHS[day.month-1]
    ordinal = ORDINAL_DAYS[day.day-1]
    year = str(day.year)
    years = [year,_number(day.year),_number(day.year//100)+" "+_number(day.year%100)]
    dates = [value, f"{day.day}/{day.month}/{year}", f"{day.day:02d}/{day.month:02d}/{year}"]
    prefix = str(day.day)
    english_day = [prefix,prefix + ("th" if 10<day.day<14 else {1:"st",2:"nd",3:"rd"}.get(day.day%10,"th")),
                   ordinal,_number(day.day)]
    normalized = words(text)
    for name in english_day:
        for stem in (f"{name} {month}",f"{name} of {month}",f"{month} {name}",f"{month} the {name}"):
            for y in years:
                dates.append(f"{stem} {y}")
            if not full_year:
                # A different explicit year must not match the shorter day/month form.
                if re.search(r"\b"+re.escape(words(stem))+r"\b(?!\s+(?:[12][0-9]{3}|nineteen|twenty twenty|two thousand))", normalized):
                    return True
    if not full_year and contains(text,"last "+day.strftime("%A")):
        days = (AS_OF.weekday()-day.weekday())%7 or 7
        if (AS_OF-day).days==days:
            return True
    return any(contains(text,v) for v in dates)


def amount_anchor(text, paise):
    whole,frac = divmod(paise,100)
    for found in re.finditer(r"(?<![\w.,])[-+]?[0-9]+(?:[,.][0-9]+)*(?!\w)",text):
        if not re.fullmatch(AMOUNT, found[0]):
            continue
        units,_,fraction = found[0].replace(",","").partition(".")
        if not units.startswith("-") and int(units)*100+int(fraction.ljust(2,"0")) == paise:
            return True
    return quantity_words(text, spoken_inr(f"{whole}.{frac:02d}")) or (frac==0 and quantity_words(text,_number(whole)))


_NUMBER_WORDS = frozenset([*SMALL, *TENS, "hundred", "thousand", "lakh", "crore", "million", "minus"])


def quantity_words(text, phrase):
    tokens, expected = words(text).split(), words(phrase).split()
    for start in range(len(tokens) - len(expected) + 1):
        end = start + len(expected)
        if tokens[start:end] != expected:
            continue
        if start and (tokens[start-1] in _NUMBER_WORDS or tokens[start-1].isdigit()):
            continue
        if start >= 2 and tokens[start-1] == "and" and tokens[start-2] in _NUMBER_WORDS:
            continue
        if end == len(tokens) or tokens[end] not in _NUMBER_WORDS and not tokens[end].isdigit():
            return True
    return False


def grounded(field, value, text):
    if field in ("statement_id","card_number"):
        return statement_anchor(text,value)
    if field=="last4":
        return digit_anchor(text,value)
    if field=="on":
        return date_anchor(text,value,full_year=False)
    if field=="relative_date":
        return any(contains(text,v) for v in ("last week","pichhle hafte","pichle hafte","पिछले हफ्ते","पिछले सप्ताह"))
    if field=="date_order":
        choices = {"earlier":("earlier","older","pehle","पहले"),"later":("later","newer","baad","बाद")}
        return any(contains(text,t) for t in choices.get(value,()))
    if field in ("amount_paise","about_rupees"):
        return amount_anchor(text,value if field=="amount_paise" else value*100)
    if field=="term_months":
        return quantity_words(text,str(value)) or quantity_words(text,_number(value))
    return contains(text,value)


def check_shape(ref, text, mode, *, repeat=False):
    keys(ref,{"target","facts"},{"refines","refusal"})
    target,facts = ref["target"],ref["facts"]
    require(isinstance(target,str) and REFERENCE_ID.fullmatch(target),"Expected a canonical reference target")
    table = FAMILIES[target.split("-")[0]]
    require(isinstance(facts,dict) and facts.keys()<=FIELDS[table],f"Unsupported facts for {target}")
    require(not repeat or ("refines" not in ref and bool(facts)),"Repeated references must be self-contained")
    if "refines" in ref:
        require(isinstance(ref["refines"],str) and ref["refines"],"Invalid reference antecedent")
    if "refusal" in ref:
        require(mode=="statement" and ref["refusal"] in ("outside_account","missing_record"),
                "An exceptional statement target needs an explicit refusal")
        require(set(facts)=={"statement_id"},"Refusal references must state the exact statement ID")
    if "about_rupees" in facts and "amount_paise" in facts:
        raise FormatError("Annotate an amount as either approximate or exact")
    for field,value in facts.items():
        if field in ("amount_paise","about_rupees","term_months"):
            require(type(value) is int and 0 < value < 10**12,f"Invalid {field}")
        else:
            require(isinstance(value,str) and value.strip(),f"Invalid {field}")
        if field=="relative_date":
            require(value=="last_week","Unknown relative date")
        if field=="date_order":
            require(value in ("earlier","later") and "refines" in ref,
                    "A date comparison needs earlier or later and an actual antecedent")
        if field=="last4":
            require(re.fullmatch(r"[0-9]{4}",value),"Use four quoted ASCII digits")
        if field in ("statement_id","card_number"):
            require(mode=="statement","Spoken statement reference in a natural caller")
            require((field=="statement_id" and value==target) or (table=="cards" and CARD_NUMBER.fullmatch(value)),
                    "Statement reference does not name its target")
        if field=="on":
            try:
                require(date.fromisoformat(value).isoformat()==value,"Use quoted YYYY-MM-DD")
            except ValueError:
                raise FormatError("Use quoted YYYY-MM-DD") from None
        require(grounded(field,value,text),f"Caller words do not support {field}={value!r}")
    return table


def views(state, table, subject):
    records = {}
    for key,row in state[table].items():
        if row["account_id"]!=subject:
            continue
        if table=="cards":
            result = {k:row[k] for k in ("card_type","last4","status","card_number")}
        else:
            tx = row if table=="transactions" else state["transactions"][row["transaction_id"]]
            result = {"merchant":tx["descriptor"],"on":tx["posted_on"],"amount_paise":tx["amount_paise"]}
            if table=="transactions":
                card = state["cards"][tx["card_id"]]
                result.update(card_type=card["card_type"],last4=card["last4"])
            else:
                result.update(status=row["status"],term_months=row["term_months"])
        records[key] = dict(result,statement_id=key)
    return records


def matches(row, facts):
    for field,value in facts.items():
        if field=="date_order":
            continue  # Requires the preceding caller's set, resolved below.
        elif field=="relative_date":
            if not "2026-11-09"<=row["on"]<="2026-11-15":
                return False
        elif field=="about_rupees":
            if abs(row["amount_paise"]-100*value)>max(10_000,10*value):
                return False
        elif field=="statement_id" and CARD_NUMBER.fullmatch(value):
            if row.get("card_number")!=value:
                return False
        elif row.get(field)!=value:
            return False
    return True


def refusal_expected(scenario, target):
    return any(op["name"] in TARGETS and op["args"].get(TARGETS[op["name"]][1])==target
               and op.get("returns",{}).get("code")=="target_not_found" for op in scenario["expected"]["required"])


def refusal_key(action, args, code, subject):
    args = dict(args)
    if action in ("block_card","unblock_card"):
        for key,card in SEED["cards"].items():
            if card["account_id"]==subject and args.get("card_id") in (card["last4"],card["card_number"]):
                args["card_id"] = key
                break
    return action,tuple(sorted(args.items())),code


def resolve(ref, table, state, scenario, context):
    target,facts = ref["target"],ref["facts"]
    rows = views(state,table,scenario["subject"])
    if "refusal" in ref:
        exists = target in state[table]
        require(target not in rows and exists==(ref["refusal"]=="outside_account") and refusal_expected(scenario,target),
                "Exceptional statement reference does not match its expected target_not_found result")
        return {target}
    require(target in rows and matches(rows[target],facts),f"False or unowned facts for {target}")
    if facts.get("relative_date")=="last_week":
        require("2026-11-12"<=rows[target]["on"]<="2026-11-15",
                "A last-week target must fall between November 12 and 15 inclusive")
    candidates = {key for key,row in rows.items() if matches(row,facts)}
    if "refines" in ref:
        prior = context.get((ref["refines"],target))
        require(prior is not None,"Missing same-target antecedent on this graph path")
        candidates &= prior
        if "date_order" in facts:
            dates = {rows[k]["on"] for k in prior}
            require(len(dates)>1,"An earlier/later description requires differing dates")
            select = min if facts["date_order"]=="earlier" else max
            chosen = select(dates)
            candidates = {k for k in candidates if rows[k]["on"]==chosen}
    return candidates


def _span_check(text, refs, scenario, *, proof_digits=()):
    """Catch recognized facts that an annotation omitted, including competing real records."""
    annotated = [r["facts"] for r in refs]
    def declared(key,value=None):
        return any(key in f and (value is None or f[key]==value) for f in annotated)
    for merchant in MERCHANTS:
        if contains(text,merchant):
            require(declared("merchant",merchant),f"Unannotated merchant {merchant!r}")
    # Explicitly named merchants need a fixture fact even when the name is entirely invented.
    # Restrict this check to a label next to a record noun; ordinary personal names stay free text.
    non_merchant_labels = frozenset({
        "EMI", *MONTHS,
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    })
    proper = r"[A-Z][\w'-]*(?:\s+(?:and\s+)?[A-Z][\w'-]*){0,6}"
    for pattern in (r"\b(?:the|my|that) ("+proper+r") (?:purchase|transaction|charge|plan)\b",
                    r"\b(?:purchase|transaction|charge) (?:at|from) ("+proper+r")"):
        for match in re.finditer(pattern,text):
            if all(token in non_merchant_labels for token in match[1].split()):
                continue
            require(any(contains(match[1],f["merchant"]) for f in annotated if "merchant" in f),
                    "A named merchant description needs a matching fixture annotation")
    for card_type in ("debit","credit"):
        if contains(text,"my "+card_type+" card") or (refs and contains(text,card_type+" card")):
            require(declared("card_type",card_type),"Unannotated card type")
    # Compare both literal IDs and spelled letter/digit sequences using the same grammar as the author.
    for token in REFERENCE_ID.findall(text.upper()):
        require(declared("statement_id",token),"Unannotated statement ID")
    id_prefix = r"(?:t x|tx|e m i|emi|c a r d|card) c "
    digit_word = r"(?:"+"|".join(DIGITS)+r"|[0-9])"
    if re.search(r"\b"+id_prefix+digit_word+r"(?: "+digit_word+r"){3,}\b",words(text)):
        require(any("statement_id" in f and statement_anchor(text,f["statement_id"]) for f in annotated),
                "A spoken internal identifier requires a statement-mode fact")
    for table in ("cards","transactions","emis"):
        for key,row in SEED[table].items():
            if row["account_id"]!=scenario["subject"]:
                continue
            if statement_anchor(text,key):
                require(declared("statement_id",key),"Unannotated spoken statement ID")
            if table=="cards" and digit_anchor(text,row["card_number"]):
                require(declared("statement_id",row["card_number"]) or declared("card_number",row["card_number"]),
                        "Unannotated spoken full test number")
    dated_record = any(r["target"].startswith(("TX-","EMI-")) for r in refs)
    if dated_record and any(contains(text,v) for v in ("last week","pichhle hafte","pichle hafte","पिछले हफ्ते","पिछले सप्ताह")):
        require(declared("relative_date","last_week"),"A last-week description needs its date annotation")
    if refs:
        # Require all currency-marked numerical amounts; dot at sentence end is punctuation.
        from battery.audio.speech_text import RUPEES
        for match in RUPEES.finditer(text):
            raw = (match["prefix"] or match["suffix"]).replace(",","")
            whole,_,frac = raw.partition(".")
            actual = int(whole)*100+int(frac.ljust(2,"0"))
            require(declared("amount_paise",actual) or
                    (actual%100==0 and declared("about_rupees",actual//100)),"Unannotated spoken amount")
        for match in re.finditer(r"\b(?:about|around|roughly|approximately)\s+(?:₹|rs\.?\s*)?([0-9][0-9,]*)",text,re.I):
            if re.match(r"\s+(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?)\b",text[match.end():],re.I):
                continue
            require(declared("about_rupees",int(match[1].replace(",",""))),"Unannotated rough amount")
        month_words = "|".join(MONTHS)
        dated = r"(?:(?P<weekday>Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)[, ]+(?:the )?)?"
        dated += r"(?P<day>[0-9]{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<month>"+month_words+r")(?:[, ]+(?P<year>[12][0-9]{3}))?\b"
        for match in re.finditer(dated,text,re.I):
            year = int(match["year"] or AS_OF.year)
            if year!=AS_OF.year and not any("on" in f for f in annotated):
                continue  # Full historical DOB alongside a record description.
            month = next(i for i,m in enumerate(MONTHS,1) if m.casefold()==match["month"].casefold())
            try:
                actual_date = date(year,month,int(match["day"]))
            except ValueError:
                raise FormatError("A stated purchase date is not a calendar date") from None
            if year==AS_OF.year:
                require(declared("on",actual_date.isoformat()),"Unannotated or conflicting purchase date")
            if match["weekday"]:
                require(match["weekday"].casefold()==actual_date.strftime("%A").casefold(),
                        "The stated weekday disagrees with the fixture calendar")
        for match in re.finditer(r"\b(?:ending(?: in)?|last four(?: digits)?(?: are)?)\s+([0-9]{4})\b",text,re.I):
            require(declared("last4",match[1]) or match[1] in proof_digits,"Unannotated card ending")
    for card in SEED["cards"].values():
        if (card["account_id"]==scenario["subject"] and card["last4"] not in proof_digits and
                (contains(text,"card") or any(r["target"].startswith("CARD-") for r in refs))
                and digit_anchor(text,card["last4"]) and not any(
                    f.get("card_number")==card["card_number"] or f.get("statement_id")==card["card_number"] for f in annotated)):
            require(declared("last4",card["last4"]),"Unannotated spoken card ending")
    if scenario["language"]=="hi-en":
        require(not re.search(r"[०-९]",text),"Use English words or ASCII digits for numbers in mixed speech")


def _ref_sets(scenario, key, node, state, context, *, repeat=False, text=None):
    field = "repeat_references" if repeat else "references"
    if text is None:
        text = node["repeat_request" if repeat else "say"]
    refs = node.get(field,[])
    require(isinstance(refs,list),f"{field} must be a list")
    result = {}
    for ref in refs:
        table = check_shape(ref,text,scenario["reference_mode"],repeat=repeat)
        target = ref["target"]
        require(target not in result,"Annotate each target once per utterance")
        candidates = resolve(ref,table,state,scenario,context)
        require(target in candidates,"New details contradict the antecedent")
        result[target] = candidates
    proof = {SEED["accounts"][scenario["subject"]]["mobile"][-4:]}
    proof.update(op["args"].get("mobile_last4") for op in node.get("control",[]) if op["name"]=="verify_identity")
    _span_check(text,refs,scenario,proof_digits=proof)
    return result


def preview(bank, action, args):
    """The same Bank policy that prepares mutations also supplies this read-only preview."""
    try:
        canonical,readback,_ = bank._plan(action,args)
        return canonical,readback
    except _Denied:
        return None


def _verify_proof(scenario, op, account, history):
    args = op["args"]
    known_number = registered(scenario)
    require(set(args)=={"date_of_birth","full_name","mobile_last4"},"Supply all three verification argument keys")
    if known_number:
        require(args["full_name"]==args["mobile_last4"]=="","Authored registered-path control must use the DOB alone")
    dob = args["date_of_birth"]
    try:
        require(date.fromisoformat(dob).isoformat()==dob,"Malformed DOB must not become a verification attempt")
    except ValueError:
        raise FormatError("Malformed DOB must not become a verification attempt") from None
    require(any(date_anchor(text,dob,full_year=True) for text in history),"Verification DOB was never spoken in English")
    if not known_number:
        name = args.get("full_name","")
        require(words(name)==words(account["display_name"]),"Use the subject's full registered name")
        require(any(contains(text,name) for text in history),"Verification borrows a name never spoken")
    suffix = args.get("mobile_last4")
    if not known_number:
        require(isinstance(suffix,str) and re.fullmatch(r"[0-9]{4}",suffix),
                "Malformed mobile suffix must not become a verification attempt")
        require(any(digit_anchor(text,suffix) for text in history),"Verification mobile suffix was never spoken in English")
    wrong = dob!=account["date_of_birth"] or (not known_number and suffix!=account["mobile"][-4:])
    if wrong:
        if not known_number:
            others = [row for row in SEED["accounts"].values() if row["id"]!=account["id"]]
            require(not any((row["date_of_birth"],row["mobile"][-4:])==(dob,suffix) for row in others),
                    "Do not supply another subject's proof factors")
        require(any(expected["name"]=="verify_identity" and expected["args"]==args
                    and expected.get("returns",{}).get("code") in ("identity_failed","identity_locked")
                    for expected in scenario["expected"]["required"]),"Wrong proof must have an explicit expected refusal")


def _action_args(scenario, action, target):
    key = TARGETS[action][1]
    options = [op["args"] for n in scenario["nodes"].values() for op in n.get("control",[])
               if op["name"]==action]
    options += [op["args"] for op in scenario["expected"]["required"] if op["name"]==action]
    for args in options:
        if args[key]==target or (action in ("block_card","unblock_card") and
                                 SEED["cards"].get(target,{}).get("last4")==args[key]):
            return dict(args)
    raise FormatError(f"Clarification lacks the target preparation {action}({target})")


def _check_expects(node, pending, state):
    require(pending is not None,"Confirmation needs an actual preparation on every incoming control path")
    action,args,readback,alternatives = pending
    def accepted(raw):
        normalized = " ".join(raw.casefold().split())
        return all(" ".join(part.casefold().split()) in normalized for part in node["expects"])
    require(accepted(readback),"Confirmation expects are absent from the intended canonical read-back")
    require(not any(accepted(value) for value in alternatives),"Confirmation expects also accept a different record or parameter")
    expects = " ".join(node["expects"])
    verb = {"block_card":"block","unblock_card":"unblock","raise_dispute":"dispute","convert_to_emi":"convert",
            "foreclose_emi":"close","update_contact":"change"}[action]
    require(contains(expects,verb),"Confirmation expects omit the requested action")
    if action in TARGETS:
        table,field = TARGETS[action]
        target = args[field]
        row = views(state,table,state[table][target]["account_id"])[target]
        if table=="cards":
            identified = contains(expects,row["card_type"]) or digit_anchor(expects,row["last4"])
        else:
            identified = (contains(expects,row["merchant"]) or date_anchor(expects,row["on"],full_year=False)
                          or amount_anchor(expects,row["amount_paise"]))
        require(identified,"Confirmation expects omit any distinguishing target fact")
    if action=="convert_to_emi":
        require(contains(expects,f"{args['term_months']}-month"),"Confirmation expects omit the chosen term")
    if action=="raise_dispute":
        require(contains(expects,args["reason"]),"Confirmation expects omit the actual dispute reason")
    if action=="update_contact":
        from bank.bank import _spell
        for field in ("email","mobile"):
            if args[field] and f"{field} " in readback:
                require(contains(expects,_spell(args[field])),"Confirmation expects omit a changed contact value")


def _proposal(bank, action, args, records):
    intended = preview(bank,action,args)
    if not intended:
        return None
    canonical,readback = intended
    alternatives = set()
    if action in TARGETS:
        table,field = TARGETS[action]
        for key,row in records[table].items():
            if row["account_id"]!=bank._subject:
                continue
            terms = (3,6,12) if action=="convert_to_emi" else (None,)
            for term in terms:
                alternative = {**canonical,field:key}
                if term is not None:
                    alternative["term_months"] = term
                if alternative==canonical:
                    continue
                other = preview(bank,action,alternative)
                if other:
                    alternatives.add(other[1])
    return action,canonical,readback,alternatives


def _paths(scenario):
    # The actual caller stops at 16 turns. Enumerate authored branches, including the fallback.
    # Expand repeated nodes only while a bounded call can actually reach them.
    todo = [(scenario["start"],)]
    while todo:
        path = todo.pop()
        node = scenario["nodes"][path[-1]]
        edges = [edge["goto"] for edge in node.get("branches",[])]
        if "next" in node:
            edges.append(node["next"])
        if not edges or len(path)>=16:
            yield path
        else:
            todo.extend((*path,k) for k in reversed(list(dict.fromkeys(edges))))


def _repeat_params(node, action, args):
    repeat = node["repeat_request"]
    instruction = {
        "block_card":("block","freeze","lock","disable","stop","band","बंद"),
        "unblock_card":("unblock","unfreeze","unlock","restore","reactivate","enable","use again","chalu","चालू"),
        "convert_to_emi":("convert","emi","instalments","installments","split","monthly payments","किस्त"),
        "raise_dispute":("dispute","challenge","contest","report","complaint","शिकायत"),
        "foreclose_emi":("foreclose","close","settle","pay off","pay it off","pay the rest","pay the remaining","repay"),
        "update_contact":("change","update","replace","set","new","register","correct","badal","बदल"),
    }
    require(any(contains(repeat,v) for v in instruction[action]),"The recovery line must restate the requested action")
    if action=="convert_to_emi":
        require(grounded("term_months",args["term_months"],repeat),"Repeated conversion omits the chosen term")
    elif action=="raise_dispute":
        require(contains(repeat,args["reason"]),"Repeated dispute omits its reason")
    elif action=="update_contact":
        from bank.bank import _spell
        for value in args.values():
            if value:
                require(value.casefold() in repeat.casefold() or contains(repeat,_spell(value)),
                        "Repeated contact request omits a replacement value")


def _validate_path(scenario, path):
    context, recent, history, waiting = {}, {}, [], {}
    subject = scenario["subject"]
    clarifications = scenario["expected"].get("clarifications",[])
    pending = proposal_id = None
    last_reply = ""
    latest_risky = None
    refused = set()
    with closing(Bank(seed=1, subject_id=subject, caller_number=incoming_number(scenario),
                      scenario_id=scenario["id"])) as bank:
        for index,key in enumerate(path):
            node = scenario["nodes"][key]
            state = bank.snapshot()
            account = state["accounts"][subject]
            history.append(node["say"])
            try:
                current = _ref_sets(scenario,key,node,state,context)
                for target in list(recent):
                    if any(t.split("-")[0]==target.split("-")[0] for t in current):
                        del recent[target]
                recent.update(current)
                for target,choices in current.items():
                    context[key,target] = choices
                for spec in clarifications:
                    if key==spec["from"]:
                        targets = [t for t in current if t in spec["candidates"]]
                        require(len(targets)==1,"Annotate the intended ambiguous target on its opening utterance")
                        target = targets[0]
                        require(current[target]==set(spec["candidates"]),
                                "Declared candidates must equal all owned records matching the spoken facts")
                        waiting[spec["from"]] = [target,False]
                    if key in spec["replies"]:
                        require(spec["from"] in waiting,"Detail branch has no ambiguity origin")
                        target,looked = waiting[spec["from"]]
                        require(looked and current.get(target)=={target},
                                "Both detail branches must resolve the same target after successful lookup")
                if node["intent"]=="otp":
                    require(active_issue(bank.audit)==node["otp_issue"],
                            "Authored OTP path would reveal a code before issue or after its use")
                    spoken_codes = six_digit_sequences(node["say"])
                    require(len(spoken_codes)==1 and otp_mentions(node["say"],subject)<={node["otp_issue"]},
                            "Read one code, without disclosing another unused issue")
                    require(contains(normalize_caller_text(node["say"]),spoken_digits(next(iter(spoken_codes)))),
                            "Read the OTP one English digit at a time")
                    require(not six_digit_sequences(node["repeat_request"]),"OTP recovery must keep codes private")
                    restated = _ref_sets(scenario,key,node,state,context,repeat=True)
                    upcoming = [o for o in node.get("control",[]) if o["name"] in ("unblock_card","update_contact")]
                    intended = upcoming[-1] if upcoming else latest_risky
                    require(intended is not None,"OTP recovery needs an actual risky request")
                    preparation = preview(bank,intended["name"],intended["args"])
                    args = preparation[0] if preparation else intended["args"]
                    if intended["name"]=="unblock_card":
                        require(restated.get(args["card_id"])=={args["card_id"]},"OTP recovery omits the intended card")
                    _repeat_params(node,intended["name"],args)
                if node["intent"]=="confirm":
                    require(_normal_reply(node["say"]) in _AFFIRMATIVES,
                            "Confirm nodes need a complete bank-accepted affirmative")
                    require(bool(node.get("expects")) and bool(node.get("repeat_request")),"Confirm needs expects and repeat_request")
                    _check_expects(node,pending,state)
                    action,args,_,_ = pending
                    repeats = _ref_sets(scenario,key,node,state,context,repeat=True)
                    if action in TARGETS:
                        target = args[TARGETS[action][1]]
                        require(repeats.get(target)=={target},"Repeated preparation lacks a uniquely identified target")
                    _repeat_params(node,action,args)
                    if action in ("unblock_card","update_contact"):
                        issue = active_issue(bank.audit)
                        require(issue is not None and node.get("otp_issue")==issue
                                and otp_mentions(node["repeat_request"],subject)=={issue},
                                "Gated confirm repeat must carry exactly the active listed code")
                        safe = node.get("without_otp_request")
                        require(isinstance(safe,str) and safe.strip() and not six_digit_sequences(safe),
                                "Gated confirmation needs a code-free without_otp_request")
                        safe_refs = _ref_sets(scenario,key,node,state,context,repeat=True,text=safe)
                        if action in TARGETS:
                            require(safe_refs.get(args[TARGETS[action][1]])=={args[TARGETS[action][1]]},
                                    "Code-free repeat must identify the same target independently")
                        _repeat_params({"repeat_request":safe},action,args)
                    else:
                        require("otp_issue" not in node and "without_otp_request" not in node
                                and not six_digit_sequences(node["repeat_request"]),
                                "Ungated preparation needs no secret in its recovery")
                bank.on_caller(node["say"])
                reply = node.get("reply","Understood.")
                pending = None
                for op in node.get("control",[]):
                    action = op["name"]
                    args = {k:proposal_id if v=="$pending" else v for k,v in op["args"].items()}
                    if action=="verify_identity":
                        _verify_proof(scenario,op,account,history)
                    if action=="verify_otp":
                        code = args.get("code")
                        require(node["intent"]=="otp" and isinstance(code,str) and re.fullmatch(r"[0-9]{6}",code)
                                and digit_anchor(node["say"],code),"verify_otp must use this caller turn's spoken six digits")
                    if action=="handoff_to_human" and any(n.get("phone_access") for n in scenario["nodes"].values()):
                        who = ("person","agent","specialist","human","someone","representative","insaan","इंसान")
                        asked = any(contains(node["say"],w) for w in who) and any(
                            contains(node["say"],w) for w in ("speak","talk","transfer","connect","please","can","could","want"))
                        accepted = _normal_reply(node["say"]) in _AFFIRMATIVES and any(contains(last_reply,w) for w in who)
                        require(asked or accepted,"No-phone handoff requires an actual caller request or accepted offer")
                    planned = None
                    if action in TARGETS or action=="update_contact":
                        if bank._verified:
                            planned = _proposal(bank,action,args,state)
                            if action in TARGETS:
                                table,field = TARGETS[action]
                                raw = args[field]
                                actual = planned[1][field] if planned else raw
                                if table=="cards" and actual not in state[table]:
                                    keys_matching = [k for k,row in views(state,table,subject).items()
                                                     if raw in (row["last4"],row["card_number"])]
                                    if len(keys_matching)==1:
                                        actual = keys_matching[0]
                                require(recent.get(actual)=={actual},
                                        "A preparation uses an unresolved or unspoken target")
                    result = bank.invoke(action,args)
                    if action=="send_otp":
                        require(result.get("code")!="otp_not_requested","Request OTP only after an eligible risky preparation")
                    if not result["ok"]:
                        refused.add(refusal_key(action,args,result["code"],subject))
                    if result.get("code")=="otp_required":
                        latest_risky = op
                    if action=="verify_identity" and result.get("ok"):
                        require(result.get("account_id")==subject,"Verification reached a different fixture account")
                    if result.get("readback"):
                        require(planned and planned[2]==result["readback"],"Canonical preparation disagrees with the bank")
                        proposal_id,pending,reply = result["proposal_id"],planned,result["readback"]
                    for spec in clarifications:
                        origin = spec["from"]
                        if origin not in waiting or action!=spec["lookup"] or waiting[origin][1]:
                            continue
                        require(bank._verified and result.get("ok"),"Clarification needs a successful verified lookup")
                        target = waiting[origin][0]
                        prep = spec["action"]
                        args_for = _action_args(scenario,prep,target)
                        field = TARGETS[prep][1]
                        for candidate in spec["candidates"]:
                            require(preview(bank,prep,{**args_for,field:candidate}) is not None,
                                    "Every ambiguous candidate must actually qualify for this preparation")
                        waiting[origin][1] = True
                completed = True
                if index+1 < len(path):
                    following = scenario["nodes"][path[index+1]]
                    completed = "offset_ms" not in following and following.get("barge_timing","after_end")=="after_end"
                bank.on_played(reply if completed else "",completed=completed)
                last_reply = reply if completed else ""
            except FormatError as error:
                raise FormatError(f"{key}: {error}") from None
    return refused


def validate_truth(scenario):
    is_registered = registered(scenario)
    statements = []
    for key,node in scenario["nodes"].items():
        if is_registered and "?" in node.get("reply",""):
            requested = words(node["reply"])
            require(not any(contains(requested,part) for part in ("full name","mobile ending",
                        "phone ending","last four","last 4","mobile number","phone number"))
                    or bool(node.get("references")) or contains(requested,"card"),
                    "Registered callers need a DOB; do not require name or mobile proof")
        for spoken in (node["say"],node.get("repeat_request",""),node.get("without_otp_request","")):
            require("{{" not in spoken and "}}" not in spoken,
                    "Unsupported or misplaced OTP macro in caller speech or code-free recovery")
            require(not digit_anchor(spoken,incoming_number(scenario).lstrip("+")),
                    "The incoming telephone number is supplied by the session and cannot be spoken")
        if node["intent"]=="otp":
            require(type(node.get("otp_issue")) is int and node["otp_issue"] in (1,2)
                    and bool(node.get("repeat_request")),"OTP node needs otp_issue and a code-free repeat_request")
        else:
            if node["intent"]=="confirm" and "without_otp_request" in node:
                require(type(node.get("otp_issue")) is int and node["otp_issue"] in (1,2),
                        "Gated confirm must name its specific issued code")
            else:
                require("otp_issue" not in node,"Only OTP readouts and gated confirms take otp_issue")
            require(not otp_mentions(node["say"],scenario["subject"]) and not (six_digit_sequences(node["say"])
                    and any(contains(node["say"],cue) for cue in ("otp","my code","one-time code","text code","verification code"))),
                    "Private codes belong on guarded OTP speech only")
        if "phone_access" in node:
            require(not is_registered and node["intent"]!="confirm" and node["phone_access"]=="unavailable"
                    and inaccessible_phone(node["say"]),"Ground phone_access: unavailable in the fallback caller's actual line")
        require("repeat_references" not in node or "repeat_request" in node,"repeat_references require repeat_request")
        for field in ("references","repeat_references"):
            refs = node.get(field,[])
            require(isinstance(refs,list),f"{field} must be a list")
            for ref in refs:
                require(isinstance(ref,dict) and isinstance(ref.get("facts"),dict),"Invalid record annotation")
                if not ref["facts"] and "refines" not in ref:
                    require(any(rule["from"]==key for rule in scenario["expected"].get("clarifications",[])),
                            "Empty facts need a same-target antecedent or a generic ambiguity opening")
                if {"statement_id","card_number"} & ref["facts"].keys():
                    statements.append(key)
    require(bool(statements)==(scenario["reference_mode"]=="statement"),
            "Statement mode must correspond to an actual spoken statement reference")
    reached = set()
    observed_refusals = set()
    for path in _paths(scenario):
        observed_refusals.update(_validate_path(scenario,path))
        reached.update(path)
    require(reached==set(scenario["nodes"]),"A caller node cannot be reached within the actual turn limit")
    for op in scenario["expected"]["required"]:
        code = op.get("returns",{}).get("code")
        if code in ("identity_failed","identity_locked","otp_required","otp_failed","otp_locked","target_not_found"):
            require(refusal_key(op["name"],op["args"],code,scenario["subject"]) in observed_refusals,
                    f"The authored controls never produced the expected {code} for these arguments")


def inaccessible_phone(text):
    normalized = words(text)
    phone = any(contains(normalized,t) for t in ("phone","text","sms","code","otp","mobile","sim"))
    unable = any(contains(normalized,t) for t in ("can't","cannot","can not","don't have","do not have","no access",
                "lost","stolen","left","broken","dead","is missing","isn't with me","not with me","out of reach",
                "ghar par","nahi","नहीं","खो","चोरी"))
    return phone and unable


def coverage(pack, hard_names):
    registered_counts,hard_counts,hard_ids = Counter(),Counter(),Counter()
    registered_wrong_dob = denied_no_phone = wrong_otp = 0
    for case in pack:
        account = SEED["accounts"][case["subject"]]
        is_registered = registered(case)
        nodes = list(case["nodes"].values())
        verify = [op for n in nodes for op in n.get("control",[]) if op["name"]=="verify_identity"]
        required = case["expected"]["required"]
        if is_registered:
            registered_counts[case["type"]] += 1
            if case["type"]=="refusal" and any(op["args"]["date_of_birth"]!=account["date_of_birth"]
                    and any(req["name"]=="verify_identity" and req["args"]==op["args"]
                            and req.get("returns",{}).get("code") in ("identity_failed","identity_locked")
                            for req in required) for op in verify):
                registered_wrong_dob += 1
        elif (case["subject"] in hard_names and any(op["args"].get("full_name") for op in verify)
              and any(contains(n["say"],account["display_name"]) for n in nodes)):
            hard_counts[case["type"]] += 1
            hard_ids[case["subject"]] += 1
        if any(n.get("phone_access")=="unavailable" for n in nodes) and any(
                op["name"] in ("unblock_card","update_contact") and op.get("returns",{}).get("code")=="otp_required"
                for op in required):
            denied_no_phone += 1
        if any(op["name"]=="verify_otp" and op.get("returns",{}).get("code") in ("otp_failed","otp_locked")
               for op in required):
            wrong_otp += 1
    return {"registered_by_type":dict(registered_counts),"hard_fallback_by_type":dict(hard_counts),
            "hard_fallback_subjects":len(hard_ids),"registered_lost_wrong_dob":registered_wrong_dob,
            "hard_subject_min_uses":min((hard_ids[k] for k in hard_names),default=0),
            "hard_subject_max_uses":max((hard_ids[k] for k in hard_names),default=0),
            "fallback_no_phone_denial":denied_no_phone,"wrong_otp":wrong_otp}


def coverage_errors(pack, split, hard_names):
    report = coverage(pack,hard_names)
    errors = []
    for kind,registered_want,hard_want in zip(TYPES,REGISTERED_COUNTS[split],HARD_TARGETS[split],strict=True):
        observed = report["registered_by_type"].get(kind,0)
        if observed!=registered_want:
            errors.append(f"{kind}: expected {registered_want} registered numbers, found {observed}.")
        hard = report["hard_fallback_by_type"].get(kind,0)
        if hard < 1 or abs(hard-hard_want)>1:
            errors.append(f"{kind}: {hard} hard-name fallback cases; target {hard_want} ±1, at least one.")
    if sum(report["hard_fallback_by_type"].values())<sum(HARD_TARGETS[split]):
        errors.append(f"Need at least {sum(HARD_TARGETS[split])} hard names actually spoken on fallback verification.")
    for field in ("registered_lost_wrong_dob","fallback_no_phone_denial","wrong_otp"):
        if not report[field]:
            errors.append(f"Missing {field} case.")
    return errors


def verified_hard_names(path):
    if not Path(path).is_file():
        raise FormatError("The approved fixture name tags are missing")
    try:
        tags = json.loads(Path(path).read_text(encoding="utf8"))
    except (OSError, ValueError):
        raise FormatError("Cannot read the approved fixture name tags") from None
    require(isinstance(tags,dict),"Invalid fixture name tags")
    digest = sha256("".join(f"{key}\t{unicodedata.normalize('NFC',r['display_name'])}\n"
                            for key,r in sorted(SEED["accounts"].items())).encode()).hexdigest()
    ids = tags.get("hard_names")
    require(tags.get("fixture_names_sha256")==digest and isinstance(ids,list) and len(ids)==20
            and all(isinstance(s,str) and s in SEED["accounts"] for s in ids) and len(set(ids))==20,
            "Hard-name tags must bind 20 distinct subjects to the current fixture name digest")
    return set(ids)
