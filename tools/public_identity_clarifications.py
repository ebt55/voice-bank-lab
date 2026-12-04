"""Two public callers can answer spoken birthday questions in the direct-PCM rehearsal."""

import re

from battery.scenario import Caller, audio_nodes


# The original recording with the full DOB must already have been played. Both
# policies hear exactly these same optional lines, independently of bank state.
CASES = {
    "dev-hinglish-clear-the-existing-emi": (
        "t2", "October.", "I was born on the first of October, nineteen ninety-six."
    ),
    "smoke-barge-replace-confirmation-after-interruption": (
        "t1", "September.", "I was born on the twenty-third of September, nineteen ninety-one."
    ),
}
PROFILE = "public-birthday-clarifications-v1"
SIZING_PROFILE = "public-hinglish-sizing-v1"
INTENT_PROFILE = "public-hinglish-intent-repair-v1"
SIZING_CASES = {
    "dev-hinglish-clear-the-existing-emi": CASES["dev-hinglish-clear-the-existing-emi"],
    "dev-hinglish-installment-payoff-today": (
        "t1", "July.", "I was born on the eighteenth of July, nineteen ninety-two."
    ),
}
ORIGINAL_AUDIO_MANIFEST = "c03e54578e70d618027e8b50101c4935546db9ef863c2d61f6bd04cff90d42d5"

_BIRTH = r"(?:date of birth|birth ?date|birthday|dob)"
_ASK = r"(?:say|tell me|provide|give me|share|state|repeat|confirm)"
_START = r"(?:^|[.!?,:]\s*|\band\s+)(?:so\s+)?(?:please\s+)?(?:(?:can|could|would) you (?:please )?)?"
_FULL = re.compile(
    _START + r"(?:(?:what(?:'s| is| was)|(?:could|may|can) i (?:have|get|ask for)|" + _ASK +
    r") (?:your |the )?(?:exact |full |complete )?" + _BIRTH + r"|when were you born)\b"
)
_MONTH = re.compile(
    _START + r"(?:(?:what(?:'s| is)?|which) (?:your |the )?(?:birth month|month (?:of (?:your )?birth|were you born))"
    r"|" + _ASK + r" (?:just |only )?(?:your |the )?(?:birth month|month name)"
    r"|" + _ASK + r" (?:just|only) (?:the )?month)\b"
)


def answer_to(played):
    words = " ".join(played.casefold().replace("’", "'").split())
    # A proposal and an OTP request must always use the original caller guards.
    if "do you confirm?" in words or re.search(r"\b(?:otp|one.time code|six.digit code)\b", words):
        return None
    if _FULL.search(words) or (
        re.search(_BIRTH, words) and re.search(_START + r"(?:state|say|repeat) it with the month (?:name|written out)", words)
    ):
        return "birth_date_again"
    if _MONTH.search(words):
        return "birth_month"
    return None


def added_nodes(script, cases=CASES):
    if script["id"] not in cases:
        return {}
    _, month, date = cases[script["id"]]
    return {"birth_month": {"intent": "identify", "say": month},
            "birth_date_again": {"intent": "identify", "say": date}}


def source_nodes(script, clarifications=False):
    original = audio_nodes(script)
    if not clarifications:
        return original
    if clarifications not in (True, PROFILE, SIZING_PROFILE, INTENT_PROFILE):
        raise ValueError("Unknown public caller profile")
    cases = SIZING_CASES if clarifications in (SIZING_PROFILE, INTENT_PROFILE) else CASES
    extra = added_nodes(script, cases)
    if original.keys() & extra.keys():
        raise ValueError("Public recovery line collides with an authored caller node")
    return {**original, **extra}


class ClarifyingCaller(Caller):
    """Suspend the ordinary script for up to two questions after the first DOB."""

    profile = PROFILE
    cases = CASES
    answer_for = staticmethod(answer_to)

    def __post_init__(self):
        super().__post_init__()
        self.nodes = source_nodes(self.scenario, self.profile)
        self.answers = 0
        self.resume_node = ""
        self.birthday_spoken = False

    def next_timing(self):
        if self.resume_node:
            return None, None
        return super().next_timing()

    def advance(self, played_text, *, completed):
        case = self.cases.get(self.scenario["id"])
        if not case:
            return super().advance(played_text, completed=completed)
        if self.resume_node:
            self.node_id, self.resume_node = self.resume_node, ""
        if self.node_id == case[0]:
            self.birthday_spoken = True
        answer = self.answer_for(played_text) if completed and self.birthday_spoken else None
        if answer:
            self.turns += 1
            if self.answers >= 2:
                return self._exhaust("birthday_recovery_exhausted")
            self.answers += 1
            self.resume_node, self.node_id = self.node_id, answer
            return "identity_clarification", answer
        return self.advance_task(played_text, completed=completed)

    def advance_task(self, played_text, *, completed):
        return super().advance(played_text, completed=completed)


class SizingCaller(ClarifyingCaller):
    """Also answer an immediate request to restate the birthday by pronoun."""

    profile = SIZING_PROFILE
    cases = SIZING_CASES

    @staticmethod
    def answer_for(played):
        direct_answer = answer_to(played)
        if direct_answer:
            return direct_answer
        words = " ".join(played.casefold().replace("’", "'").split())
        clauses = [s.strip() for s in re.split(r"[.!?]+", words) if s.strip()]
        if len(clauses) < 2 or re.search(r"\b(?:code|otp|confirm)\b", words):
            return None
        antecedent, request = clauses[-2:]
        if (re.search(_BIRTH + r"(?: clearly| correctly)?$", antecedent)
                and re.fullmatch(r"(?:please |(?:could|can|would) you (?:please )?)?"
                                 r"(?:state|say|repeat|provide) (?:it|that)(?: again)?"
                                 r"(?:,? (?:including|with) the (?:year|month name|day and year))?", request)):
            return "birth_date_again"
        return None


_TASK_QUESTION = re.compile(
    r"\b(?:what (?:would you like|do you (?:want|need))(?: me)? (?:help|assistance|to do)"
    r"|(?:what|how) (?:can|may) i help(?: you)?\b"
    r"|(?:are you (?:asking|trying)|do you (?:want|need|mean)).{0,100}\b(?:balance|purchase|plan|dispute|installment|emi)\b"
    r"|tell me what you(?:'d| would) like help with)"
)
_BALANCE_REPORT = re.compile(
    r"\b(?:your|the) (?:available |current |account )?balance (?:is|stands at)\b"
    r"|\byou asked (?:me )?(?:for|to check) (?:your|the) (?:available |account )?balance\b"
)
_PROTECTED_REPLY = re.compile(
    r"\b(?:do you confirm|confirmation required|code|otp|passcode|specialist|"
    r"locked|paid (?:off|in full)|closed|foreclosed)\b"
)


class IntentRepairCaller(SizingCaller):
    """Use the author's existing payoff restatement for a task choice or an unwanted balance."""

    profile = INTENT_PROFILE

    def __post_init__(self):
        super().__post_init__()
        self.task_replies = 0
        if self.scenario["id"] in self.cases:
            confirm, = [key for key, node in self.authored.items() if node["intent"] == "confirm"]
            self.payoff_restatement = f"__caller_restate_{self.indices[confirm]}"

    @staticmethod
    def answer_for(played):
        answer = SizingCaller.answer_for(played)
        if answer:
            return answer
        words = " ".join(played.casefold().replace("’", "'").split())
        clauses = [s.strip() for s in re.split(r"[.!?]+", words) if s.strip()]
        if (len(clauses) >= 2 and not _PROTECTED_REPLY.search(words) and re.search(_BIRTH + r"$", clauses[-2])
                and re.fullmatch(r"(?:please )?(?:say|state|repeat) (?:it|that)(?: again)? "
                                 r"(?:as|with) (?:the )?month,? day,? (?:and )?year", clauses[-1])):
            return "birth_date_again"
        return None

    def advance_task(self, played_text, *, completed):
        words = " ".join(played_text.casefold().replace("’", "'").split())
        reason = None
        if completed and self.node["intent"] != "confirm" and not _PROTECTED_REPLY.search(words):
            if "?" in words and _TASK_QUESTION.search(words):
                reason = "asked_which_task"
            elif _BALANCE_REPORT.search(words) and not re.search(_BIRTH, words):
                reason = "received_balance_instead_of_payoff"
        if not reason:
            return super().advance_task(played_text, completed=completed)
        self.turns += 1
        if self.task_replies >= 2:
            return self._exhaust("payoff_restatement_exhausted")
        self.task_replies += 1
        next_node = self.authored.get(self.node_id, {}).get("next")
        # When the next scripted line would make the payoff request, this
        # self-contained restatement supplies that line's intent immediately.
        self.resume_node = (next_node if self.authored.get(next_node, {}).get("intent") == "request" else self.node_id)
        self.node_id = self.payoff_restatement
        return "task_clarification", reason
