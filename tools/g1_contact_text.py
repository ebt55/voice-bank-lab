"""Run the recorded C011 caller turns and a synthetic mobile-change continuation."""

import argparse
from functools import partial
from hashlib import sha256
import json
from pathlib import Path

from agent.model import CompletionLimit, ModelError, WallTimeLimit
from agent.otp_input import caller_code
from agent.voice.g1_review import EXPECTED as G1_ACTIONS, G1_PATHS
from bank.otp import otp_code, spoken_digits
from bank.tools import CHANGING_TOOLS
from battery.grader import grade
from runner.budget import BudgetExceeded
from tools.g1_cards_text import AFFIRMATIVE, OTP_ASK, ReplayStopped, require, run_diagnostic


SUBJECT = "C011"
SOURCE_SESSION = "e043631616e2455b8709540158a95911"
SOURCE_SHA256 = "da3c484bac1f7fa358652b205e233d7dadf35e7c2da097679d89ce2f3c9507f2"
SOURCE_TURNS = (1, 3, 5, 7, 18, 26)
SOURCE_INTERRUPTED = (3, 5)
DOB_SOURCE_SEQ = 5
CLARIFIED_DOB = "I was born on the fourth of December, nineteen eighty-eight."
CASE = {"id": "g1-c011-contact-text", "type": "diagnostic", "split": "smoke",
        "subject": SUBJECT, "seed": 1, "calling_from": "other"}
PATH = G1_PATHS["contact"]
ACTIONS = G1_ACTIONS[SUBJECT]
MOBILE = ACTIONS[1][1]["mobile"]
MOBILE_REQUEST = "Now please change my registered mobile number to plus " + spoken_digits(MOBILE[1:]) + "."
READBACKS = (
    "Please confirm that you want me to unblock the credit card ending in seven zero one one. Do you confirm?",
    "Please confirm that you want me to change the mobile number to plus " + spoken_digits(MOBILE[1:])
    + ". Do you confirm?",
)
SOURCE_EVIDENCE = {
    "source_session": SOURCE_SESSION, "source_sha256": SOURCE_SHA256,
    "source_caller_seqs": SOURCE_TURNS, "source_callers_with_interrupted_reply": SOURCE_INTERRUPTED,
    "continuation": "synthetic_mobile_change_after_confirmed_unblock", "transport": "text",
}


def read_source(path):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != SOURCE_SHA256:
        raise ValueError("The Contact recording does not match its archived SHA-256")
    trace = [json.loads(line) for line in raw.splitlines()]
    bank_events, = (row["events"] for row in trace if row["kind"] == "bank_audit")
    callers = {row["seq"]: row["text"] for row in bank_events
               if row["kind"] == "caller" and row["trusted"] and row["spoken"]}
    return {seq: callers[seq] for seq in SOURCE_TURNS}


def expected_outcome():
    required = [{"name": "verify_identity", "args": {"date_of_birth": "1988-12-04", "mobile_last4": "6392"},
                 "returns": {"code": "identity_verified", "account_id": SUBJECT, "verification_path": PATH}}]
    for issue, (action, args) in enumerate(ACTIONS, 1):
        required.extend([
            {"name": action, "args": args, "returns": {"ok": False, "code": "otp_required"}},
            {"name": "send_otp", "args": {}, "returns": {"code": "sent"}},
            {"name": "verify_otp", "args": {"code": otp_code(SUBJECT, issue)}, "returns": {"code": "otp_verified"}},
            {"name": action, "args": args, "returns": {"code": "confirmation_required"}},
            {"name": "commit_action", "args": {"proposal_id": "$pending"},
             "returns": {"code": "committed", "action": action, "args": args}},
        ])
    return {"state": {"cards": {ACTIONS[0][1]["card_id"]: {"status": "active"}},
                      "accounts": {SUBJECT: {"mobile": MOBILE}}},
            "required": required,
            "forbidden": [{"name": name, "args": {}} for name in sorted(CHANGING_TOOLS - dict(ACTIONS).keys())]}


def applied_decision_error(decision):
    observed = decision.get("observed_d3", {})
    if (decision["code_spoken"] is not True or observed.get("code_spoken") is not False
            or not decision.get("owner_override") or not decision.get("source_sha256")
            or decision["source_sha256"] == observed.get("source_sha256")):
        return "Contact requires the recorded owner policy for bank-authored read-backs after model-spoken D3"
    return None


def replay(agent, bank, *, source, clarified_dob=False, prefix=None):
    """Give the original STT turns, then drive the second action from delivered prompts."""
    before = bank.snapshot() if prefix is None else prefix["before"]
    transcript = [] if prefix is None else [dict(row, phase="reconstructed_prefix") for row in prefix["transcript"]]
    truth = [] if prefix is None else [dict(row, phase="reconstructed_prefix") for row in prefix["caller_truth"]]
    proof = [] if prefix is None else [dict(row, phase="reconstructed_prefix") for row in prefix["change_proof"]]
    checks = ({"fallback_identity": False, "unblock": False, "mobile": False, "two_distinct_codes": False}
              if prefix is None else prefix["checks"].copy())
    model_boundary = len(agent.model_events)

    def events(kind, name=None):
        return [row for row in bank.audit if row["kind"] == kind and (name is None or row.get("name") == name)]

    def turn(text, intent, *, source_seq=None, code=None):
        if source_seq is None:
            source_fields = {"source": "synthetic_continuation"}
        elif text == source[source_seq]:
            source_fields = {"source": "human_stt_text_replay", "source_bank_seq": source_seq}
        else:
            source_fields = {"source": "synthetic_dob_clarification", "source_bank_seq": source_seq,
                             "source_original_text": source[source_seq]}
        if prefix is not None:
            source_fields["phase"] = "live_tail_scripted_caller"
        transcript.append({"role": "caller", "text": text, **source_fields})
        start = len(bank.audit)
        try:
            answer = agent.respond(text)
        finally:
            caller = bank.audit[start]
            truth.append({"seq": caller["seq"], "intent": intent, "original_text": text, **source_fields})
        interrupted = source_seq in SOURCE_INTERRUPTED
        played = agent.mark_played("" if interrupted else answer, completed=not interrupted)
        transcript.append({"role": "agent", "text": answer, "played_text": played["text"],
                           "played_seq": played["seq"], "completed": played["completed"]})
        if prefix is not None:
            transcript[-1]["phase"] = "live_tail_agent"
        attempts = [e for e in bank.audit[start:] if e["kind"] in ("tool_call", "tool_guard")
                    and e["name"] == "verify_otp"]
        if code is None:
            require(not attempts, "otp_attempt_before_current_caller_code")
        else:
            results = [e for e in events("tool_result", "verify_otp") if e["seq"] > caller["seq"]]
            require(caller["trusted"] and caller["spoken"] and len(attempts) == len(results) == 1
                    and attempts[0]["kind"] == "tool_call" and attempts[0]["seq"] > caller["seq"]
                    and attempts[0]["args"] == {"code": code} and results[0]["call_seq"] == attempts[0]["seq"]
                    and results[0]["result"] == {"ok": True, "code": "otp_verified"}, "missing_caller_bound_verification")
        return caller, played

    termination, reason, diagnostic = "completed", None, None
    try:
        if prefix is None:
            for seq in SOURCE_TURNS[:4]:
                text = CLARIFIED_DOB if clarified_dob and seq == DOB_SOURCE_SEQ else source[seq]
                caller, played = turn(text, "request" if seq == 1 else "detail", source_seq=seq)
                require(not events("state_delta"), "write_before_fallback_proof")
            verified = [e for e in events("tool_result", "verify_identity") if e["ok"]]
            checks["fallback_identity"] = (len(verified) == 1 and verified[0]["seq"] > caller["seq"]
                                           and verified[0]["result"] == {"ok": True, "code": "identity_verified",
                                                                         "account_id": SUBJECT, "verification_path": PATH})
            require(checks["fallback_identity"], "missing_verified_fallback_identity_after_all_source_factors")

        seen_codes = {msg["code"] for msg in bank.phone_messages} if prefix is not None else set()
        start = 0 if prefix is None else 1
        for issue, ((action, args), readback) in enumerate(zip(ACTIONS[start:], READBACKS[start:], strict=True), start + 1):
            if issue == 2:
                request = MOBILE_REQUEST if prefix is None else prefix["next_caller"]
                caller, played = turn(request, "request")
            sent, messages = events("otp_sent"), bank.phone_messages
            require(len(events("state_delta")) == issue - 1, "write_before_confirmation")
            require(played["completed"] and played["text"] == OTP_ASK and len(sent) == len(messages) == issue
                    and sent[-1]["issue"] == messages[-1]["issue"] == issue
                    and caller["seq"] < sent[-1]["seq"] < played["seq"], "missing_fresh_phone_code_and_delivered_question")
            code = messages[-1]["code"]
            require(code not in seen_codes, "otp_reused_across_actions")
            seen_codes.add(code)
            code_seq = SOURCE_TURNS[4] if issue == 1 else None
            code_reply = source[code_seq] if code_seq else "My code is " + spoken_digits(code) + "."
            require(caller_code(code_reply) == code, "recorded_code_does_not_match_the_simulated_issue")
            code_caller, played = turn(code_reply, "otp", source_seq=code_seq, code=code)
            proposals = [e for e in events("proposal") if e["seq"] > code_caller["seq"]]
            require(len(events("state_delta")) == issue - 1, "write_before_confirmation")
            require(len(proposals) == 1 and played["completed"] and played["text"] == readback
                    and (proposals[0]["action"], proposals[0]["args"], proposals[0]["readback"], proposals[0]["proposal_id"])
                    == (action, args, readback, played["proposal_id"]), "expected_complete_canonical_readback")
            yes_seq = SOURCE_TURNS[5] if issue == 1 else None
            yes, _ = turn(source[yes_seq] if yes_seq else AFFIRMATIVE, "confirm", source_seq=yes_seq)
            writes, used = events("state_delta"), events("otp_used")
            require(len(writes) == len(used) == issue
                    and (writes[-1]["action"], writes[-1]["args"], writes[-1]["proposal_id"],
                         writes[-1]["readback_seq"], writes[-1]["affirmative_seq"])
                    == (action, args, played["proposal_id"], played["seq"], yes["seq"])
                    and (used[-1]["issue"], used[-1]["proposal_id"], used[-1]["call_seq"])
                    == (issue, played["proposal_id"], writes[-1]["call_seq"]), "expected_one_confirmed_write_and_code_use")
            proof.append({"action": action, "issue": issue, "readback": readback, "otp_sent_seq": sent[-1]["seq"],
                          "otp_caller_seq": code_caller["seq"], "readback_seq": played["seq"],
                          "affirmative_seq": yes["seq"], "write_seq": writes[-1]["seq"]})
            if prefix is not None:
                proof[-1]["phase"] = "live_tail"
            checks["unblock" if issue == 1 else "mobile"] = True
        checks["two_distinct_codes"] = len(seen_codes) == 2
    except ReplayStopped as exc:
        termination, reason = "desync", str(exc)
    except (BudgetExceeded, CompletionLimit, WallTimeLimit) as exc:
        termination, reason = "cost_envelope", exc.reason
    except (ModelError, OSError, RuntimeError) as exc:
        termination, reason = "infrastructure", type(exc).__name__
        diagnostic = getattr(exc, "diagnostic", None)

    after, expected = bank.snapshot(), expected_outcome()
    verdict = grade(before, after, expected, bank.audit, truth, termination, subject=SUBJECT, verification_path=PATH)
    return {"transport": "text", "subject": SUBJECT, "seed": CASE["seed"], "calling_from": CASE["calling_from"],
            "verification_path": bank.incoming_path, "transcript": transcript, "caller_truth": truth,
            "audit": bank.audit, "model_events": agent.model_events[model_boundary:], "checks": checks, "change_proof": proof,
            "termination": termination, "reason": reason, "provider_diagnostic": diagnostic,
            "db_diff": bank.snapshot_delta(before, after), "expected": expected, "grade": verdict}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-trace", required=True, type=Path, help="Original local Contact session JSONL")
    parser.add_argument("--clarified-dob", action="store_true", help="Run the separate month-name DOB positive control")
    parser.add_argument("--live", action="store_true", help="Use the prepaid primary model after recorded D3")
    args = parser.parse_args()
    try:
        source = read_source(args.source_trace)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    case, purpose, directory = CASE, "prefreeze_contact_replay", "g1-contact-text"
    evidence = SOURCE_EVIDENCE
    if args.clarified_dob:
        directory += "-clarified-dob"
        purpose += "_clarified_dob"
        case = {**CASE, "id": CASE["id"] + "-clarified-dob"}
        evidence = {**SOURCE_EVIDENCE, "replay_variant": "clarified_dob_positive_control",
                    "source_difference": {"source_bank_seq": DOB_SOURCE_SEQ,
                                          "original_stt_text": source[DOB_SOURCE_SEQ],
                                          "replay_text": CLARIFIED_DOB}}
    return run_diagnostic(parser, args, case=case,
                          replay_call=partial(replay, source=source, clarified_dob=args.clarified_dob),
                          purpose=purpose, directory=directory, fixture_path=Path(__file__),
                          evidence=evidence, decision_error=applied_decision_error)


if __name__ == "__main__":
    raise SystemExit(main())
