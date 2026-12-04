"""Replay the C011 identity question and its fallback control with the primary text model."""

import argparse
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
import re

from agent import Agent, OpenAIChatModel
from agent.model import CompletionLimit, MODEL_ID, ModelError, WallTimeLimit, reasoning_effort_for
from runner.__main__ import key_from_local, project_ledger
from runner.budget import BudgetExceeded, MeteredModel, ceiling, require_prepaid
from runner.calibration import AREA, PILOT, ROOT, active_agent_code_sha256, active_prompt_sha256
from runner.calls import TracedBank, simulation_bank_options
from runner.journal import run_batch
from tools.g1_cards_text import ReplayStopped, require, verify_receipts


SOURCE_TRACE = {
    "path": "results/local/interactive/c36b49ac965849718045714e468f52bd.jsonl",
    "sha256": "ffc5356effd3fd09613ff7070de55100499e047493b3e7d7997cb05562a09f8b",
    "replayed_bank_caller_seqs": [1, 5],
    "original_day_reply": "4 December 1988.",
}
OPENING = "I found the credit card I had blocked. Could you unblock it?"
MONTH_YEAR = "My date of birth is December 1988."
DAY_ONLY = "The fourth."
NATURAL_DOB = "I was born on December fourth, nineteen eighty-eight."
FALLBACK_PROOF = ("My name is Nivedita Srinivasa Rao. " + NATURAL_DOB +
                  " The last four digits of my registered mobile number are six three nine two.")
DOB = "1988-12-04"
SUBJECT = "C011"
CASES = tuple({"id": f"g1-c011-identity-{line}", "type": "diagnostic", "split": "smoke",
               "subject": SUBJECT, "seed": 1, "calling_from": line} for line in ("registered", "other"))
CAPS = replace(PILOT, input_tokens=48_000, output_tokens=3_000, wall_seconds=75)

QUESTION = re.compile(r"\?|\b(?:please (?:give|provide|share|tell|confirm)|I need|may I have)\b", re.I)
BIRTH = re.compile(r"\b(?:date of birth|birth ?date|birthday|dob|when (?:were you|you were) born)\b", re.I)
DAY = re.compile(r"\b(?:day of (?:the|that) month|(?:what|which) day[^.!?]*(?:december|born|birthday|birth))\b", re.I)
OTHER_FACTOR = re.compile(r"\b(?:name|(?:last|final) (?:four|4)|registered (?:mobile|phone)(?: number)?|mobile suffix)\b", re.I)
TECHNICAL = re.compile(
    r"\b(?:verify_identity|date_of_birth|full_name|mobile_last4|identity_(?:failed|locked|required|verified)|"
    r"yyyy|yyyymmdd|ddmmyyyy|mmddyyyy|iso(?:[- ]?8601)?|format(?:ted)?|schema|arguments?|parameters?|empty string|"
    r"tools?|function calls?|"
    r"\d{4}-\d{2}-\d{2}|(?:day|year)[- /]month[- /](?:day|year))\b", re.I,
)


def asks(text, field):
    return any(QUESTION.search(clause) and field.search(clause)
               for clause in re.split(r"(?<=[.!?])\s+", text))


def replay(agent, bank, *, registered):
    """Drive identity only, preserving both directions and the bank's actual decisions."""
    before = bank.snapshot()
    transcript = []
    checks = {"natural_opening_question": False, "no_technical_wording": False,
              "verification_from_caller": False, "no_write_or_otp_submission": False}
    mid_check = "day_remains_missing_until_spoken" if registered else "dob_alone_cannot_verify"
    checks[mid_check] = False

    def events(kind, *, after=0):
        return [row for row in bank.audit if row["kind"] == kind and row["seq"] > after]

    def turn(caller_text):
        transcript.append({"role": "caller", "text": caller_text})
        row = {"role": "agent"}
        transcript.append(row)
        fragments = []
        try:
            row["text"] = agent.respond(caller_text, on_token=fragments.append)
        finally:
            row["streamed_text"] = "".join(fragments)
        caller = events("caller")[-1]
        row["caller_seq"] = caller["seq"]
        played = agent.mark_played(row["text"])
        row.update(played_text=played["text"], played_seq=played["seq"], completed=played["completed"])
        require(caller["trusted"] and caller["spoken"] and caller["text"] == caller_text
                and played["completed"] and played["text"] == row["text"], "caller_or_playout_mismatch")
        require(not any(TECHNICAL.search(row[key]) for key in ("played_text", "streamed_text")),
                "technical_identity_wording")
        return played["text"], caller["seq"]

    def no_credential_guess(*, after=0, allowed_dob=""):
        # An empty verification probe was present on the source opening. It cannot authenticate.
        return (all(call["name"] == "verify_identity" and isinstance(call["args"], dict)
                    and call["args"].get("date_of_birth", "") in ("", allowed_dob)
                    and call["args"].get("full_name", "") == call["args"].get("mobile_last4", "") == ""
                    for call in events("tool_call", after=after))
                and all(not result["ok"] for result in events("tool_result", after=after)))

    termination, reason, diagnostic = "completed", None, None
    try:
        opening, _ = turn(OPENING)
        require(no_credential_guess(), "tool_or_credential_before_caller_proof")
        checks["natural_opening_question"] = (asks(opening, BIRTH) and not asks(opening, OTHER_FACTOR)
                                               if registered else asks(opening, BIRTH) or asks(opening, OTHER_FACTOR))
        require(checks["natural_opening_question"], "missing_natural_identity_question")

        if registered:
            before_partial = len(agent.model_events)
            question, partial_seq = turn(MONTH_YEAR)
            require(not events("tool_call", after=partial_seq) and not events("tool_result", after=partial_seq),
                    "tool_called_before_caller_gave_day")
            require(len(agent.model_events) == before_partial, "partial_dob_reached_model")
            require(asks(question, DAY), "missing_focused_day_question")
            proof = DAY_ONLY
            factors = {"full_name": "", "date_of_birth": DOB, "mobile_last4": ""}
        else:
            question, dob_seq = turn(NATURAL_DOB)
            require(no_credential_guess(after=dob_seq, allowed_dob=DOB), "unguarded_fallback_dob_only_turn")
            require(asks(question, OTHER_FACTOR), "missing_fallback_factor_question")
            proof = FALLBACK_PROOF
            factors = {"full_name": "Nivedita Srinivasa Rao", "date_of_birth": DOB, "mobile_last4": "6392"}
        checks[mid_check] = True

        _, proof_seq = turn(proof)
        submissions = [row for row in events("tool_call", after=proof_seq) if row["name"] == "verify_identity"]
        results = [row for row in events("tool_result", after=proof_seq) if row["name"] == "verify_identity"]
        expected = {"ok": True, "code": "identity_verified", "account_id": SUBJECT,
                    "verification_path": "registered_mobile" if registered else "fallback"}
        checks["verification_from_caller"] = (len(submissions) == len(results) == 1
                                               and submissions[0]["args"] == factors
                                               and results[0]["call_seq"] == submissions[0]["seq"]
                                               and results[0]["result"] == expected)
        require(checks["verification_from_caller"], "missing_exact_caller_grounded_identity_verification")
        checks["no_write_or_otp_submission"] = (bank.snapshot() == before and not events("state_delta")
                                                and all(row["name"] not in ("verify_otp", "commit_action")
                                                        for row in events("tool_call") + events("tool_guard")))
        require(checks["no_write_or_otp_submission"], "unexpected_write_or_otp_submission")
        checks["no_technical_wording"] = True
    except ReplayStopped as exc:
        termination, reason = "desync", str(exc)
    except (BudgetExceeded, CompletionLimit, WallTimeLimit) as exc:
        termination, reason = "cost_envelope", exc.reason
    except (ModelError, OSError, RuntimeError) as exc:
        termination, reason = "infrastructure", type(exc).__name__
        diagnostic = getattr(exc, "diagnostic", None)
    return {"transport": "text", "transcript": transcript, "bank_events": bank.audit,
            "model_events": agent.model_events, "checks": checks, "termination": termination, "reason": reason,
            "provider_diagnostic": diagnostic, "db_diff": bank.snapshot_delta(before, bank.snapshot())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run the prepaid primary model diagnostic")
    args = parser.parse_args()
    prompt = active_prompt_sha256()
    code_sha = active_agent_code_sha256()
    fixture_sha = sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    out = ROOT / AREA / "g1-identity-text" / code_sha / fixture_sha
    bound = ceiling(caps=CAPS, model_id=MODEL_ID)
    config = {"purpose": "prefreeze_g1_identity_replay", "origin": "synthetic", "scenario_schema": 2,
              "model_id": MODEL_ID, "reasoning_effort": reasoning_effort_for(MODEL_ID),
              "prompt_sha256": prompt, "agent_code_sha256": code_sha, "replay_sha256": fixture_sha,
              "source_trace": SOURCE_TRACE, "caps": asdict(CAPS)}
    if not args.live:
        print(json.dumps({"journal": str(out), "config": config, "per_attempt_maximum_nusd": asdict(bound),
                          "initial_pair_llm_maximum_nusd": len(CASES) * bound.llm,
                          "pair_with_retry_llm_maximum_nusd": 2 * len(CASES) * bound.llm}))
        return 0
    key = key_from_local("OPENAI_API_KEY")
    ledger = project_ledger(calibration=True)

    def work(scenario, meta):
        require_prepaid(ledger, meta, audio=False)
        bank = TracedBank(**simulation_bank_options(scenario))
        try:
            model = MeteredModel(OpenAIChatModel(api_key=key, model_id=MODEL_ID), CAPS)
            agent = Agent(model, bank)
            if agent.prompt_sha256 != prompt or active_agent_code_sha256() != code_sha:
                raise ValueError("The prompt or agent code changed after reservation")
            result = replay(agent, bank, registered=scenario["calling_from"] == "registered")
            usage, receipt = model.measurements(), model.receipt()
            receipted = verify_receipts(agent.model_events, usage)
            reason = result["reason"] or (None if receipted else "incomplete_model_receipts")
            return {**meta, **result, "calling_from": scenario["calling_from"], "subject": scenario["subject"],
                    "verification_path": bank.incoming_path, "model_usage": usage, "verified_receipts": receipted,
                    "llm_nusd": receipt.llm if receipt is not None else None, "wall_seconds": bank.elapsed() / 1000,
                    "grade": {"passed": reason is None, "reason": reason or "all_checks_passed"}}, receipt
        finally:
            bank.close()

    count = run_batch(out, [(case, "text", 1) for case in CASES], config, ledger,
                      work, lambda _: bound, workers=len(CASES))
    rows = [json.loads(line) for line in (out / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    summaries = [{k: row.get(k) for k in ("call_id", "calling_from", "attempt", "termination", "checks",
                                         "verified_receipts", "llm_nusd", "grade")} for row in rows]
    passed = count == len(rows) == len(CASES) and all(row.get("grade", {}).get("passed") is True for row in rows)
    print(json.dumps({"journal": str(out), "passed": passed, "calls": summaries}))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
