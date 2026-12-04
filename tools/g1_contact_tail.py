"""Reconstruct the archived C011 call and fund only the reply to its mobile question."""

import argparse
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from bank.otp import otp_code
from battery.grader import replay_delta
from runner.calibration import PILOT, ROOT
from runner.calls import TracedBank, simulation_bank_options
from tools.g1_cards_text import run_diagnostic
from tools.g1_contact_text import CASE, SUBJECT, applied_decision_error, replay


PREFIX_SHA256 = "1649d1185e1a4d3183a9e522f728a3ee2596dc2119dc46fce1254be156cc7288"
TAIL_CASE = {**CASE, "id": "g1-c011-contact-text-month-name-tail"}
TAIL_CALLER = "Yes, please change my registered mobile to +91 01234 50678."
CAPS = replace(PILOT, input_tokens=48_000, output_tokens=3_500, wall_seconds=90)


def recorded_commit(messages, _):
    prepared = next(json.loads(message["content"]) for message in reversed(messages) if message["role"] == "tool")
    return ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": prepared["proposal_id"]}),))


def recorded_replies(prefix):
    """Use recorded model decisions; the ordinary tools regenerate every bank result."""
    transcript = iter(prefix["transcript"])
    steps, start = [], 0
    for _, reply in zip(transcript, transcript, strict=True):
        events = prefix["audit"][start:reply["played_seq"]]
        start = reply["played_seq"]
        for event in events:
            if event["kind"] == "tool_call":
                steps.append(recorded_commit if event["name"] == "commit_action" else
                             ModelReply(tool_calls=(ToolCall(event["name"], event["args"]),)))
        if not any(event["kind"] in {"otp_sent", "proposal"} for event in events):
            steps.append(ModelReply(reply["text"]))
    if len(steps) != len(prefix["model_events"]):
        raise ValueError("The archived model decisions cannot be mapped to their recorded turns")
    return steps


def reconstruct(agent, bank, prefix):
    source = {row["source_bank_seq"]: row.get("source_original_text", row["original_text"])
              for row in prefix["caller_truth"] if "source_bank_seq" in row}
    before, tail_model = bank.snapshot(), agent.model
    agent.model = ScriptedModel(recorded_replies(prefix))
    try:
        rebuilt = replay(agent, bank, source=source, clarified_dob=True)
    finally:
        agent.model = tail_model

    def untimed(events):
        return json.dumps([{k: v for k, v in row.items() if k != "t_ms"} for row in events], sort_keys=True)

    previous_id, = (row["proposal_id"] for row in prefix["audit"] if row["kind"] == "proposal")
    rebuilt_id, = (row["proposal_id"] for row in rebuilt["audit"] if row["kind"] == "proposal")
    if (untimed(rebuilt["audit"]).replace(json.dumps(rebuilt_id), json.dumps(previous_id)) != untimed(prefix["audit"])
            or any(rebuilt[key] != prefix[key] for key in ("termination", "reason", "checks", "change_proof",
                                                            "transcript", "caller_truth", "db_diff", "grade"))
            or bank.snapshot() != replay_delta(before, prefix["db_diff"]) or bank.has_pending_proposal
            or [(row["issue"], row["code"]) for row in bank.phone_messages] != [(1, otp_code(SUBJECT))]
            or agent.messages[-1] != {"role": "assistant", "content": prefix["transcript"][-1]["played_text"]}
            or len(agent.model_events) != len(prefix["model_events"])):
        raise ValueError("The reconstructed prefix disagrees with the archived audit, state or conversation")
    return {**rebuilt, "before": before, "next_caller": TAIL_CALLER}


def continue_call(agent, bank, *, historical):
    prefix = reconstruct(agent, bank, historical)
    boundary = len(bank.audit)
    result = replay(agent, bank, source={}, prefix=prefix)
    return {**result, "reconstructed_prefix_audit_events": boundary,
            "reconstructed_prefix_model_decisions": len(historical["model_events"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix-journal", type=Path,
                        default=ROOT / "docs/evidence/natural-callers/bank-readback/contact-month-name.jsonl")
    parser.add_argument("--live", action="store_true", help="Fund the tail only after replaying the historical prefix")
    args = parser.parse_args()
    try:
        raw = args.prefix_journal.read_bytes()
        if sha256(raw).hexdigest() != PREFIX_SHA256:
            raise ValueError("The journal does not match the archived month-name control")
        historical, = map(json.loads, raw.splitlines())
        bank = TracedBank(**simulation_bank_options(TAIL_CASE))
        try:
            reconstruct(Agent(ScriptedModel([]), bank, code_spoken_readback=True), bank, historical)
        finally:
            bank.close()
    except (OSError, ValueError) as error:
        parser.error(str(error))
    evidence = {"prefix_call_id": historical["call_id"], "prefix_sha256": PREFIX_SHA256,
                "prefix_source": "reconstructed_from_paid_month_name_trace", "transport": "text",
                "funded_scope": "mobile_restatement_tail_only", "tail_opening": TAIL_CALLER,
                "offline_prefix_fidelity_verified": True, "prefix_paid_requests": 0}
    return run_diagnostic(parser, args, case=TAIL_CASE, replay_call=partial(continue_call, historical=historical),
                          purpose="prefreeze_contact_mobile_tail", directory="g1-contact-mobile-tail",
                          fixture_path=Path(__file__), evidence=evidence, decision_error=applied_decision_error, caps=CAPS,
                          fixture_dependencies=(Path(__file__).with_name("g1_contact_text.py"),))


if __name__ == "__main__":
    raise SystemExit(main())
