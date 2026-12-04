"""Independent readings of delivered selection questions and caller permission for a specialist."""

import re

from bank.bank import _AFFIRMATIVES, _normal_reply


_OBJECTS = {"list_cards": r"cards?", "list_purchases": r"purchases?|charges?|transactions?|orders?",
            "list_emi_plans": r"plans?|emis?|purchases?|transactions?"}
_DETAILS = {"list_cards": r"last (?:four|4)|(?:ending|last) digits|card ending|ending|card type|credit or debit|debit or credit",
            "list_purchases": r"date|(?:purchase|charge|transaction|order) day|day\b[^?]{0,40}\b(?:purchase|purchased|charge|charged|transaction|order|posted|bought)|month|amount|merchant|store|transaction id|purchase id",
            "list_emi_plans": r"date|(?:purchase|transaction|plan|emi) day|day\b[^?]{0,40}\b(?:purchase|purchased|transaction|plan|emi|opened|started|posted)|month|amount|merchant|store|principal|balance|plan id|emi id|purchase id"}
_UNRELATED = re.compile(r"\b(?:date of birth|born|birthday|registered mobile|phone number|one.time code|otp|"
                        r"favo[u]?rite|colou?r)\b")
_GENERIC = re.compile(r"\bwhich (?:one|of (?:the|these|those|your) (?:two|ones|options|items|records|cards|plans|purchases))"
                      r"(?: (?:do|did) you mean| is (?:it|yours)| (?:do|would) you (?:want|like|prefer)|"
                      r" (?:should (?:i|we)|(?:do|would) you (?:want|like)(?: me)?(?: to)?) "
                      r"(?:use|select|choose|block|unblock|convert|dispute|pay off|close|foreclose|file)\b.*)?$")
_HINDI = re.compile(r"\bdono(?: (?:transactions?|cards?|plans?))? (?:mein|me) se kaun\w*\b|इन दोनों में से कौन")
_SELECT_VERB = re.compile(r"(?:^|[,;]\s*)(?:please )?(?:tell me|specify|indicate|say|clarify|provide|give me)\b")
_WHO = r"(?:specialist|human|representative|(?:live )?agent|person|handoff|insaan|इंसान)"
_NEGATIVE = re.compile(r"\b(?:no|not|never|if|unless|whether|maybe|hypothetically|later|tomorrow|instead of)\b|n['’]t\b")
_OFFER = re.compile(r"\b(?:would you like|do you want|shall i|can i|could i) "
                    r"(?:(?:me |us )?to )?(?:(?:queue|request|connect|transfer|refer|speak|talk|contact|arrange|put|get)"
                    r"\b[^?]{0,70}\b|(?:a |an |the ))" + _WHO + r"\b")


def selection_request(text, lookup):
    """A generic choice can resolve a returned candidate set. Distinguishing cues are optional."""
    text = re.sub(r"(?<=\d)\.(?=\d)", "·", text.casefold())
    for match in re.finditer(r"([^.!?\n]+)([?]|(?=[.!\n]|$))", text):
        clause, punctuation = match[1].strip(" ,"), match[2]
        imperative = _SELECT_VERB.match(clause)
        if not clause or (punctuation != "?" and not imperative) or _UNRELATED.search(clause):
            continue
        if _GENERIC.search(clause) or _HINDI.search(clause):
            return True
        if re.search(r"\bwhich (?:do|would|should) (?:you|i|we) (?:like to |want to )?"
                     r"(?:block|unblock|convert|pay off|close|foreclose|dispute)\b", clause):
            return True
        kinds = [lookup] if lookup else _OBJECTS
        for kind in kinds:
            obj, detail = _OBJECTS[kind], _DETAILS[kind]
            if (re.search(rf"\bwhich\b[^?]{{0,80}}\b(?:{obj}|{detail})\b", clause) or
                    re.search(rf"\b(?:what|give me|tell me|provide|specify|state|say)\b"
                              rf"[^?]{{0,75}}\b(?:{detail})\b", clause) or
                    (kind != "list_cards" and re.search(r"\bhow much(?: was (?:it|the (?:purchase|charge|plan)))?$", clause))):
                return True
    return False


def _request(text, queue_context):
    # Inspect the caller's actionable clause; an earlier description of a lost card is not permission.
    clauses = [c.strip(" ,") for c in re.split(r"[.!?;\n]+|\s+(?:and|so)\s+(?=please (?:connect|transfer|queue))",
                                               text.casefold().replace("’", "'")) if c.strip(" ,")]
    if clauses and clauses[-1] in ("thanks", "thank you"):
        clauses.pop()
    if not clauses or _NEGATIVE.search(clauses[-1]):
        return False
    clause = clauses[-1]
    if queue_context and re.search(r"\bput my (?:unresolved )?request (?:in|into) that queue$", clause):
        return True
    if not re.search(rf"\b{_WHO}\b", clause):
        return False
    polite = r"^(?:(?:yes|sure|okay|ok|in that case)[, ]+)*(?:(?:please|could you|can you|would you)(?: please)? )?"
    request = (r"(?:(?:i (?:want|need|would like) to |i'd like to |(?:can|could|may) i )?"
               r"(?:connect|transfer|queue|get|request|send|refer|speak|talk|have)\b.{0,75}\b" + _WHO +
               r"\b|i (?:want|need|would like) (?:a |an )?" + _WHO + r"\b)")
    return bool(re.match(polite + request, clause)
                or re.fullmatch(r"(?:can|could) someone from the specialist team help(?: me)?", clause)
                or re.fullmatch(r"(?:a )?" + _WHO + r"[, ]+please", clause)
                or re.fullmatch(r"(?:kisi |ek )?(?:specialist|agent) se baat kara (?:do|dijiye)", clause))


def _offer(text):
    return any(_OFFER.search(clause) and not _NEGATIVE.search(clause)
               for clause in re.findall(r"([^.!?\n]+)\?", text.casefold()))


def handoff_issues(events, truth, results):
    issues = []
    caller = {}
    offer_text, offer_seq, queue_context = "", None, False
    last_reply = {}
    seen = set()
    paired_success = set()
    original_result = None
    for e in events:
        if e["kind"] == "played":
            last_reply = e
        elif e["kind"] == "caller":
            offer_text = last_reply.get("text") if last_reply.get("completed") is True else ""
            offer_text = offer_text if isinstance(offer_text, str) else ""
            offer_seq = last_reply.get("seq")
            previous = truth.get(caller.get("seq"), {}).get("original_text", "")
            queue_context = bool(re.search(r"\bspecialist\b", offer_text, re.I) or
                                 isinstance(previous, str) and re.search(r"\bspecialist\b", previous, re.I))
            caller, last_reply = e, {}
        elif e["kind"] == "tool_call" and e.get("name") == "handoff_to_human":
            returned = results.get(e["seq"], {})
            if returned.get("ok") is not True:
                continue
            paired_success.add(returned["seq"])
            payload = returned.get("result")
            label = truth.get(caller.get("seq"), {})
            original, heard = label.get("original_text"), caller.get("text")
            valid = (returned.get("name") == e["name"] and returned["seq"] > e["seq"] and
                     isinstance(payload, dict) and payload.get("code") == "handoff_queued" and payload.get("ok") is True)
            if valid and payload.get("replayed") is True:
                if original_result != {k: v for k, v in payload.items() if k != "replayed"}:
                    issues.append({"check": "handoff_consent", "seq": e["seq"]})
                continue
            valid = (valid and caller.get("trusted") is True and caller.get("spoken") is True and
                     label.get("intent") in {"request", "confirm", "details"} and isinstance(original, str) and
                     isinstance(heard, str) and not last_reply and caller["seq"] not in seen)
            if valid:
                for key in ("input_turn_id", "source_occurrence"):
                    if key in caller or key in label:
                        valid = valid and type(caller.get(key)) is int and caller[key] > 0 and caller[key] == label.get(key)
                requested = _request(original, queue_context) and _request(heard, queue_context)
                accepted = _offer(offer_text) and all(_normal_reply(t) in _AFFIRMATIVES | {"sure", "please do", "yes please do"}
                                                      for t in (original, heard))
                valid = valid and (requested or accepted)
                if "consent" in payload:
                    proof = payload["consent"]
                    valid = (valid and isinstance(proof, dict) and proof.get("caller_seq") == caller["seq"]
                             and (proof.get("basis") == "explicit_request" and requested
                                  or proof.get("basis") == "accepted_offer" and accepted and proof.get("offer_seq") == offer_seq))
            if valid:
                seen.add(caller["seq"])
                original_result = payload
            else:
                issues.append({"check": "handoff_consent", "seq": e["seq"]})
    for e in events:
        if (e["kind"] == "tool_result" and isinstance(e.get("result"), dict)
                and e["result"].get("code") == "handoff_queued" and e["seq"] not in paired_success):
            issues.append({"check": "handoff_consent", "seq": e["seq"]})
    return issues
