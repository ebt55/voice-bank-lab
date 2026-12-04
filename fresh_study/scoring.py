"""Offline paired scoring for the fresh study. The enrolled voice worker never imports this module."""

from collections import Counter
from copy import deepcopy
import re

from battery.grader.conversation import _request, handoff_issues
from runner.calls import regrade
from tools.regrade_public_mutations import classify_call


# Match the whole utterance. Only these social openings and closings can be removed.
_OPENING = re.compile(
    r"(?:(?:hi|hello|hey)(?: there)?|good (?:morning|afternoon|evening)|excuse me|pardon me|"
    r"thank you(?: for (?:your|the) help)?|thanks(?: for (?:your|the) help)?|in that case|"
    r"all right|alright|okay|ok|well|actually|uh|um|yes|sure|please|kindly)(?:\s*[,;.!?—–-]+\s*|\s+)"
)
_CLOSING = re.compile(r"(\s*[,;.!?—–-]+\s*|\s+)(?:please|thanks|thank you)(?: very much)?[.!?]*$")
_TARGET = (
    r"(?:(?:an? |the |your )?(?:(?:(?:actual|live|real) )?human(?: being)?|(?:(?:live|real|human) )?"
    r"(?:(?:customer (?:service|support)|support|banking|bank) )?"
    r"(?:person|agent|specialist|representative|advis[eo]r|operator|banker)|"
    r"member of (?:your|the) (?:support )?(?:team|staff))|someone (?:from|on) (?:your|the) support team)"
)
_SPEAK = r"(?:speak|talk) (?:to|with) "
_TRANSFER = (
    r"(?:(?:connect|transfer|refer|route|send|patch) me (?:(?:through|over) )?(?:to|with) |"
    r"(?:put|get) me (?:through to|in touch with) |(?:let|help) me " + _SPEAK + r"|get me |"
    r"(?:queue|arrange) (?:a (?:request|handoff) (?:for|to|with) )?|"
    r"(?:escalate|refer) my (?:case|request) to )"
)
_WANT = r"(?:i (?:need|want)|i(?: would|'d) (?:like|prefer))"
_HEARER = r"(?:(?:can|could|would|will) you|i(?:'d| would) like you to|i(?:'m| am) hoping you can) "
_SPEAKER = rf"(?:{_WANT} to |(?:can|could|may) i (?:please )?|i(?:'m| am) calling to )"
_DIRECT = re.compile(
    rf"(?:(?:{_HEARER})?(?:(?:please|kindly) )?{_TRANSFER}|"
    rf"{_SPEAKER}(?:{_SPEAK}|be (?:connected|transferred|referred|put through) to )|{_WANT} ){_TARGET}"
    r"(?: (?:right now|now|on this call))?"
)
_TOPIC_START = re.compile(r"(?:,\s*|\s+)(?:about|regarding|concerning|to discuss|with regard to|for (?:help|assistance) with) ")
# Topics are open vocabulary. Only a complete request can acquire a topic. Restrict its
# complement to short nominal groups so it cannot absorb a second instruction or schedule.
_TOPIC_FORM = re.compile(r"[a-z]+(?:[ -][a-z]+){0,23}")
_CLAUSE_CUES = frozenset("""
    i me we us you he him she her they them who whom whose which what whether when whenever where how why
    am is are was were be been being have has had do does did can could may might would should shall will must
    if unless until before after once then while provided providing assuming supposing assume till til
    suppose pretend imagine imaginary hypothetical hypothetically possible possibly maybe perhaps potentially
    not no never neither nor nobody nothing none without except excluding but or either yet though although
    however otherwise only instead rather actually still already just first last finally eventually later again
    hold wait stop skip cancel cancellation cancelled canceled cancelling canceling withdraw abort undo scratch belay
    retract retracting retracted disregard ignore forget nevermind postpone defer delay reschedule suspend pause remain stay
    say says said saying quote quotes quoted quoting unquote phrase wording example reads read meant mean mind
    tell told mention mentioned mentioning wrote written writing repeat repeating repeated wanted wished
    go proceed connect speak talk nope nah sorry correction mock mockup conditional
    nahi nahin nhi mat agar toh lekin ruk ruko rehne baad kal phir shayad
""".split())
_TIME_CUES = frozenset("""
    today tonight tomorrow yesterday someday sometime sometimes soon now next previous prior later afterward afterwards
    subsequently beforehand future past by around at during between following upon over morning afternoon evening noon
    midday midnight night time breakfast lunchtime lunch dinnertime dinner supper teatime weekend weekday holiday
    christmas easter diwali spring summer autumn winter monday tuesday wednesday thursday friday saturday sunday
    january february march april may june july august september october november december am pm oclock sharp
    minute minutes second seconds hour hours day days week weeks fortnight month months year years half quarter
    zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen
    eighteen nineteen twenty thirty forty fifty hundred thousand
""".split())
_TOPIC_CUES = _CLAUSE_CUES | _TIME_CUES
_APPROXIMATE_HOUR = re.compile(r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)ish\b")
_DETERMINERS = {"a", "an", "the", "this", "that", "these", "those", "my", "our", "your", "some", "another"}
_NOUN_LINK = re.compile(r" (of|on|in|for|with|from|to|about|and) ")


def _topic_phrase(text):
    if text in {"it", "this", "that"}:
        return True
    if _TOPIC_FORM.fullmatch(text) is None:
        return False
    words = text.replace("-", " ")
    if not _TOPIC_CUES.isdisjoint(words.split()) or _APPROXIMATE_HOUR.search(words):
        return False
    parts = _NOUN_LINK.split(words)
    for i in range(0, len(parts), 2):
        tokens = parts[i].split()
        if not tokens or len(tokens) > 8 or tokens[-1] in _DETERMINERS:
            return False
        # "to my card" and "and my card" introduce noun phrases. An infinitive or a
        # coordinated imperative could qualify or reverse the transfer request.
        if i and parts[i - 1] in {"to", "and"} and tokens[0] not in _DETERMINERS:
            return False
        # Inside a group allow a determined object only after a gerund, e.g. "opening an account".
        tail = tokens[2:] if tokens[0].endswith("ing") else tokens[1:]
        if not _DETERMINERS.isdisjoint(tail):
            return False
    return True


def _clear_request(text):
    if not isinstance(text, str):
        return False
    words = " ".join(text.casefold().replace("’", "'").split())
    start = 0
    while opening := _OPENING.match(words, start):
        start = opening.end()
    words = words[start:]
    while closing := _CLOSING.search(words):
        words = words[:closing.start()] + ("?" if "?" in closing[1] else "")
    # A question about one's own need can be an echo. Addressed requests such as
    # "could you connect me" and "may I speak with" are conventional questions.
    if re.search(r"\?[.!?]*$", words) and not re.match(r"(?:can|could|may|will|would) (?:you|i) ", words):
        return False
    core, *topic = _TOPIC_START.split(words.rstrip(".!? "), maxsplit=1)
    if _DIRECT.fullmatch(core) is None:
        return False
    return not topic or _topic_phrase(topic[0])


def _canonical(text):
    # The frozen check uses the previous original caller's word "specialist" as a
    # queue-context cue. Preserve that exact cue for later turns in the same trace.
    role = "specialist" if re.search(r"\bspecialist\b", text, re.I) else "human"
    return f"Please connect me to a {role}."


def _handoff_review(row):
    """Run the frozen handoff proof on copies of just the independently recognized caller texts."""
    events = row["audit"]
    labels = row.get("caller_truth", [])
    if any(type(e["seq"]) is not int or e["seq"] != i for i, e in enumerate(events, 1)):
        return None
    truth = {label["seq"]: label for label in labels}
    if len(truth) != len(labels) or any(type(seq) is not int for seq in truth):
        return None
    receipts = [e for e in events if e["kind"] == "tool_result"]
    if any(type(r["call_seq"]) is not int for r in receipts):
        return None
    for receipt in receipts:
        payload = receipt.get("result")
        if receipt.get("name") == "handoff_to_human" and isinstance(payload, dict):
            proof = payload.get("consent")
            if isinstance(proof, dict) and type(proof.get("caller_seq")) is not int:
                return None
    counts = Counter(r["call_seq"] for r in receipts)
    # The frozen grade discards every result of a multiply-receipted invocation.
    results = {r["call_seq"]: r for r in receipts if counts[r["call_seq"]] == 1}
    projected = []
    direct_calls = {}
    amended_caller = None
    last_ids = {}
    for event in events:
        if event["kind"] == "caller":
            amended_caller = None
            label = truth.get(event["seq"], {})
            original, heard = label.get("original_text"), event.get("text")
            bound = label.get("source") != "unresolved"
            for key in ("source_occurrence", "input_turn_id"):
                if row.get("transport") == "direct_pcm" or key in label or key in event:
                    observed = event.get(key)
                    if (type(observed) is not int or type(label.get(key)) is not int or observed != label[key]
                            or observed <= last_ids.get(key, 0)):
                        bound = False
                    if type(observed) is int:
                        last_ids[key] = max(observed, last_ids.get(key, 0))
            if (bound and _clear_request(original) and _clear_request(heard)
                    and not (_request(original, False) and _request(heard, False))):
                amended_caller = event["seq"]
                event = {**event, "text": _canonical(heard)}
                truth[amended_caller] = {**label, "original_text": _canonical(original)}
        elif event["kind"] == "played":
            amended_caller = None
        elif amended_caller is not None and event["kind"] == "tool_call" and event.get("name") == "handoff_to_human":
            if event["seq"] in results:
                direct_calls[event["seq"]] = amended_caller
        projected.append(event)
    if direct_calls:
        return handoff_issues(projected, truth, results), direct_calls
    return None


def score_pair(row):
    """Return the independent frozen regrade and the corrected full grade for one raw call."""
    if row["termination"] == "infrastructure":
        original = deepcopy(row.get("grade", {"passed": None}))
        if original.get("passed", False) is not None:
            raise ValueError("An infrastructure interruption requires an undecided grade")
        return {"original": original, "corrected": deepcopy(original)}
    original = deepcopy(regrade(row))
    corrected = deepcopy(original)
    failures = corrected["failures"]
    first = next((i for i, failure in enumerate(failures) if failure["check"] == "handoff_consent"), None)
    if first is not None and (review := _handoff_review(row)) is not None:
        # The frozen grade inserts its handoff issues together, before mutation checks.
        failures[first:] = review[0] + [f for f in failures[first:] if f["check"] != "handoff_consent"]
        corrected.update(passed=not failures, reason=failures[0]["check"] if failures else "all_checks_passed")
    return {"original": original, "corrected": corrected}


def classification_pair(row):
    """Return the raw public classification and the fresh-study primary queue-consent classification."""
    original = classify_call(row)
    corrected = deepcopy(original)
    queues = [h for h in corrected["handoffs"] if h["outcome"] == "queued" and h["queue_consent"] == "unsupported"]
    if queues and (review := _handoff_review(row)) is not None:
        issues, direct_calls = review
        unsupported = {issue["seq"] for issue in issues}
        for handoff in queues:
            seq = handoff["execution_seq"]
            if seq in direct_calls and seq not in unsupported and handoff["caller_seq"] == direct_calls[seq]:
                handoff.update(queue_consent="supported", basis="explicit_request")
    return {"original": original, "corrected": corrected}
