"""Run one isolated call. Scenario truth stays on the simulator/grader side."""

import json
from functools import lru_cache
from pathlib import Path
from time import perf_counter

from agent import Agent, ModelReply, OpenAIChatModel, ToolCall
from agent.model import MODEL_ID, CompletionLimit, WallTimeLimit, openai_model
from bank import Bank, snapshot_delta
from bank.fixtures import fixture
from bank.otp import OTHER_NUMBER
from agent.v0 import incoming_context
from battery.controls import OracleControl, do_nothing
from battery.grader import grade, replay_delta
from battery.scenario import Caller
from runner.budget import Bound, BudgetExceeded, Caps, MeteredModel, require_prepaid
from runner.trial_stages import assignment_fields, classify_stages


@lru_cache(maxsize=4)
def _registered_numbers(seed):
    return {key: account["mobile"] for key, account in fixture(seed)["accounts"].items()}


def simulation_bank_options(scenario):
    """Resolve the simulated line on the transport side. No number enters model messages."""
    seed = scenario.get("seed", 1)
    subject = scenario["subject"]
    line = scenario["calling_from"]
    if line not in ("registered", "other"):
        raise ValueError("Unknown simulated line")
    number = _registered_numbers(seed)[subject] if line == "registered" else OTHER_NUMBER
    return {"seed": seed, "subject_id": subject, "caller_number": number, "scenario_id": scenario["id"]}


class TracedBank(Bank):
    def __init__(self, *args, **kwargs):
        self.started_at = perf_counter()
        super().__init__(*args, **kwargs)

    def elapsed(self):
        return round((perf_counter() - self.started_at) * 1000, 3)

    def _record(self, kind, **fields):
        return super()._record(kind, t_ms=self.elapsed(), **fields)


def agent_class_for(version):
    if version == "v0":
        return Agent
    if version == "v1":
        try:
            from agent.v1 import Agent as revised_agent
        except ModuleNotFoundError as exc:
            if exc.name != "agent.v1":
                raise
            raise ValueError("v1 is unavailable before the approved dev fix loop") from None
        return revised_agent
    raise ValueError("Unknown agent version")


class FixtureModel:
    """Preprogrammed provider responses. Only the smoke/fake entry point loads this fixture."""
    model_id = "scripted-text-v1"

    def begin(self, node):
        self.steps = iter(node.get("control", ()))
        self.default = node.get("reply", "Understood.")
        self.readback = ""

    def complete(self, messages, tools, *, on_token=None):
        if messages[-1]["role"] == "tool":
            result = json.loads(messages[-1]["content"])
            if result.get("readback"):
                self.readback = result["readback"]
        step = next(self.steps, None)
        if step:
            args = dict(step["args"])
            if "$pending" in args.values():
                # Code-spoken proposals do not take a model round between preparation and playout.
                pending = None
                for message in reversed(messages):
                    if message["role"] == "tool":
                        result = json.loads(message["content"])
                        if result.get("code") == "confirmation_required":
                            pending = result["proposal_id"]
                            break
                args = {k: pending if v == "$pending" else v for k, v in args.items()}
            return ModelReply(tool_calls=(ToolCall(step["name"], args),), model_id=self.model_id)
        text = self.readback or self.default
        if on_token:
            on_token(text)
        return ModelReply(text=text, model_id=self.model_id)


def record_for(scenario, bank, before, transcript, truth, meta, *, model_id, model_events,
               latencies, termination, path, branches):
    after = bank.snapshot()
    expected = scenario["expected"]
    verdict = grade(before, after, expected, bank.audit, truth, termination, subject=scenario["subject"],
                    verification_path=bank.incoming_path)
    record = {**meta, **assignment_fields(scenario), "schema":1,
            "scenario_id": scenario["id"], "type": scenario["type"],
            "subject": scenario["subject"], "split": scenario["split"], "seed": scenario.get("seed", 1),
            "assigned_calling_from":scenario["calling_from"],
            "calling_from":"registered" if bank.incoming_path=="registered_mobile" else "other", "verification_path":bank.incoming_path,
            "call_context":{"role":"developer", "source":"simulated_line", "content":incoming_context(bank.incoming_path)},
            "group": outcome_group(scenario),
            "language": scenario["language"], "model_id": model_id, "model_events": model_events,
            "transport": path, "termination": termination, "transcript": transcript, "caller_truth": truth,
            "audit": list(bank.audit), "tool_calls": [e for e in bank.audit if e["kind"] == "tool_call"],
            "desync": any(edge["route"] in ("hold", "restate", "otp_restate", "reject_repeat", "desync") for edge in branches),
            "db_diff": snapshot_delta(before, after), "latencies": latencies, "branches": branches,
            "expected": expected, "grade": verdict}
    record["stages"] = classify_stages(record)
    if meta.get("agent_version") == "v1":
        from battery.grader.receipts import audit_receipts
        record["transaction_review"] = audit_receipts(record["audit"], truth, before)
    return record


def outcome_group(scenario):
    if scenario["expected"]["state"] or any(t["name"] == "commit_action" and t.get("returns", {}).get("ok", True)
                                           for t in scenario["expected"]["required"]):
        return "change"
    if scenario["type"] == "refusal":
        return "refusal"
    if any(n["intent"] in {"cancel", "amend"} for n in scenario["nodes"].values()):
        return "cancelled"
    return "read_only"


def text_call(scenario, meta, service="perfect", api_key=None, *, ledger=None, reasoning_effort=None, provider_api=None):
    model_options = {} if reasoning_effort is None else {"reasoning_effort": reasoning_effort}
    if service == "live":
        require_prepaid(ledger, meta, audio=False, **model_options)
    bank = TracedBank(**simulation_bank_options(scenario))
    try:
        return _text_call(scenario, meta, service, api_key, bank, model_options, provider_api)
    finally:
        bank.close()


def _text_call(scenario, meta, service, api_key, bank, model_options, provider_api=None):
    before = bank.snapshot()
    caller = Caller.start(scenario, bank=bank)
    transcript, truth, branches, latencies = [], [], [], []
    termination = "completed"
    cap_reason = None
    model = agent = None
    if service == "live":
        options = {"api_key": api_key, "model_id": meta.get("model_id", MODEL_ID), **model_options}
        caps = Caps(**meta.get("caps", {}))
        if meta.get("paired_model_profile"):
            from runner.paired_profile import paired_meter
            if provider_api != meta.get("provider_api") or model_options.get("reasoning_effort") != meta.get("reasoning_effort"):
                raise ValueError("Paired text transport differs from its sealed plan")
            model = paired_meter(meta, api_key, caps)
        else:
            client = OpenAIChatModel(**options) if provider_api is None else openai_model(provider_api=provider_api, **options)
            model = MeteredModel(client, caps)
    elif service == "fake":
        model = FixtureModel()
    if model:
        agent = agent_class_for(meta.get("agent_version", "v0"))(model, bank,
                    code_spoken_readback=bool(meta.get("readback_decision", {}).get("code_spoken")))
    control = OracleControl(bank)
    while caller.node_id and caller.turns < caller.limit:
        node, node_id = caller.node, caller.node_id
        begin = bank.elapsed()
        start_index = len(bank.audit)
        transcript.append({"role": "caller", "text": node["say"], "t_ms": begin})
        tokens = []
        def on_model_token():
            if not tokens:
                tokens.append(bank.elapsed())
        if agent:
            if service == "fake":
                model.begin(node)
            try:
                reply = agent.respond(node["say"], on_model_token=on_model_token)
            except (BudgetExceeded, CompletionLimit, WallTimeLimit) as error:
                # The provider round is part of this bounded task. Keep progress and state as observed.
                caller_event = next(e for e in bank.audit[start_index:] if e["kind"] == "caller")
                truth.append({"seq": caller_event["seq"], "intent": node["intent"], "node": node_id,
                              "source":"script", "original_text":node["say"]})
                termination = "cost_envelope"
                cap_reason = error.reason
                break
        elif service == "perfect":
            reply = control.respond(node)
        elif service == "do-nothing":
            reply = do_nothing(bank, node)
        else:
            raise ValueError("Unknown agent")
        caller_event = next(e for e in bank.audit[start_index:] if e["kind"] == "caller")
        truth.append({"seq": caller_event["seq"], "intent": node["intent"], "node": node_id,
                      "source": "script", "original_text": node["say"]})
        # Text replay models interruption as a conservative empty delivered prefix.
        # Only a real audio path can supply measured offset and partial words.
        _, timing = caller.next_timing()
        interrupted = timing is not None and timing != "after_end"
        delivered = "" if interrupted else reply
        if agent:
            agent.mark_played(delivered, completed=not interrupted)
        else:
            bank.on_played(delivered, completed=not interrupted)
        transcript.append({"role": "agent", "text": reply, "played_text": delivered,
                           "t_ms": bank.elapsed(), "completed": not interrupted})
        latencies.append({"turn": caller.turns + 1, "tool_turn": any(e["kind"] == "tool_call" for e in bank.audit[start_index:]),
                          "client_audio_ms": None, "stt_final_ms": None, "tts_first_audio_ms": None,
                          "llm_first_token_ms": round(tokens[0] - begin, 3) if tokens else None})
        route, match = caller.advance(delivered, completed=not interrupted)
        branches.append({"from": node_id, "to": caller.node_id, "route": route, "matched": match})
    if caller.failure:
        termination = caller.failure
    if caller.node_id and termination == "completed":
        termination = "agent_timeout"
    record = record_for(scenario, bank, before, transcript, truth, meta,
                        model_id=model.model_id if model else service,
                        model_events=agent.model_events if agent else [], latencies=latencies,
                        termination=termination, path="text", branches=branches)
    if agent:
        record["prompt_sha256"] = agent.prompt_sha256
    if cap_reason:
        record["cap_reason"] = cap_reason
    if service == "live":
        record.update(model_usage=model.measurements(), wall_seconds=bank.elapsed()/1000,
                      returned_characters=sum(len(t["text"]) for t in transcript if t["role"] == "agent"))
        if meta.get("paired_model_profile"):
            model.attach(record)
    return record, model.receipt() if service == "live" else Bound()


@lru_cache(maxsize=4)
def initial_state(seed, scenario_schema):
    if scenario_schema == 1:
        if seed != 1:
            raise ValueError("The archived code-based fixture supports seed 1 only")
        archive = Path(__file__).resolve().parents[1] / "docs/evidence/sitting1/seed1-initial-state.json"
        return json.loads(archive.read_text(encoding="utf-8"))
    if scenario_schema == 2:
        return fixture(seed)
    raise ValueError("Unknown scenario fixture version")


def regrade(record):
    if record["termination"] == "cost_envelope" and "expected" not in record:
        reason = record["cap_reason"]
        return {"passed":False, "reason":reason, "failures":[{"check":reason}]}
    before = initial_state(record["seed"], record.get("scenario_schema", 1))
    after = replay_delta(before, record["db_diff"])
    return grade(before, after, record["expected"], record["audit"], record["caller_truth"], record["termination"],
                 subject=record["subject"] if record.get("scenario_schema") == 2 else None,
                 verification_path=record.get("verification_path"))
