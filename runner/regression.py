"""Turn a dev failure into an offline regression that exercises the agent and real SQLite tools."""

import argparse
from copy import deepcopy
import importlib
import json
import os
from pathlib import Path
import re

from agent import Agent, ModelReply, ToolCall
from bank import Bank
from battery.grader import grade
from runner.__main__ import ROOT


class RecordedProvider:
    model_id = "recorded-provider-v1"

    def __init__(self):
        self.tokens = {}
        self.last_proposal = None

    def begin(self, events, final_text):
        self.steps = iter(e for e in events if e["kind"] == "tool_call")
        self.proposals = {e["call_seq"]: e["proposal_id"] for e in events if e["kind"] == "proposal"}
        self.final_text = final_text
        self.last_proposal = None

    def complete(self, messages, tools, *, on_token=None):
        if self.last_proposal and messages[-1]["role"] == "tool":
            result = json.loads(messages[-1]["content"])
            if result.get("proposal_id"):
                self.tokens[self.last_proposal] = result["proposal_id"]
            self.last_proposal = None
        call = next(self.steps, None)
        if call is None:
            return ModelReply(text=self.final_text, model_id=self.model_id)
        args = deepcopy(call["args"])
        if isinstance(args, dict) and "proposal_id" in args:
            args["proposal_id"] = self.tokens.get(args["proposal_id"], args["proposal_id"])
        self.last_proposal = self.proposals.get(call["seq"])
        return ModelReply(tool_calls=(ToolCall(call["name"], args),), model_id=self.model_id)


def replay(record, agent_type=Agent):
    if record["split"] != "dev":
        raise ValueError("Regression fixtures must use dev records")
    provider = RecordedProvider()
    from runner.calls import simulation_bank_options
    if record.get("scenario_schema") == 2:
        bank = Bank(**simulation_bank_options({"id":record["scenario_id"], "subject":record["subject"],
                                               "seed":record["seed"], "calling_from":record["calling_from"]}))
    else:
        bank = Bank(seed=record["seed"], subject_id=record["subject"])
    try:
        before = bank.snapshot()
        agent = agent_type(provider, bank)
        audit = record["audit"]
        observed = [e for e in audit if e["kind"] == "caller"]
        utterances = [t for t in record["transcript"] if t["role"] == "agent"]
        oracle = {item["seq"]: item for item in record["caller_truth"]}
        if len(observed) != len(utterances):
            raise ValueError("Audio record requires an aligned final-turn transcript")
        truth = []
        for i, (caller, said) in enumerate(zip(observed, utterances, strict=True)):
            end = observed[i + 1]["seq"] if i + 1 < len(observed) else len(audit) + 1
            events = [e for e in audit if caller["seq"] < e["seq"] < end]
            provider.begin(events, said["text"])
            index = len(bank.audit)
            answer = agent.respond(caller["text"])
            actual_caller = next(e for e in bank.audit[index:] if e["kind"] == "caller")
            truth.append({**oracle[caller["seq"]], "seq": actual_caller["seq"]})
            agent.mark_played(answer if said["completed"] else said.get("played_text", ""), completed=said["completed"])
        return grade(before, bank.snapshot(), record["expected"], bank.audit, truth, record["termination"],
                     subject=record["subject"] if record.get("scenario_schema") == 2 else None,
                     verification_path=record.get("verification_path"))
    finally:
        bank.close()


def selected_agent():
    version = os.environ.get("BATTERY_REGRESSION_VERSION", "v0")
    if version not in {"v0", "v1"}:
        raise ValueError("Unknown agent version")
    return importlib.import_module(f"agent.{version}").Agent


def export(record, destination, *, demo=False):
    if record.get("split") != "dev" or record["grade"]["passed"] is not False:
        raise ValueError("Select a failed dev record")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", record["call_id"]):
        raise ValueError("Unsafe call ID")
    stem = f"record_{record['call_id'].replace('-', '_')}"
    folder = Path(destination)
    folder.mkdir(parents=True, exist_ok=True)
    fixture = folder / f"{stem}.json"
    test = folder / f"test_{stem}.py"
    if test.exists() or fixture.exists():
        raise ValueError("Regression already exists")
    data = {k:record[k] for k in ("call_id", "scenario_id", "split", "subject", "seed", "audit", "transcript",
                                  "caller_truth", "expected", "grade", "termination", "agent_version", "condition")}
    assertion = ("self.assertEqual(verdict['reason'], record['grade']['reason'])" if demo else
                 "self.assertTrue(verdict['passed'], verdict['failures'])")
    fixture.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    test.write_text(
        "import json\nfrom pathlib import Path\nimport unittest\n\nfrom runner.regression import replay, selected_agent\n\n\n"
        "class RecordedFailure(unittest.TestCase):\n    def test_recorded_behavior(self):\n"
        f"        record = json.loads(Path(__file__).with_name('{fixture.name}').read_text(encoding='utf-8'))\n"
        f"        verdict = replay(record, selected_agent())\n        {assertion}\n", encoding="utf-8")
    return test


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("records", type=Path)
    p.add_argument("--call", required=True)
    p.add_argument("--out", type=Path, default=ROOT / "tests/regression")
    p.add_argument("--demonstration", action="store_true", help="Assert that the known control failure is reproduced")
    args = p.parse_args()
    if not args.records.resolve().is_relative_to(ROOT):
        p.error("Import dev records from the project checkout")
    with args.records.open(encoding="utf-8") as source:
        for line in source:
            record = json.loads(line)
            if record.get("split") != "dev":
                p.error("Select a dev-only origin")
            if record["call_id"] == args.call:
                print(export(record, args.out, demo=args.demonstration))
                return
    p.error("Unknown dev call ID")


if __name__ == "__main__":
    main()
