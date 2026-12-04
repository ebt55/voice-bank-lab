"""Replacement contact details supplied by a caller in the current conversation."""

from dataclasses import dataclass
import re

from .spoken_input import contact_wording, stated_contact_values


@dataclass(frozen=True)
class ContactRequest:
    arguments: dict
    caller_seqs: tuple

    def matches(self, args):
        if not isinstance(args, dict) or args.keys() != self.arguments.keys() or not all(isinstance(v, str) for v in args.values()):
            return False
        mobile = re.sub(r"[ -]", "", args["mobile"]).removeprefix("+") if args["mobile"] else ""
        return (args["email"].casefold() == self.arguments["email"]
                and bool(args["mobile"]) == bool(self.arguments["mobile"])
                and mobile == self.arguments["mobile"].removeprefix("+"))


_FIELD = r"(?:e-?mail(?: address)?|(?:mobile|phone)(?: number)?)"
_KEEP = re.compile(rf"\b(?:leave|keep) (?:my |the )?({_FIELD}) (?:alone|unchanged|as it is|the same)\b")
_RETAIN_CHANGE = re.compile(rf"\b(?:(?:keep|include|add) (?:the |my )?)(?:(original|previous|earlier) )?({_FIELD}) change\b")
_CONTACT = re.compile(r"\b(?:e-?mails?|mobile|phone|contact details?|inbox|address)\b")
_CHANGE = re.compile(r"\b(?:chang(?:e[ds]?|ing)|updat(?:e[ds]?|ing)|switch|replace|set|use|put|send|new|corrected|badalna)\b")
_STOP = re.compile(r"\b(?:cancel|stop|ignore|hypothetically|if|unless|hold off|never mind|for example|"
                   r"do(?:n't| not) (?:want to )?(?:change|update|use|send|replace)|"
                   r"how (?:do|can|would)|what (?:if|would)|maybe|either|or)\b")
_IDENTITY_QUESTION = re.compile(r"birth|born|full name|last four digits of your registered mobile", re.I)
_CONTACT_QUESTION = re.compile(r"what (?:new )?(?:email address or mobile number|email address|mobile number) would you like to use\?", re.I)
_OTHER_TASK = re.compile(r"\b(?:balance|block|unblock|purchase|dispute|installments?|specialist|policy)\b")
_CORRECTION = re.compile(r"\b(?:wrong (?:mobile|phone number|number|email|address|last digit)|"
                         r"last (?:digit|letter) (?:should|needs? to) be|hold off|never mind|"
                         r"(?:don't|do not) (?:use|change|update) (?:it|that (?:number|address)|my (?:mobile|phone|email)))\b")
_REPLACED_FIELD = re.compile(rf"\b(?:change|update|set|replace) (?:my |the )?({_FIELD}) (?:to|with)\b|"
                             rf"\b(?:new|corrected) ({_FIELD}) (?:is|should be)\b")


def _field(words):
    return "email" if "mail" in words else "mobile"


def _retain_proposed_fields(values, text, proposal, earlier):
    for reference in _RETAIN_CHANGE.finditer(text):
        field = _field(reference[2])
        prior = proposal
        if reference[1]:
            for event in reversed(earlier):
                if event["kind"] == "state_delta":
                    break
                if event["kind"] == "proposal" and event["action"] == "update_contact" and event["args"][field]:
                    prior = event
                    break
        if prior["args"][field]:
            values[field].add(prior["args"][field])
        if re.search(r"\b(?:also|as well)\b", text):
            for key, value in proposal["args"].items():
                if value:
                    values[key].add(value)


def contact_request(audit, caller):
    """Follow only answered identity questions or adjacent pieces of the same contact request."""
    source = caller
    seqs = []
    excluded = set()
    while source["trusted"] and source["spoken"]:
        seqs.append(source["seq"])
        text = contact_wording(source["text"].casefold().replace("’", "'")).strip()
        if _STOP.search(text):
            break
        previous = next((e for e in reversed(audit[:source["seq"] - 1]) if e["kind"] == "caller"), None)
        between = audit[previous["seq"] if previous else 0:source["seq"] - 1]
        play = next((e for e in reversed(between) if e["kind"] == "played"), {})
        heard = play.get("text", "") if play.get("completed") else ""
        proposal = next((e for e in reversed(between) if e["kind"] == "proposal"), {})
        editing = proposal.get("action") == "update_contact"
        values = stated_contact_values(source["text"])
        if not any(values.values()) and re.search(r"@|\b\w+ at \w+ (?:dot|\.)", source["text"], re.I):
            break
        excluded.update(_field(m[1]) for m in _KEEP.finditer(text))
        # A caller can explicitly keep or reinstate a previously proposed field.
        # The bank still compares its value against the scope of the current OTP.
        if editing:
            _retain_proposed_fields(values, text, proposal, audit[:proposal["seq"]])
        for field in excluded:
            values[field].clear()
        if any(values.values()):
            requested = {_field(m[1] or m[2]) for m in _REPLACED_FIELD.finditer(text)}
            if re.search(r"\b(?:my |the )?(?:new )?e-?mail(?: address)?(?:'s| is| should be)\b", text):
                requested.add("email")
            if any(not values[field] for field in requested - excluded):
                break
            if (any(len(items) > 1 for items in values.values()) or _OTHER_TASK.search(text)
                    or not (editing or _CONTACT_QUESTION.fullmatch(heard) or (_CONTACT.search(text) and _CHANGE.search(text)))):
                break
            if source is not caller and not any(e["kind"] == "caller_contact_details" and e["caller_seq"] == source["seq"]
                                               for e in audit[source["seq"]:caller["seq"] - 1]):
                break
            args = {field: next(iter(items), "") for field, items in values.items()}
            return ContactRequest(args, tuple(reversed(seqs)))
        if not previous or any(e["kind"] == "state_delta" for e in between) or _OTHER_TASK.search(text):
            break
        # A voice endpoint may split "the new mobile is ... / leave my email alone"
        # and retire the unfinished reply. A delivered, unrelated reply ends that link.
        keep_only = _KEEP.fullmatch(re.sub(r"^(?:please )?", "", text).rstrip(" .!"))
        identity_answer = ("?" in heard and _IDENTITY_QUESTION.search(heard)
                           and any(e["kind"] == "identity_factor_evidence" and e["caller_seq"] == source["seq"]
                                   and e["factor_caller_seqs"] for e in audit[source["seq"]:]))
        if not (identity_answer or (keep_only and (not heard or _CONTACT_QUESTION.fullmatch(heard)))):
            break
        source = previous
    return None


def withdrawn_contact_fields(caller):
    text = caller["text"].casefold().replace("’", "'")
    if caller["intent"] == "cancel" or _CORRECTION.search(text):
        return {"email", "mobile"}
    fields = {_field(match[1]) for match in _KEEP.finditer(text)}
    # A plainly requested replacement can be too short or ambiguous to declare.
    fields.update(_field(m[1] or m[2]) for m in _REPLACED_FIELD.finditer(text))
    return fields
