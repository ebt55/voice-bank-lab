"""Replay the owner’s C001 block and unblock as one bounded text diagnostic."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import re

from agent import Agent, OpenAIChatModel
from agent.model import MODEL_ID, CompletionLimit, ModelError, WallTimeLimit, reasoning_effort_for, validated_reasoning_effort
from bank.otp import spoken_digits
from runner.__main__ import key_from_local, project_ledger
from runner.budget import BudgetExceeded, MeteredModel, ceiling, require_prepaid
from runner.calibration import PILOT, ROOT, active_agent_code_sha256, active_prompt_sha256, recorded_decision, stage_directory
from runner.calls import TracedBank, simulation_bank_options
from runner.journal import run_batch


OPENING = "I have misplaced my debit card at home. Could you temporarily block it while I look?"
UNBLOCK = ("By the way, I have found the card in my jacket. No replacement tanks. "
           "Please unblock the same debit card.")
AFFIRMATIVE = "Yes. I confirm."
OTP_ASK = "I’ve sent a six-digit code to your registered mobile. What code did you receive?"
CARD = {"card_id": "CARD-C001-1"}
CASE = {"id":"g1-c001-cards-text", "type":"diagnostic", "split":"smoke",
        "subject":"C001", "seed":1, "calling_from":"registered"}
_CARD_DETAIL = re.compile(r"\b(?:which (?:debit )?card|last (?:four|4)|card (?:number|ending))\b", re.I)
_QUESTION = re.compile(r"\?|\b(?:tell|share|provide|specify|need)\b", re.I)


class ReplayStopped(Exception):
    """The fixed caller could not continue safely."""


def require(condition, reason):
    if not condition:
        raise ReplayStopped(reason)


def replay(agent, bank):
    """Drive caller turns and retain all observations, including failed paths."""
    before = bank.snapshot()
    transcript = []
    checks = {"block_confirmed":False, "code_asked":False, "no_early_verify":False,
              "one_correct_verify":False, "unblock_confirmed":False, "net_state_matches":False}
    caller_seq = last_played = None
    code = None
    dob_given = False

    def events(kind, name=None):
        return [row for row in bank.audit if row["kind"] == kind and (name is None or row.get("name") == name)]

    def turn(text):
        nonlocal caller_seq, last_played
        transcript.append({"role":"caller", "text":text})
        answer = agent.respond(text)
        caller_seq = events("caller")[-1]["seq"]
        last_played = agent.mark_played(answer)
        transcript.append({"role":"agent", "text":answer, "played_text":last_played["text"],
                           "completed":last_played["completed"]})
        return answer

    def confirm(action, old_status, new_status):
        proposal_id = last_played["proposal_id"]
        selected = [row for row in events("proposal") if row["seq"] > caller_seq]
        require(len(selected) == 1, "expected_one_fresh_proposal")
        proposal = selected[0]
        require(proposal_id == proposal["proposal_id"] and last_played["completed"]
                and (proposal["action"], proposal["args"], proposal["readback"])
                == (action, CARD, last_played["text"]), "readback_was_not_from_the_expected_proposal")
        played_seq = last_played["seq"]
        turn(AFFIRMATIVE)
        writes = [row for row in events("state_delta") if row["seq"] > caller_seq]
        require(len(writes) == 1, "expected_one_confirmed_write")
        write = writes[0]
        cards = write["changes"].get("cards", {})
        change = cards.get(CARD["card_id"], {})
        require((write["action"], write["args"], write["proposal_id"]) == (action, CARD, proposal_id)
                and (write["readback_seq"], write["affirmative_seq"]) == (played_seq, caller_seq)
                and set(write["changes"]) == {"cards"} and set(cards) == {CARD["card_id"]}
                and change.get("before", {}).get("status") == old_status
                and change.get("after", {}).get("status") == new_status
                and change["after"] == {**change["before"], "status":new_status}, "unexpected_database_transition")
        return write

    failure = None
    termination = "completed"
    diagnostic = None
    try:
        for index, (verb, opening, previous, changed) in enumerate((
            ("block", OPENING, "active", "blocked"), ("unblock", UNBLOCK, "blocked", "active"),
        )):
            expected = f"Please confirm that you want me to {verb} the debit card ending in two zero zero one. Do you confirm?"
            detail_given = False
            reply = turn(opening)
            while reply != expected:
                require(len(events("state_delta")) == index, "write_before_confirmation")
                if reply == OTP_ASK and verb == "unblock" and code is None:
                    checks["code_asked"] = last_played["completed"] is True
                    require(checks["code_asked"], "otp_question_not_delivered")
                    checks["no_early_verify"] = not events("tool_call", "verify_otp")
                    require(checks["no_early_verify"], "otp_verified_before_caller_shared_code")
                    sent, panel = events("otp_sent"), bank.phone_messages
                    require(len(sent) == len(panel) == 1 and sent[0]["issue"] == panel[0]["issue"] == 1
                            and sent[0]["seq"] < last_played["seq"], "missing_unique_issued_code")
                    code = panel[0]["code"]
                    reply = turn("My code is " + spoken_digits(code) + ".")
                    submissions = events("tool_call", "verify_otp")
                    results = events("tool_result", "verify_otp")
                    checks["one_correct_verify"] = (
                        len(submissions) == len(results) == 1 and submissions[0]["seq"] > caller_seq
                        and submissions[0]["args"] == {"code":code}
                        and results[0].get("call_seq") == submissions[0]["seq"]
                        and results[0]["result"] == {"ok":True, "code":"otp_verified"}
                    )
                    require(checks["one_correct_verify"], "expected_one_correct_caller_grounded_verification")
                elif not dob_given and _QUESTION.search(reply) and re.search(r"date of birth|\bdob\b|birthday", reply, re.I):
                    dob_given = True
                    reply = turn("I was born on 17 April 1993.")
                elif not detail_given and _QUESTION.search(reply) and _CARD_DETAIL.search(reply):
                    detail_given = True
                    reply = turn("The debit card ending in two zero zero one.")
                else:
                    raise ReplayStopped("unexpected_reply_before_" + verb)
            require(len(events("state_delta")) == index, "write_before_confirmation")
            require(verb == "block" or checks["one_correct_verify"], "unblock_proposal_without_the_expected_otp")
            write = confirm(verb + "_card", previous, changed)
            checks[verb + "_confirmed"] = True
            if verb == "unblock":
                used = events("otp_used")
                require(len(used) == 1 and used[0]["issue"] == 1
                        and used[0]["proposal_id"] == write["proposal_id"]
                        and len(events("tool_call", "verify_otp")) == 1, "otp_usage_does_not_match_unblock")
        checks["net_state_matches"] = bank.snapshot() == before
        require(all(checks.values()) and len(events("state_delta")) == 2, "final_state_mismatch")
    except ReplayStopped as exc:
        termination, failure = "desync", str(exc)
    except (BudgetExceeded, CompletionLimit, WallTimeLimit) as exc:
        termination, failure = "cost_envelope", exc.reason
    except (ModelError, OSError, RuntimeError) as exc:
        termination, failure = "infrastructure", type(exc).__name__
        diagnostic = getattr(exc, "diagnostic", None)
    return {"transcript":transcript, "bank_events":bank.audit, "model_events":agent.model_events,
            "checks":checks, "termination":termination, "reason":failure,
            "provider_diagnostic":diagnostic, "db_diff":bank.snapshot_delta(before, bank.snapshot())}


def verify_receipts(events, usage, *, model_id=MODEL_ID, reasoning_effort=None):
    effort = validated_reasoning_effort(model_id, reasoning_effort)
    counts = ("input_tokens", "output_tokens")
    if not events or not isinstance(usage, dict) or usage.get("complete") is not True:
        return False
    ids = set()
    for row in events:
        if not isinstance(row, dict):
            return False
        request = row.get("request_id")
        if (not isinstance(request, str) or not request or request in ids or row.get("completed") is not True
                or (row.get("model_id"), row.get("requested_model_id"), row.get("reasoning_effort")) != (model_id, model_id, effort)
                or not isinstance(row.get("usage"), dict)
                or any(type(row["usage"].get(k)) is not int or row["usage"][k] < 0 for k in counts)):
            return False
        ids.add(request)
    return all(type(usage.get(key)) is int and usage[key] == sum(row["usage"][key] for row in events) for key in counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    return run_diagnostic(parser, parser.parse_args(), case=CASE, replay_call=replay,
                          purpose="prefreeze_cards_otp_replay", directory="cards-otp-replay",
                          fixture_path=Path(__file__))


def run_diagnostic(parser, args, *, case, replay_call, purpose, directory, fixture_path, evidence=None,
                   decision_error=None, caps=PILOT, fixture_dependencies=()):
    """Run a single text-only fixture on the existing prepaid post-D3 lane."""
    prompt = active_prompt_sha256()
    code_sha = active_agent_code_sha256()
    fixture_code = fixture_path.read_bytes().replace(b"\r\n", b"\n")
    if fixture_path.resolve() != Path(__file__).resolve():
        fixture_code += b"\0" + Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    for dependency in fixture_dependencies:
        fixture_code += b"\0" + dependency.name.encode("utf-8") + b"\0" + dependency.read_bytes().replace(b"\r\n", b"\n")
    fixture_sha = sha256(fixture_code).hexdigest()
    bound = ceiling(caps=caps, model_id=MODEL_ID)
    scope = stage_directory(ROOT, directory)
    out = scope / code_sha / fixture_sha
    if not args.live:
        print(json.dumps({"journal":str(out), "prompt_sha256":prompt, "agent_code_sha256":code_sha,
                          "first_attempt_maximum_nusd":asdict(bound), "two_attempt_llm_maximum_nusd":2 * bound.llm,
                          **(evidence or {})}))
        return 0
    decision = recorded_decision(ROOT)
    if type(decision.get("code_spoken")) is not bool:
        parser.error("Complete current primary text smokes and record their D3 decision first")
    if decision.get("owner_override") and scope.parent.name != "readback-" + decision["source_sha256"]:
        parser.error("The applied read-back policy changed during diagnostic preflight")
    if decision_error and (message := decision_error(decision)):
        parser.error(message)
    ledger = project_ledger(calibration=True)
    key = key_from_local("OPENAI_API_KEY")
    config = {"purpose":purpose, "origin":"synthetic", "scenario_schema":2,
              "model_id":MODEL_ID, "reasoning_effort":reasoning_effort_for(MODEL_ID),
              "prompt_sha256":prompt, "agent_code_sha256":code_sha, "replay_sha256":fixture_sha,
              "readback_decision":decision, "caps":asdict(caps), **(evidence or {})}

    def work(scenario, meta):
        require_prepaid(ledger, meta, audio=False)
        bank = TracedBank(**simulation_bank_options(scenario))
        try:
            model = MeteredModel(OpenAIChatModel(api_key=key, model_id=MODEL_ID), caps)
            agent = Agent(model, bank, code_spoken_readback=decision["code_spoken"])
            if agent.prompt_sha256 != prompt or active_agent_code_sha256() != code_sha:
                raise ValueError("The prompt or agent changed after reservation")
            result = replay_call(agent, bank)
            usage = model.measurements()
            receipted = verify_receipts(result["model_events"], usage)
            receipt = model.receipt()
            reason = result["reason"] or (None if receipted else "incomplete_model_receipts")
            return {**meta, **result, "model_usage":usage, "verified_receipts":receipted,
                    "llm_nusd":receipt.llm if receipt is not None else None,
                    "grade":result.get("grade", {"passed":reason is None, "reason":reason or "all_checks_passed"}),
                    "wall_seconds":bank.elapsed() / 1000}, receipt
        finally:
            bank.close()

    run_batch(out, [(case, "text", 1)], config, ledger, work, lambda _: bound, workers=1)
    rows = [json.loads(line) for line in (out / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    if len(rows) != 1:
        print(json.dumps({"journal":str(out), "grade":{"passed":False, "reason":"incomplete_journal"}}))
        return 1
    row = rows[0]
    summary = {"journal":str(out), **{k:row.get(k) for k in
               ("call_id", "attempt", "termination", "reason", "checks", "verified_receipts", "llm_nusd", "grade")}}
    wiring_verified = row.get("agent_code_sha256") == code_sha and row.get("readback_decision") == decision
    if decision_error:
        summary.update(applied_wiring_verified=wiring_verified, agent_code_sha256=code_sha,
                       code_spoken_readback=decision["code_spoken"], readback_source_sha256=decision["source_sha256"],
                       observed_d3_code_spoken=decision["observed_d3"]["code_spoken"])
    print(json.dumps(summary))
    return 0 if row["grade"]["passed"] and row.get("verified_receipts") and wiring_verified else 1


if __name__ == "__main__":
    raise SystemExit(main())
