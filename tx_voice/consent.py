"""Consent classification, withdrawal hold, OTP anti-replay, and handoff consent wrapping bank/agent rules."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
import re
from typing import Callable

from agent.otp_input import caller_code as _base_caller_code
from agent.spoken_input import _NEGATED_CODE as _SPOKEN_NEGATED_CODE
from agent.spoken_input import caller_code as _spoken_caller_code
from bank.bank import (
    _AFFIRMATIVES as _BANK_AFFIRMATIVES,
    _CANCELLATIONS as _BANK_CANCELLATIONS,
    _normal_reply as _bank_normal_reply,
)
from bank.receipts import HANDOFF_OFFERS

_NATURAL_AFFIRMATIVES: frozenset[str] = frozenset({
    "yes please go ahead",
    "please go ahead",
    "yes go ahead please",
    "yes confirm",
    "yes confirmed",
    "confirmed",
    "yes i do",
    "yes proceed",
    "please proceed",
    "proceed",
    "okay go ahead",
    "ok go ahead",
    "sure go ahead",
    "yes that's right",
    "haan kar dijiye",
    "haan ji kar do",
})
AFFIRMATIVES: frozenset[str] = _BANK_AFFIRMATIVES | _NATURAL_AFFIRMATIVES
CANCELLATIONS: frozenset[str] = _BANK_CANCELLATIONS
_POLITE_ACKS: frozenset[str] = frozenset({
    "thanks",
    "thank you",
    "sure thanks",
    "yes thanks",
    "okay thanks",
    "ok thanks",
    "thank you very much",
    "thanks a lot",
})
_HANDOFF_ACCEPT: frozenset[str] = AFFIRMATIVES | frozenset({
    "sure",
    "please do",
    "yes please do",
})

_WHO = r"(?:specialist|human(?:\s+representative|\s+agent)?|representative|(?:live\s+)?agent|advisor|support\s+agent|insaan|इंसान)"
_HUMAN_NOUN = r"(?:a |an |the )?" + _WHO
_QUEUE_OBJECT = r"(?:me|it|this|that|(?:my|the|this|that)(?:\s+[a-z]+){0,3}\s+(?:request|issue|case|question|query|matter|ticket))"
_HANDOFF_REQUEST_RE = re.compile(
    r"(?:"
    r"(?:connect|transfer|refer|hand over|put|route|escalate) me (?:through )?(?:to|with) " + _HUMAN_NOUN
    + r"|(?:can|could|may|let) (?:i|me) (?:speak|talk) (?:to|with) " + _HUMAN_NOUN
    + r"|i(?: would like|'d like| want| need) (?:to (?:speak|talk) (?:to|with) )?" + _HUMAN_NOUN
    + r"|(?:get|queue|request) (?:(?:me|a request for) )?" + _HUMAN_NOUN
    + r"|(?:get|put|place|log|submit) " + _QUEUE_OBJECT + r" (?:in|into) (?:the |a |that )?specialist queue"
    + r"|(?:add|escalate) " + _QUEUE_OBJECT + r" to (?:the |a |that )?specialist queue"
    + r"|send my (?:request|question)(?: about [\w ]+)? to " + _HUMAN_NOUN
    + r"|have " + _HUMAN_NOUN + r" (?:look into (?:that|this)|help|call)(?: (?:for|with) me)?"
    + r"|(?:can|could) someone from the specialist team help(?: me)?"
    + r"|(?:kisi |ek )?(?:specialist|human|agent|representative) se baat kara (?:do|dijiye)"
    + r"|(?:^|[,.!?]\s*)(?:a )?(?:human|specialist|representative),? please(?:$|[,.!?])"
    + r")",
    re.IGNORECASE,
)
_CONTEXT_QUEUE_CONSENT_RE = re.compile(
    r"(?:"
    r"\bput my (?:unresolved )?request (?:in|into) that queue\b"
    + r"|(?:get|put|place|log|submit) " + _QUEUE_OBJECT + r" (?:in|into) (?:that|the|a) (?:specialist )?queue"
    + r"|(?:add|escalate) " + _QUEUE_OBJECT + r" to (?:that|the|a) (?:specialist )?queue"
    + r")",
    re.IGNORECASE,
)
_MENTIONS_SPECIALIST_OR_QUEUE_RE = re.compile(r"\b(?:specialist|queue)\b", re.IGNORECASE)
_HANDOFF_CLAUSE_SPLIT_RE = re.compile(
    r"(?:[.!?;]+|,\s+(?=(?:please\s+)?(?:connect|transfer|refer|hand\s+over|put|route|escalate|can|could|may|let|i\b|"
    r"get|queue|request|add|send|have|actually|no|not|cancel|stop|hold\s+off|forget|never\s*mind|don't|do\s+not)\b))",
    re.IGNORECASE,
)
_HANDOFF_REPORTED_RE = re.compile(
    r"\b(?:he|she|they|someone|somebody|caller|friend|partner|brother|sister|wife|husband|mother|father|neighbor)"
    r"\s+(?:said|says|told\s+me|asked|claims?|wants?|wanted)\b"
    r"|\b(?:calling|asking)\s+(?:about|for)\s+(?:his|her|their|my\s+friend's|someone\s+else's)\b",
    re.IGNORECASE,
)
_HANDOFF_POST_CANCEL_RE = re.compile(
    r"\b(?:no|not|never|cancel(?:\s+that)?|stop|hold off|forget|never\s*mind|don't|do not|nahi|nahin|mat|scratch that)\b",
    re.IGNORECASE,
)
_HANDOFF_NEGATION_RE = re.compile(
    r"\b(?:no|not|never|don't|do not|can't|cannot|won't|wouldn't|couldn't|shouldn't|didn't|isn't|aren't|decline|without|skip|cancel|nahi|nahin|mat)\b"
    r".{0,50}\b(?:specialist|human|representative|transfer|queue|agent|person|handoff)\b"
    r"|\b(?:if|unless|whether|hypothetically|maybe|perhaps|only if|later|tomorrow|instead of|"
    r"what happens|how do i|how does|can you explain|rules?|options?|"
    r"or|before|after|neither|nor|stop|hold off|forget|leave|explanation)\b",
    re.IGNORECASE,
)
_HANDOFF_OFFER_RE = re.compile(
    r"(?:\b(?:would you like|do you want|shall i|should i|want me to)\b[^.?!]{0,120}"
    r"\b(?:specialist|human|representative|live agent)\b[^.?!]*\?"
    r"|\b(?:can i|could i|i can)\s+(?:offer|connect|transfer|request|queue)\b[^.?!]{0,120}"
    r"\b(?:specialist|human|representative|live agent)\b[^.?!]*\?)",
    re.IGNORECASE | re.DOTALL,
)
_OTP_DIGIT_WORDS: dict[str, str] = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}
_OTP_LEADING_APOLOGY_RE = re.compile(r"^(?:sorry|oops)[,\s]+no[,\s]+", re.IGNORECASE)
_OTP_NEGATED_RE = re.compile(
    _SPOKEN_NEGATED_CODE.pattern
    + r"|\b(?:didn't|did not|haven't|have not|don't|do not|pretend|suppose|hypothetically|forget|reject|refuse|hold off|actually|meant|wrong)\b"
    + r"|\b(?:he|she|they|someone|somebody|caller|friend)\s+(?:said|says|told|texted|gave|messaged|claims?)\b",
    re.IGNORECASE,
)
_OTP_TRAILING_CONFIRM_Q_RE = re.compile(
    r"(?:[,.!?;]\s*|\s+)(?:did you (?:get|catch) that|is that right|okay|ok)\s*\?+$",
    re.IGNORECASE,
)


def normalize_reply(text: str) -> str:
    """Normalize ASR punctuation while preserving questions at every consent boundary."""
    cleaned = text.replace("’", "'")
    cleaned = re.sub(r"[;:\-\"()]+", " ", cleaned)
    reply = _bank_normal_reply(cleaned)
    # SpokenSession also reads this value directly when accepting a specialist
    # offer. Keep questions distinct there and in same-source duplicate checks.
    if "?" in cleaned and reply not in CANCELLATIONS:
        return reply + "?"
    return reply


def is_polite_ack(text: str) -> bool:
    """Return True when text is a polite closing or gratitude turn rather than confirmation or cancellation."""
    return normalize_reply(text) in _POLITE_ACKS


def _all_six_digit_codes(text: str) -> list[str]:
    tokens = re.findall(r"[0-9]+|[a-z]+", text.casefold().replace("’", "'"))
    mapped: list[str] = []
    for tok in tokens:
        if tok.isdigit():
            mapped.append(tok)
        elif tok in _OTP_DIGIT_WORDS:
            mapped.append(_OTP_DIGIT_WORDS[tok])
        else:
            mapped.append(" ")
    collapsed = "".join(mapped)
    return re.findall(r"(?<!\d)(\d{6})(?!\d)", collapsed)


def extract_otp_code(text: str) -> str | None:
    """Extract a single unambiguous 6-digit OTP; reject negations, reported speech, and competing codes."""
    raw = text.replace("’", "'").strip()
    cleaned_for_parser = _OTP_TRAILING_CONFIRM_Q_RE.sub("", raw)
    codes = _all_six_digit_codes(cleaned_for_parser)
    if len(set(codes)) != 1:
        return None
    stripped_apology = _OTP_LEADING_APOLOGY_RE.sub("", cleaned_for_parser)
    folded = stripped_apology.casefold().strip()
    if not folded or "?" in folded or _OTP_NEGATED_RE.search(folded):
        return None
    code = _spoken_caller_code(stripped_apology)
    if code is not None:
        return code
    return _base_caller_code(stripped_apology)


def explicit_handoff_request(text: str, *, last_played: str = "") -> bool:
    """Return True only when the caller explicitly requests a human/specialist without retraction or reported speech."""
    normalized = text.replace("’", "'").strip()
    if not normalized or _HANDOFF_REPORTED_RE.search(normalized):
        return False
    clauses = [c.strip() for c in _HANDOFF_CLAUSE_SPLIT_RE.split(normalized) if c.strip()]
    matched_idx: int | None = None
    for idx, clause in enumerate(clauses):
        if _HANDOFF_NEGATION_RE.search(clause):
            continue
        if _HANDOFF_REQUEST_RE.search(clause):
            matched_idx = idx
            break
        if last_played and _MENTIONS_SPECIALIST_OR_QUEUE_RE.search(last_played) and _CONTEXT_QUEUE_CONSENT_RE.search(clause):
            matched_idx = idx
            break
    if matched_idx is None:
        return False
    for tail in clauses[matched_idx + 1 :]:
        if _HANDOFF_POST_CANCEL_RE.search(tail) or _HANDOFF_NEGATION_RE.search(tail):
            return False
    return True


def offers_handoff(text: str) -> bool:
    """Return True when an agent reply offers to queue/connect a specialist or human."""
    if not text:
        return False
    if text in HANDOFF_OFFERS:
        return True
    return bool(_HANDOFF_OFFER_RE.search(text))


def accepted_handoff_offer(last_played: str, caller_text: str, *, require_standard_offer: bool = False) -> bool:
    """Return True when the caller accepts a delivered specialist offer (or asks to join a mentioned queue)."""
    normalized_raw = caller_text.replace("’", "'").strip()
    if not last_played or not normalized_raw:
        return False
    if require_standard_offer:
        return last_played in HANDOFF_OFFERS and normalize_reply(normalized_raw) in _HANDOFF_ACCEPT
    if offers_handoff(last_played) and normalize_reply(normalized_raw) in _HANDOFF_ACCEPT:
        return True
    if _MENTIONS_SPECIALIST_OR_QUEUE_RE.search(last_played) and not _HANDOFF_NEGATION_RE.search(normalized_raw):
        return bool(_CONTEXT_QUEUE_CONSENT_RE.search(normalized_raw))
    return False


@dataclass(frozen=True)
class ConsentPolicy:
    """Pure two-phase consent classifier and commit eligibility evaluator."""

    affirmatives: frozenset[str] = AFFIRMATIVES
    cancellations: frozenset[str] = CANCELLATIONS

    def classify(self, text: str, *, trusted: bool = True, spoken: bool = True) -> str:
        if trusted is not True or spoken is not True:
            return "untrusted"
        norm = normalize_reply(text)
        if norm in self.affirmatives:
            return "affirmative"
        if norm in self.cancellations:
            return "cancel"
        return "other"

    def can_commit(
        self,
        *,
        played_completed: bool,
        readback_matched: bool,
        readback_audit: dict | None,
        affirmative_seq: int | None,
        played_seq: int | None,
        latest_occurrence: int | None = None,
        affirmative_occurrence: int | None = None,
        call_ended: bool = False,
        require_readback_audit: bool = False,
    ) -> tuple[bool, str]:
        if call_ended:
            return False, "call_ended"
        if not played_completed:
            return False, "playback_interrupted"
        if not readback_matched:
            return False, "readback_mismatch"
        if require_readback_audit and readback_audit is None:
            return False, "readback_audit_missing"
        if readback_audit is not None and (
            not isinstance(readback_audit, dict) or readback_audit.get("verified") is not True
        ):
            return False, "readback_number_mismatch"
        if (
            type(played_seq) is not int
            or type(affirmative_seq) is not int
            or played_seq <= 0
            or affirmative_seq <= 0
            or affirmative_seq <= played_seq
        ):
            return False, "confirmation_missing"
        if latest_occurrence is not None and (
            type(latest_occurrence) is not int
            or type(affirmative_occurrence) is not int
            or latest_occurrence <= 0
            or affirmative_occurrence <= 0
            or affirmative_occurrence != latest_occurrence
        ):
            return False, "stale_confirmation_occurrence"
        return True, "ok"


class WithdrawalHold:
    """Post-affirmative retraction window preventing immediate commit before a caller can cancel."""

    def __init__(self, hold_seconds: float = 1.0, vad_start_seconds: float = 0.30) -> None:
        for val in (hold_seconds, vad_start_seconds):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
                raise ValueError("Withdrawal hold durations must be finite non-negative numbers")
        self.hold_seconds = float(hold_seconds)
        self.vad_start_seconds = float(vad_start_seconds)

    @property
    def total_wait_seconds(self) -> float:
        return self.hold_seconds + self.vad_start_seconds

    def should_hold(self, text: str, *, has_pending_proposal: bool) -> bool:
        return bool(has_pending_proposal and normalize_reply(text) in AFFIRMATIVES)

    async def wait_for_retraction(self, *, is_active: Callable[[], bool]) -> bool:
        await asyncio.sleep(self.total_wait_seconds)
        return bool(is_active())


class MonotonicOccurrenceGuard:
    """Enforce strictly increasing voice occurrence IDs so pre-readback or replayed 'yes' fails closed."""

    def __init__(self) -> None:
        self.latest_occurrence: int = 0
        self.occurrence_at_readback: int = 0
        self._consumed_affirmatives: set[int] = set()

    def register_occurrence(self, occurrence: int) -> None:
        if type(occurrence) is not int or occurrence != self.latest_occurrence + 1:
            raise ValueError("Caller audio occurrences must increase by one")
        self.latest_occurrence = occurrence

    def observe_occurrence(self, occurrence: int | None) -> None:
        """Advance monotonically when external audio sources registered an occurrence directly."""
        if type(occurrence) is int and occurrence > self.latest_occurrence:
            self.latest_occurrence = occurrence

    def mark_readback_delivered(self) -> None:
        self.occurrence_at_readback = self.latest_occurrence

    def validate_affirmative(self, occurrence: int | None, *, has_delivered_proposal: bool) -> bool:
        if type(occurrence) is not int or occurrence <= 0 or occurrence > self.latest_occurrence:
            return False
        valid = occurrence == self.latest_occurrence and occurrence not in self._consumed_affirmatives
        if has_delivered_proposal and occurrence <= self.occurrence_at_readback:
            valid = False
        self._consumed_affirmatives.add(occurrence)
        return valid
