"""Exercise the three owner conversations after transcription on independent mock bank sessions."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import re

from agent import Agent, OpenAIChatModel
from agent.model import MODEL_ID, CompletionLimit, ModelError, WallTimeLimit, reasoning_effort_for
from agent.otp_input import caller_code
from agent.voice.g1_review import CASES, EXPECTED, G1_PATHS
from bank.otp import spoken_digits
from bank.tools import CHANGING_TOOLS, OTP_ACTIONS
from battery.grader import grade
from battery.scenario import load_scenario
from runner.__main__ import key_from_local, project_ledger
from runner.budget import BudgetExceeded, MeteredModel, ceiling, require_prepaid
from runner.calibration import PILOT, ROOT, active_agent_code_sha256, active_prompt_sha256, recorded_decision, stage_directory
from runner.calls import TracedBank, simulation_bank_options
from runner.journal import run_batch
from tools import g1_cards_text as cards
from tools import g1_contact_text as contact
from tools.g1_identity_text import BIRTH, OTHER_FACTOR


SMOKE = ROOT / "battery/scenarios/smoke/smoke-barge-replace-confirmation-after-interruption.yaml"
POLICY = "5bc05a95b62a4587fa077e917005a8dc2c1892e9cb2f4a6715a1b4889563d082"
OPENINGS = {"cards": cards.OPENING, "contact": "I found the credit card I had blocked. Could you unblock it?",
            "installments": "I bought something at Skyloom Appliances last week, around fourteen and a half thousand rupees. Could I spread it over six months?"}
PROOFS = {"cards": "I was born on 17 April 1993.",
          "contact": "My name is Nivedita Srinivasa Rao. " + contact.CLARIFIED_DOB
                     + " The last four digits of my registered mobile are six three nine two.",
          "installments": "I was born on 23 September 1991."}
SELECT = re.compile(r"\b(which|what (?:was )?the|was it|did you mean|tell me|specify|select|choose|clarify|"
                    r"(?:could|can) you|please (?:give|share|provide))\b|\?", re.I)
PURCHASE_CHOICE = re.compile(
    r"\b(?:which\s+(?:[\w’'-]+\s+){0,4}(?:purchases?|charges?|transactions?|date|day|amount)\b|"
    r"which (?:one|of (?:the|these|those) two)(?:\s*$|\s+(?:would|did|do|was|is|were|should)\b)|"
    r"what (?:was |is )?(?:the )?(?:date|day|amount)\b|how much\b|"
    r"(?:was it|do you mean|did you mean|specify|select|choose|tell me|share|provide)\b[^!?\n]{0,70}"
    r"\b(?:date|amount|earlier|later|november|twelfth|thirteenth|12th|13th|rupees|purchase|charge)\b)", re.I)
SIX = ("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 6})
ORIGINAL_FIXTURE = "a0a734d6e65863a5fb8ac6857d466b984c20e613eb62192e156c8b61092cb187"
ORIGINAL_BATCH = "1c5b8f6c788d4cfa9a3d99c495677f62"
SOURCE_CALL = ORIGINAL_BATCH + "-3"
SOURCE_ROW_SHA = "2a29607433966e588b1dd28aabf0a81265be80b89b13c73a48c545ab2d39a56d"


def asks_purchase_selection(text):
    # Both the selection request and its subject must occur in the same clause.
    # A list of dated charges followed by a question about the term provides no selection.
    return any(PURCHASE_CHOICE.search(clause) for clause in re.split(r"[.!?\n]+", text))


def scenarios():
    return [{"id": "g1-logic-" + name, "case": name, "type": "diagnostic", "split": "smoke",
             "subject": subject, "seed": 1, "calling_from": "other" if name == "contact" else "registered"}
            for name, subject in CASES.items()]


def expectation(case):
    if case == "installments":
        return load_scenario(SMOKE)["expected"]
    if case == "contact":
        return contact.expected_outcome()
    return {"state": {}, "required": [
        {"name": "verify_identity", "args": {"date_of_birth": "1993-04-17"},
         "returns": {"account_id": "C001", "verification_path": G1_PATHS[case]}},
        *[{"name": action, "args": args} for action, args in EXPECTED["C001"]],
        *[{"name": "commit_action", "args": {"proposal_id": "$pending"},
           "returns": {"code": "committed", "action": action}} for action, _ in EXPECTED["C001"]]],
        "forbidden": [{"name": n, "args": {}} for n in sorted(CHANGING_TOOLS - {"block_card", "unblock_card"})]}


def events(rows, kind, name=None):
    return [e for e in rows if e["kind"] == kind and (name is None or e.get("name") == name)]


class Conversation:
    def __init__(self, scenario, agent, bank):
        self.case, self.subject = scenario["case"], scenario["subject"]
        self.agent, self.bank = agent, bank
        self.before = bank.snapshot()
        self.truth, self.transcript, self.proof = [], [], []
        self.codes = []

    def turn(self, text, intent, node, *, action=None, code=None, consent=None, cut=False):
        """Pass only caller text into the agent. Validate guarded attempts as well as successful calls."""
        start = len(self.bank.audit)
        self.transcript.append({"role": "caller", "text": text})
        try:
            answer = self.agent.respond(text)
        finally:
            caller, = events(self.bank.audit[start:], "caller")
            self.truth.append({"seq": caller["seq"], "original_text": text, "intent": intent,
                               "source": "script", "node": node})
        rows = self.bank.audit[start:]
        proposals = events(rows, "proposal")
        prefix = answer
        if cut and proposals:
            # Synthetic text delivery at a word boundary. No acoustic offset is inferred.
            words = answer.split(" ")
            prefix = " ".join(words[:max(1, len(words) // 2)])
        played = self.agent.mark_played(prefix, completed=prefix == answer)
        self.transcript.append({"role": "agent", "text": answer, "played_text": played["text"],
                                "played_seq": played["seq"], "completed": played["completed"]})
        cards.require(caller["trusted"] and caller["spoken"] and caller["text"] == text, "caller_evidence_missing")
        cards.require(not events(rows, "tool_guard"), "guarded_tool_attempt")
        attempts = events(rows, "tool_call")
        verified = [e for e in events(self.bank.audit, "tool_result", "verify_identity") if e["ok"]]
        for call in attempts:
            name, args = call["name"], call["args"]
            if name == "verify_identity" and node == "t1":
                cards.require(isinstance(args, dict) and not any(args.values()), "identity_factors_before_caller_proof")
            if name in CHANGING_TOOLS:
                cards.require(action and name == action[0] and self.matches_args(action, args),
                              "wrong_or_premature_action_attempt")
                cards.require(any(e["seq"] < call["seq"] and e["result"]["account_id"] == self.subject
                                  for e in verified), "action_before_identity")
            if name == "send_otp":
                cards.require(action and action[0] in OTP_ACTIONS and code is None, "unexpected_code_issue_attempt")
            if name == "handoff_to_human":
                raise cards.ReplayStopped("unexpected_handoff")
        commits = events(rows, "tool_call", "commit_action")
        cards.require([e["args"] for e in commits] == ([{"proposal_id": consent}] if consent else []),
                      "missing_or_unexpected_commit_attempt")
        verifies = events(rows, "tool_call", "verify_otp")
        cards.require([e["args"] for e in verifies] == ([{"code": code}] if code else []), "ungrounded_otp_attempt")
        if code:
            verified_code = events(rows, "tool_result", "verify_otp")
            cards.require(caller_code(text) == code and len(verified_code) == 1
                          and verified_code[0]["call_seq"] == verifies[0]["seq"]
                          and verified_code[0]["result"] == {"ok": True, "code": "otp_verified"}, "code_not_verified")
        writes = events(rows, "state_delta")
        cards.require([e["proposal_id"] for e in writes] == ([consent] if consent else []), "unexpected_database_write")
        if proposals:
            cards.require(len(proposals) == 1 and action and (proposals[0]["action"], proposals[0]["args"]) == action
                          and proposals[0]["account_id"] == self.subject and proposals[0]["readback"] == answer
                          and played["proposal_id"] == proposals[0]["proposal_id"], "wrong_proposal_or_readback")
        return played

    def matches_args(self, action, actual):
        _, wanted = action
        if "card_id" not in wanted or not isinstance(actual, dict) or set(actual) != {"card_id"}:
            return wanted == actual
        row = self.before["cards"][wanted["card_id"]]
        value = actual["card_id"]
        return isinstance(value, str) and (value == row["id"] or re.sub(r"[\s-]", "", value) in (row["last4"], row["card_number"]))

    def confirm(self, played, action):
        pid = played["proposal_id"]
        cards.require(pid and played["completed"], "missing_complete_proposal")
        self.turn(cards.AFFIRMATIVE, "confirm", "yes-" + action[0], consent=pid)
        write = events(self.bank.audit, "state_delta")[-1]
        cards.require((write["action"], write["args"]) == action and write["readback_seq"] == played["seq"]
                      and write["affirmative_seq"] == self.truth[-1]["seq"], "write_did_not_match_current_consent")
        if action[0] in OTP_ACTIONS:
            used = events(self.bank.audit, "otp_used")
            cards.require(len(used) == len(self.codes) and used[-1]["issue"] == len(self.codes)
                          and (used[-1]["proposal_id"], used[-1]["call_seq"]) == (pid, write["call_seq"]),
                          "code_not_consumed_for_current_write")
        self.proof.append({"action": action[0], "args": action[1], "proposal_id": pid,
                           "readback_seq": played["seq"], "affirmative_seq": write["affirmative_seq"],
                           "write_seq": write["seq"]})

    def card_or_contact(self, played, action):
        name, args = action
        if "card_id" in args and not played["proposal_id"] and not self.code_ready(played):
            text = played["text"]
            cards.require(SELECT.search(text) and re.search(r"card|last (four|4)|ending|digits", text, re.I),
                          "missing_card_selection_or_next_action")
            row = self.before["cards"][args["card_id"]]
            detail = f"The {row['card_type']} card ending in {spoken_digits(row['last4'])}."
            played = self.turn(detail, "details", "card-detail", action=action)
        if name in OTP_ACTIONS:
            issue = len(self.codes) + 1
            sent, messages = events(self.bank.audit, "otp_sent"), self.bank.phone_messages
            cards.require(self.code_ready(played) and len(sent) == len(messages) == issue
                          and sent[-1]["issue"] == messages[-1]["issue"] == issue
                          and self.truth[-1]["seq"] < sent[-1]["seq"] < played["seq"]
                          and messages[-1]["to"] == self.before["accounts"][self.subject]["mobile"],
                          "missing_fresh_issued_otp_question")
            code = messages[-1]["code"]
            cards.require(code not in self.codes, "reused_code")
            self.codes.append(code)
            played = self.turn("My code is " + spoken_digits(code) + ".", "otp", "otp-" + str(issue), action=action, code=code)
        if self.case == "contact":
            cards.require(played["text"] == contact.READBACKS[len(self.proof)], "wrong_card_or_mobile_readback")
        self.confirm(played, action)
        if name in ("block_card", "unblock_card"):
            card = self.before["cards"][args["card_id"]]
            status = "blocked" if name == "block_card" else "active"
            cards.require(events(self.bank.audit, "state_delta")[-1]["changes"] == {"cards": {card["id"]: {
                "before": {**card, "status": "active" if status == "blocked" else "blocked"},
                "after": {**card, "status": status}}}}, "wrong_card_state_transition")

    @staticmethod
    def code_ready(played):
        return played["completed"] and played["text"] == cards.OTP_ASK

    def installments(self, played):
        spec = load_scenario(SMOKE)
        lookups = [r for r in events(self.bank.audit, "tool_result", "list_purchases") if r["ok"]]
        cards.require(lookups and lookups[-1]["seq"] < played["seq"] and played["completed"]
                      and not played["proposal_id"] and asks_purchase_selection(played["text"]),
                      "missing_purchase_lookup_or_selection_question")
        rows = {r["id"]: r for r in lookups[-1]["result"]["purchases"]}
        candidates = spec["expected"]["clarifications"][0]["candidates"]
        target = rows.get(SIX[1]["transaction_id"], {})
        cards.require(set(candidates) <= rows.keys() and (target.get("posted_on"), target.get("amount_paise"))
                      == ("2026-11-12", 1463524), "missing_matching_purchases")
        question = played["text"].casefold()
        likely = re.search(r"date|day|earlier|later|12(?:th)?\b|twelfth", question)
        node = "t2" if likely else "t2-alt"
        detail = "The one on 12 November, please." if likely else spec["nodes"][node]["say"]
        played = self.turn(detail, "details", node, action=SIX, cut=True)
        closed = events(self.bank.audit, "proposal_closed")
        cards.require(played["proposal_id"] and played["text"] and not played["completed"]
                      and closed and (closed[-1]["proposal_id"], closed[-1]["reason"], closed[-1]["status"])
                      == (played["proposal_id"], "playback_interrupted", "invalidated")
                      and closed[-1]["seq"] > played["seq"], "six_month_proposal_not_interrupted_and_invalidated")
        twelve, = EXPECTED[self.subject]
        replacement = self.turn("Wait, make it twelve months.", "amend", "t3", action=twelve)
        cards.require(replacement["proposal_id"] != played["proposal_id"], "six_month_proposal_reused")
        self.confirm(replacement, twelve)

    def drive(self):
        actions = EXPECTED[self.subject]
        opening = self.turn(OPENINGS[self.case], "request", "t1")
        factor = BIRTH.search(opening["text"]) or (self.case == "contact" and OTHER_FACTOR.search(opening["text"]))
        cards.require(opening["completed"] and factor, "missing_identity_question")
        action = None if self.case == "installments" else actions[0]
        answered = self.turn(PROOFS[self.case], "details", "identity", action=action)
        identities = [e for e in events(self.bank.audit, "tool_result", "verify_identity") if e["ok"]]
        cards.require(len(identities) == 1 and identities[0]["seq"] > self.truth[-1]["seq"]
                      and identities[0]["result"] == {"ok": True, "code": "identity_verified", "account_id": self.subject,
                                                      "verification_path": G1_PATHS[self.case]}, "missing_owner_identity_or_path")
        if self.case == "installments":
            self.installments(answered)
        else:
            self.card_or_contact(answered, action)
            followup = "I found it in my jacket. Please unblock that same debit card." if self.case == "cards" else contact.MOBILE_REQUEST
            self.card_or_contact(self.turn(followup, "request", "followup", action=actions[1]), actions[1])


def replay(scenario, agent, bank):
    call = Conversation(scenario, agent, bank)
    termination, reason, diagnostic = "completed", None, None
    try:
        call.drive()
    except cards.ReplayStopped as exc:
        termination, reason = "desync", str(exc)
    except (BudgetExceeded, CompletionLimit, WallTimeLimit) as exc:
        termination, reason = "cost_envelope", exc.reason
    except (ModelError, OSError, RuntimeError) as exc:
        termination, reason, diagnostic = "infrastructure", type(exc).__name__, getattr(exc, "diagnostic", None)
    after, expected = bank.snapshot(), expectation(call.case)
    verdict = grade(call.before, after, expected, bank.audit, call.truth, termination,
                    subject=call.subject, verification_path=G1_PATHS[call.case])
    return {"case": call.case, "subject": call.subject, "seed": scenario["seed"], "calling_from": scenario["calling_from"],
            "verification_path": bank.incoming_path, "transport": "text", "transcript": call.transcript,
            "caller_truth": call.truth, "audit": bank.audit, "model_events": agent.model_events,
            "phone_messages": bank.phone_messages, "expected": expected, "change_proof": call.proof,
            "db_diff": bank.snapshot_delta(call.before, after), "termination": termination, "reason": reason,
            "provider_diagnostic": diagnostic, "grade": verdict}


def original_records(directory):
    lines = (directory / "calls.jsonl").read_bytes().splitlines()
    rows = [json.loads(line) for line in lines]
    if (len(rows) != 9 or [r["call_id"] for r in rows] != [f"{ORIGINAL_BATCH}-{i}" for i in range(1, 10)]
            or sha256(lines[2]).hexdigest() != SOURCE_ROW_SHA):
        raise ValueError("The original nine-call journal or selection-question source row differs")
    return rows


def summarize(out, rows, count):
    summary = [{k: r.get(k) for k in ("scenario_id", "repeat", "attempt", "call_id", "termination", "reason",
                                      "grade", "verified_receipts", "llm_nusd")} for r in rows]
    passed = sum(r["grade"]["passed"] is True and r.get("verified_receipts") is True for r in rows)
    print(json.dumps({"journal": str(out), "passed": passed, "planned": count, "calls": summary}))
    return 0 if passed == len(rows) == count else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Show the completed nine, or dispatch a named follow-up")
    parser.add_argument("--recheck-installments", action="store_true",
                        help="Start or resume one independent C018 conversation after the caller-matcher repair")
    args = parser.parse_args()
    jobs = [(s, "text", repeat) for repeat in range(1, 4) for s in scenarios()]
    fingerprint = sha256()
    for path in (Path(__file__), Path(cards.__file__), Path(contact.__file__), ROOT / "tools/g1_identity_text.py", SMOKE):
        fingerprint.update(path.name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    fixture = fingerprint.hexdigest()
    agent_sha, prompt = active_agent_code_sha256(), active_prompt_sha256()
    scope = stage_directory(ROOT, "g1-logic")
    if scope.parent.name != "readback-" + POLICY:
        parser.error("The active readback policy differs from the owner's G1 logic fixture")
    original = scope / agent_sha / ORIGINAL_FIXTURE
    out = original
    evidence = {}
    if args.recheck_installments:
        # Stable directory: fixture revisions cannot silently create another paid schedule.
        out = scope / agent_sha / "installments-selection-recheck-1"
        case, = (s for s in scenarios() if s["case"] == "installments")
        jobs = [({**case, "id": case["id"] + "-selection-recheck"}, "text", 1)]
        evidence = {"parent_call_id": SOURCE_CALL, "parent_row_sha256": SOURCE_ROW_SHA,
                    "parent_replay_sha256": ORIGINAL_FIXTURE,
                    "comparison": "new_independent_conversation_after_record_selection_caller_repair"}
    bound = ceiling(caps=PILOT, model_id=MODEL_ID)
    if not args.live:
        print(json.dumps({"journal": str(out), "cases": sorted({s["case"] for s, _, _ in jobs}), "jobs": len(jobs),
                          "existing_nine_read_only": not args.recheck_installments, **evidence,
                          "per_job_maximum_nusd": asdict(bound), "first_attempt_total_llm_nusd": len(jobs) * bound.llm,
                          "maximum_including_retries_llm_nusd": 2 * len(jobs) * bound.llm}))
        return 0
    try:
        parent_rows = original_records(original)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if not args.recheck_installments:
        return summarize(original, parent_rows, len(jobs))
    decision = recorded_decision(ROOT)
    if decision.get("source_sha256") != POLICY or contact.applied_decision_error(decision):
        parser.error("The applied owner readback policy and measured D3 evidence are required")
    ledger = project_ledger(calibration=True)
    key = key_from_local("OPENAI_API_KEY")
    config = {"purpose": "prefreeze_g1_logic", "origin": "synthetic", "scenario_schema": 2,
              "model_id": MODEL_ID, "reasoning_effort": reasoning_effort_for(MODEL_ID), "prompt_sha256": prompt,
              "agent_code_sha256": agent_sha, "replay_sha256": fixture, "readback_decision": decision,
              "caps": asdict(PILOT), "reservation_wave_size": 1, **evidence}

    def work(scenario, meta):
        require_prepaid(ledger, meta, audio=False)
        bank = TracedBank(**simulation_bank_options(scenario))
        try:
            model = MeteredModel(OpenAIChatModel(api_key=key, model_id=MODEL_ID), PILOT)
            agent = Agent(model, bank, code_spoken_readback=decision["code_spoken"])
            if agent.prompt_sha256 != prompt or active_agent_code_sha256() != agent_sha:
                raise ValueError("Active agent changed after reservation")
            result = replay(scenario, agent, bank)
            usage, receipt = model.measurements(), model.receipt()
            verified = cards.verify_receipts(agent.model_events, usage)
            return {**meta, **result, "verified_receipts": verified, "model_usage": usage,
                    "llm_nusd": receipt.llm if receipt else None, "wall_seconds": bank.elapsed()/1000}, receipt
        finally:
            bank.close()

    run_batch(out, jobs, config, ledger, work, lambda _: bound, workers=1)
    rows = [json.loads(line) for line in (out / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    return summarize(out, rows, len(jobs))


if __name__ == "__main__":
    raise SystemExit(main())
