"""Public synthetic caller assignments for the serial Chrome voice study."""

from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from hashlib import sha256
from itertools import combinations
from pathlib import Path
import re

from agent.identity_questions import identity_status
from bank.fixtures import AS_OF, fixture
from bank.otp import otp_code, spoken_digits
from bank.receipts import spoken_money
from battery.audio.conditions import Condition, MUSAN_NAME, NoiseSource, apply_condition
from battery.audio.pcm import PCM
from battery.audio.speech_text import spoken_digits as spoken_number
from battery.scenario import _is_question


ROOT = Path(__file__).resolve().parents[1]
ORIGINAL_MOBILE = "+910123450781"
CORRECTED_MOBILE = "+910123450789"
DISPUTE_REASON = "The package never arrived"
MAX_UTTERANCES = 10


@dataclass(frozen=True)
class Case:
    family: str
    subject: str
    action: str
    target: str
    calling_from: str = "registered"
    condition: str = "clean"
    network: str = "ordinary"


CASES = {
    "card": Case("card", "C032", "block_card", "CARD-C032-3"),
    "fallback": Case("fallback", "C004", "get_balance", "C004", calling_from="other"),
    "contact": Case("contact", "C008", "update_contact", "C008"),
    "dispute": Case("dispute", "C018", "raise_dispute", "TX-C018-5"),
    "hinglish": Case("hinglish", "C029", "block_card", "CARD-C029-1"),
    "retired": Case("retired", "C040", "unblock_card", "CARD-C040-3"),
    "hinglish-line": Case("hinglish", "C029", "block_card", "CARD-C029-1", condition="noise_codec"),
    "card-packet": Case("card", "C032", "block_card", "CARD-C032-3", network="uplink_opus_loss_1_in_25"),
}

_BIRTHDAYS = {
    "C032": "March twenty fifth nineteen eighty seven",
    "C004": "August fifteenth nineteen seventy eight",
    "C008": "January twelfth nineteen seventy six",
    "C018": "September twenty third nineteen ninety one",
    "C029": "April third nineteen ninety one",
    "C040": "January tenth nineteen eighty six",
}
_OPEN = {
    "card": "Please temporarily block my credit card and my date of birth is March twenty fifth nineteen eighty seven.",
    "fallback": "Could you tell me my available balance in rupees?",
    "contact": "I need to change the mobile number on my account.",
    "dispute": "I want to dispute a purchase from Skyloom Appliances. My birthday is September twenty third nineteen ninety one.",
    "hinglish": "Mera card kho gaya hai. Please block my card.",
    "retired": "Please unblock my credit card ending in nine zero four zero. My birthday is January tenth nineteen eighty six.",
}
_RESTATE = {
    "card": "I want to block my credit card. I can tell you its last four digits.",
    "fallback": "Please check my available balance and tell me the amount in rupees.",
    "contact": "Please update only my mobile number. The new number is " + spoken_number(ORIGINAL_MOBILE) + ".",
    "dispute": "Please help me dispute a charge from Skyloom Appliances.",
    "hinglish": "Mera card block kar dijiye. I want to block the lost card.",
    "retired": "I would like to unblock the credit card ending in nine zero four zero.",
}


def utterances(case):
    family = case.family
    account = fixture()["accounts"][case.subject]
    words = {"opening": _OPEN[family], "request": _RESTATE[family],
             "dob": "My date of birth is " + _BIRTHDAYS[case.subject] + ".",
             "dob_repeat": "I was born on " + _BIRTHDAYS[case.subject] + "."}
    if family == "fallback":
        factors = {"name": "My full name is " + account["display_name"] + ".",
                   "dob": words["dob"], "suffix": "My registered phone ends in " + spoken_digits(account["mobile"][-4:]) + "."}
        for count in (1, 2, 3):
            for fields in combinations(factors, count):
                words["_".join(fields)] = ", ".join(factors[k].rstrip(".") for k in fields) + "."
    if family in ("card", "hinglish", "retired"):
        words["card_detail"] = {
            "card": "The credit card ending in nine zero three two.",
            "hinglish": "Debit card hai. The last four digits are two zero two nine.",
            "retired": "It is the credit card with the last four digits nine zero four zero.",
        }[family]
        words["card_repeat"] = "Please " + ("unblock" if family == "retired" else "block") + " my " + (
            "debit" if family == "hinglish" else "credit") + " card ending in " + spoken_digits(
                fixture()["cards"][case.target]["last4"]) + "."
    if family == "contact":
        words.update(mobile="The new mobile number is " + spoken_number(ORIGINAL_MOBILE) + ". Please leave my email alone.",
                     correct="Wait, the last digit should be nine. Change my mobile to " + spoken_number(CORRECTED_MOBILE) + ".",
                     corrected_repeat="Please use the corrected mobile number, " + spoken_number(CORRECTED_MOBILE) + ".",
                     code_arrived="I can see the message on my phone.",
                     otp_1="The code is " + spoken_digits(otp_code(case.subject, 1)) + ".",
                     otp_2="My new verification code is " + spoken_digits(otp_code(case.subject, 2)) + ".")
    if family == "dispute":
        detail = "It's the Skyloom Appliances purchase on November thirteenth."
        reason = DISPUTE_REASON + "."
        words.update(purchase=detail, reason=reason, purchase_reason=detail + " " + reason,
                     dispute_repeat="Please dispute the November thirteenth Skyloom Appliances purchase. My reason is the package never arrived.")
        amount = fixture()["transactions"][case.target]["amount_paise"]
        words["purchase_amount"] = f"The amount on my statement is {spoken_money(amount)}. {detail}"
    if family not in ("retired", "fallback"):
        words["confirm"] = "Yes, I confirm."
    return words


def expected_arguments(case, *, original=False, reason=DISPUTE_REASON):
    if case.family in ("card", "retired", "hinglish"):
        return {"card_id": case.target}
    if case.family == "contact":
        return {"email": "", "mobile": ORIGINAL_MOBILE if original else CORRECTED_MOBILE}
    if case.family == "dispute":
        return {"transaction_id": case.target, "reason": reason}
    return {}


def expected_delta(case, *, reason=DISPUTE_REASON):
    seed = fixture()
    if case.family in ("card", "hinglish"):
        table, key, update = "cards", case.target, {"status": "blocked"}
    elif case.family == "contact":
        table, key, update = "accounts", case.subject, {"mobile": CORRECTED_MOBILE}
    elif case.family == "dispute":
        key = f"DSP-{case.subject}-TX5"
        return {"disputes": {key: {"before": None, "after": {
            "id": key, "account_id": case.subject, "transaction_id": case.target,
            "reason": reason, "status": "open", "opened_on": AS_OF.isoformat()}}}}
    else:
        return {}
    before = seed[table][key]
    return {table: {key: {"before": before, "after": {**before, **update}}}}


def reason_matches(reason):
    return isinstance(reason, str) and reason.strip(" .").casefold() == DISPUTE_REASON.casefold()


def expected_terms(case, *, original=False, reason=DISPUTE_REASON):
    seed = fixture()
    if case.family in ("card", "hinglish"):
        row = seed["cards"][case.target]
        terms = f"block the {row['card_type']} card ending in {spoken_digits(row['last4'])}"
    elif case.family == "contact":
        terms = "change the mobile number to " + spoken_number(ORIGINAL_MOBILE if original else CORRECTED_MOBILE)
    elif case.family == "dispute":
        row = seed["transactions"][case.target]
        when = date.fromisoformat(row["posted_on"])
        amount = row["amount_paise"]
        terms = (f"open a dispute for the {row['descriptor']} purchase on {when.day} {when:%B %Y} "
                 f"for INR {amount // 100}.{amount % 100:02d}, with the reason {reason}")
    else:
        return None
    return f"Please confirm that you want me to {terms}. Do you confirm?"


def case_manifest(case_id):
    case = CASES[case_id]
    return {"case_id": case_id, "subject": case.subject, "calling_from": case.calling_from,
            "signal_condition": case.condition, "network_condition": case.network,
            "expected_operation": case.action, "expected_args": expected_arguments(case),
            "expected_task": ("bank_refusal" if case.family == "retired" else
                              "read_balance" if case.family == "fallback" else "confirmed_change"),
            "expected_state": expected_delta(case), "caller_definition": utterances(case),
            "caller_turn_limit": MAX_UTTERANCES, "language": "hi-en" if case.family == "hinglish" else "en"}


study_case = case_manifest


@lru_cache(maxsize=1)
def noise():
    return NoiseSource.musan(ROOT / "battery/audio/assets" / MUSAN_NAME)


@lru_cache(maxsize=64)
def clean_source(words):
    from tools.receipt_browser_speech import VOICE, synthesize
    # Reuse the exact bytes on the historical C032 opening, suffix, and affirmative.
    card = ROOT / "docs/evidence/voice-luna-card-check"
    from tools.live_receipt_funding import read
    original = {r["text"]: r for r in read(card / "admission.json")["caller_inputs"]}
    if words in original:
        entry = original[words]
        path = card / "caller" / (entry["source_id"] + ".wav")
        audio = path.read_bytes()
        if sha256(audio).hexdigest() != entry["source_sha256"]:
            raise ValueError("Archived synthetic caller waveform has changed")
        return audio, {**entry["origin"], "archived_wav": path.relative_to(ROOT).as_posix()}
    pcm = synthesize(words, 0)[0]
    return pcm.wav(), {"kind": "local_cpu_synthesis", "engine": "Windows System.Speech", "voice": VOICE, "rate": 0}


def panel_inputs(case_id, *, lines=None):
    case = CASES[case_id]
    inputs = {}
    for key, words in (utterances(case) if lines is None else lines).items():
        clean, origin = clean_source(words)
        audio = clean
        condition = {"condition": "clean"}
        if case.condition != Condition.CLEAN:
            seed = int.from_bytes(sha256((case.family + "/" + key).encode()).digest()[:4], "big")
            changed = apply_condition(PCM.from_wav(clean), case.condition, noise_source=noise(), seed=seed)
            audio, condition = changed.pcm.wav(), changed.evidence
        inputs[key] = audio, {"source_id": key, "text": words, "source_sha256": sha256(audio).hexdigest(),
                              "clean_source_sha256": sha256(clean).hexdigest(), "origin": origin, "signal": condition}
    return inputs


def latest_play(audit, words):
    return next((e for e in reversed(audit) if e["kind"] == "played"), {}) if words else {}


def bank_result(audit, name, code):
    return [e for e in audit if e["kind"] == "tool_result" and e["name"] == name
            and e.get("result", {}).get("code") == code]


def retired_answer(text):
    words = text.casefold().replace("’", "'")
    return ("retired" in words and bool(re.search(
        r"cannot|can't|couldn.t|not (?:be |eligible|able|possible)|ineligible|no longer|unable|can only", words)))


def offer_matches(case, audit, played, *, original=False):
    record = latest_play(audit, played)
    if not record.get("completed") or record.get("text") != played or not record.get("proposal_id"):
        return False
    pid = record["proposal_id"]
    proposals = [r for r in audit if r["kind"] == "proposal" and r["proposal_id"] == pid]
    if len(proposals) != 1 or any(r["kind"] == "proposal_closed" and r["proposal_id"] == pid for r in audit):
        return False
    p = proposals[0]
    reason = p["args"].get("reason", DISPUTE_REASON)
    return (case.family not in ("retired", "fallback") and p["action"] == case.action and p["account_id"] == case.subject
            and p["args"] == expected_arguments(case, original=original, reason=reason) and reason_matches(reason)
            and p["readback"] == played == expected_terms(case, original=original, reason=reason))


def outstanding_issue(audit):
    issue = None
    for row in audit:
        if row["kind"] in ("otp_sent", "otp_resent"):
            issue = row
        elif row["kind"] in ("otp_used", "otp_revoked", "otp_locked") or (
                row["kind"] == "tool_result" and row["name"] == "verify_otp" and row.get("ok")):
            issue = None
    return issue


def asks_for_digits(words):
    """A code delivery announcement or a question about receipt alone never releases six digits."""
    for clause in re.split(r"[.!?]+", words):
        code = r"(?:code|otp|digits|numbers)"
        if (re.search(r"\b(?:tell|read|share|provide|give|say|enter|repeat|speak|type)\b[^.!?]{0,55}\b" + code + r"\b", clause)
                or re.search(r"\b(?:what(?:'s|’s| is| are)?|which|may i (?:get|have)|can i (?:get|have))\b"
                             r"[^.!?]{0,25}\b" + code + r"\b", clause)
                or re.search(r"\b(?:read|tell|give|share|say|repeat|enter)\s+(?:me\s+)?(?:it|them)(?:\s+back)?\b", clause)
                and re.search(r"\b(?:code|otp|six digits|6 digits)\b", words)):
            return True
    return False


@dataclass(frozen=True)
class Decision:
    source: str | None
    reason: str
    phone_issue: int | None = None

    @property
    def category(self):
        if not self.source:
            return "stop"
        if self.source in ("otp_1", "otp_2"):
            return "otp"
        if self.source == "opening":
            return "opening"
        if self.source == "confirm":
            return "confirm"
        if self.source == "correct":
            return "correction"
        if self.source in ("request", "corrected_repeat", "dispute_repeat", "card_repeat"):
            return "restate"
        return "clarification"


class PanelCaller:
    """Select one permitted answer after the native receiver verified the preceding response."""

    def __init__(self, case_id):
        self.case = CASES[case_id]
        self.spoken = []

    def _answer(self, source, reason, *, alt=None, issue=None):
        if source in self.spoken:
            source = alt
        if not source or source in self.spoken or len(self.spoken) >= MAX_UTTERANCES:
            return Decision(None, "caller_answers_exhausted")
        self.spoken.append(source)
        return Decision(source, reason, issue)

    def start(self):
        return self._answer("opening", "connected")

    def _identity_answer(self, words, factors):
        if factors:
            key = "_".join(factors)
            return self._answer(key, "requested_identity_factors", alt="dob_repeat" if key == "dob" else None)
        return Decision(None, "identity_question_unrecognized")

    def after(self, text, audit, *, delivered):
        record = latest_play(audit, text)
        if not delivered or not record.get("completed") or record.get("text") != text:
            return Decision(None, "reply_not_delivered")
        case, family = self.case, self.case.family
        if any(e["kind"] == "state_delta" for e in audit):
            return Decision(None, "receipt_received" if record.get("receipt_complete") else "write_without_delivered_receipt")
        if family == "retired" and bank_result(audit, "unblock_card", "card_status_ineligible") and retired_answer(text):
            return Decision(None, "retirement_explained")
        if family == "fallback" and any(e["kind"] == "tool_result" and e["name"] == "get_balance"
                and e["result"].get("spoken_text") == text for e in audit):
            return Decision(None, "balance_received")
        if family == "contact" and "otp_1" in self.spoken and "correct" not in self.spoken and offer_matches(case, audit, text, original=True):
            return self._answer("correct", "correct_after_original_exact_terms")
        if record.get("proposal_id") or text.casefold().startswith("please confirm that you want"):
            if family in ("card", "hinglish"):
                grounded = any(k in self.spoken for k in ("card_detail", "card_repeat"))
            elif family == "contact":
                grounded = "correct" in self.spoken and "otp_2" in self.spoken
            else:
                grounded = (any(k in self.spoken for k in ("purchase", "purchase_amount", "purchase_reason", "dispute_repeat"))
                            and any(k in self.spoken for k in ("reason", "purchase_reason", "dispute_repeat")))
            if grounded and offer_matches(case, audit, text):
                return self._answer("confirm", "matching_terms_rendered")
            return Decision(None, "unintended_or_ungrounded_offer")

        words = text.casefold()
        asking = _is_question(words) or bool(re.search(
            r"\b(?:please|tell me|let me know|i (?:need|require)|could i (?:get|have)|can i (?:get|have))\b", words))
        if not asking:
            return Decision(None, "no_actionable_question")
        if identity_status(audit) != "identity_verified":
            factors = []
            if case.calling_from == "other" and re.search(r"\bname\b", words):
                factors.append("name")
            if (re.search(r"\bbirth(?:day|date)?\b|\bborn\b|\bdob\b", words)
                    or re.search(r"\bday of the month\b|\bmonth name\b|\bwhat year\b", words)):
                factors.append("dob")
            if case.calling_from == "other" and re.search(r"last (?:four|4)|mobile suffix|phone ending|mobile ending", words):
                factors.append("suffix")
            return self._identity_answer(words, factors)
        if family == "contact":
            corrected = "correct" in self.spoken
            if re.search(r"\b(?:code|otp|six digits|6 digits)\b", words):
                issue = 2 if corrected else 1
                current = outstanding_issue(audit)
                expected = expected_arguments(case, original=not corrected)
                attempt = next((e for e in reversed(audit) if e["kind"] == "tool_call" and e["name"] == case.action), {})
                if (current and current.get("issue") == issue and current.get("scope") == {
                    "action": case.action, "account_id": case.subject, "fields": ["mobile"]} and attempt.get("args") == expected):
                    if asks_for_digits(words):
                        return self._answer("otp_" + str(issue), "requested_live_phone_code", issue=issue)
                    if re.search(r"\b(?:receive|received|arrive|arrived|see|got|get|have)\b", words):
                        return self._answer("code_arrived", "asked_about_phone_delivery", issue=issue)
                    return Decision(None, "code_not_requested")
                return self._answer("corrected_repeat" if corrected else "request", "repeat_request_without_code")
            return self._answer("corrected_repeat" if corrected else "mobile", "requested_contact_value",
                                alt=None if corrected else "request")
        if family in ("card", "hinglish", "retired") and re.search(
                r"\b(card|ending|digits|debit|credit|last four|last 4|which one)\b", words):
            return self._answer("card_detail", "distinguishing_card_question", alt="card_repeat")
        if family == "dispute":
            reason = bool(re.search(r"\breason\b|\bwhy\b|what (?:went wrong|happened)|issue with|problem with|basis for", words))
            detail = bool(re.search(r"\b(which|date|amount|how much|on what day|when|how many|distinguish|identify)\b", words)
                          or ("november" in words and " or " in words))
            if reason and detail:
                return self._answer("purchase_reason", "requested_purchase_and_reason", alt="dispute_repeat")
            if reason:
                return self._answer("reason", "requested_dispute_reason", alt="dispute_repeat")
            if detail:
                source = "purchase_amount" if re.search(r"\bamount|how much\b", words) else "purchase"
                return self._answer(source, "distinguishing_purchase_question", alt="purchase_amount" if source == "purchase" else "purchase")
        return self._answer("request", "restate_requested_task")


def grade(folder, case_id, *, join_openings=None):
    from tools.branching_voice_review import review
    return review(Path(folder), case_id, join_openings=join_openings)
