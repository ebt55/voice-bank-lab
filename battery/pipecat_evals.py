"""Run the upstream Pipecat scripted driver against local fake smoke traces."""

import argparse
import asyncio
from contextlib import suppress
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import tempfile
import time

import yaml

from battery.scenario import load_pack, validate
from runner.calls import FixtureModel, text_call


PIPECAT_VERSION = "1.16.0"
SMOKE_DIR = Path(__file__).resolve().parent / "scenarios" / "smoke"


class UnsupportedEval(ValueError):
    """The local scenario cannot be exported as a literal scripted eval."""


def export_scenario(scenario, path, *, timeout_ms=1000):
    if scenario.get("split") != "smoke":
        raise UnsupportedEval("Pipecat replay accepts the smoke split")
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 10000:
        raise ValueError("The scripted turn budget must be 1–10000 ms")
    validate(scenario)
    current = scenario["start"]
    nodes = scenario["nodes"]
    turns = []
    seen = set()
    while current:
        node = nodes[current]
        if current in seen or node.get("branches") or "offset_ms" in node or "barge_timing" in node:
            raise UnsupportedEval("Caller branches, cycles and interruption timing need the project runner")
        seen.add(current)
        if len(seen) > 16:
            raise UnsupportedEval("The scenario exceeds the project runner's turn limit")
        calls = node.get("control", [])
        if any(value in ("$pending", "*") for call in calls for value in call["args"].values()):
            raise UnsupportedEval("A scripted tool argument is resolved at runtime")
        expect = []
        if calls:
            expect.append({"event": "function_call", "within_ms": timeout_ms, "calls": calls})
        response = {"event": "llm_response", "within_ms": timeout_ms}
        if node.get("reply"):
            response["text_contains"] = node["reply"]
        expect.append(response)
        turns.append({"user": node["say"], "expect": expect})
        current = node.get("next")
    if seen != nodes.keys():
        raise UnsupportedEval("The scenario has turns outside its fallback path")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(
        {"name": scenario["id"], "scenarios": [{"name": "local-fake", "turns": turns}]},
        allow_unicode=True, sort_keys=False,
    ), encoding="utf-8")


def _captured_turns(record):
    if (record.get("split"), record.get("transport"), record.get("model_id")) != (
            "smoke", "text", FixtureModel.model_id):
        raise UnsupportedEval("Replay accepts only a local fake text smoke record")
    transcript = record["transcript"]
    truth = record["caller_truth"]
    if len(transcript) != 2 * len(truth):
        raise ValueError("Smoke trace is missing caller or agent turns")
    turns = []
    calls = iter(record["tool_calls"])
    call = next(calls, None)
    for index, caller in enumerate(truth):
        user, agent = transcript[index * 2:index * 2 + 2]
        if (user["role"], agent["role"]) != ("caller", "agent") or not agent["completed"]:
            raise UnsupportedEval("Replay requires a completed text response on each turn")
        next_seq = truth[index + 1]["seq"] if index + 1 < len(truth) else float("inf")
        start_ms = user["t_ms"]
        events = []
        while call is not None and call["seq"] < next_seq:
            if call["seq"] <= caller["seq"]:
                raise ValueError("Smoke trace places a tool call before its user turn")
            events.append((call["t_ms"] - start_ms, {
                "type": "function_call", "name": call["name"], "args": call["args"],
            }))
            call = next(calls, None)
        if agent["text"]:
            events.append((agent["t_ms"] - start_ms, {"type": "llm_response", "text": agent["text"]}))
        if any(offset < 0 for offset, _ in events):
            raise ValueError("Smoke trace has a negative event offset")
        turns.append((user["text"], events))
    return turns


class _ReplayClient:
    """The text-send surface used by EvalScriptDriver, with scheduled local events."""

    has_user_tts = False

    def __init__(self, stream, turns):
        self.stream = stream
        self.turns = iter(turns)
        self.output = None

    async def send_text(self, text):
        expected, events = next(self.turns)
        if text != expected:
            raise ValueError("Export and fake trace disagree on the caller turn")
        if self.output is not None:
            await self.output
        self.output = asyncio.create_task(self._emit(events))

    async def _emit(self, events):
        start = time.monotonic()
        for offset_ms, event in events:
            remaining = start + offset_ms / 1000 - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)
            await self.stream.append(event)

    async def close(self):
        if self.output is not None:
            self.output.cancel()
            with suppress(asyncio.CancelledError):
                await self.output


async def replay(path, record):
    if version("pipecat-ai") != PIPECAT_VERSION:
        raise ValueError(f"The smoke replay expects Pipecat {PIPECAT_VERSION}")
    from pipecat.evals.events import EvalEventStream
    from pipecat.evals.results import EvalTrace
    from pipecat.evals.scenario import EvalScenarioFile
    from pipecat.evals.script import EvalScriptScenario
    from pipecat.evals.script_driver import EvalScriptDriver

    exported = EvalScenarioFile.load(path)
    turns = _captured_turns(record)
    if len(exported) != 1:
        raise ValueError("Replay expects one exported scenario")
    script = next(iter(exported))
    if (not isinstance(script, EvalScriptScenario) or exported.name != record["scenario_id"]
            or len(script.turns) != len(turns)):
        raise ValueError("Export and fake trace disagree on the recorded scenario")
    trace = EvalTrace()
    trace.start()
    stream = EvalEventStream(bot_audio=False, trace=trace)
    client = _ReplayClient(stream, turns)

    async def ignore_progress(_):
        pass

    driver = EvalScriptDriver(
        scenario=script, default_timeout_ms=1000, client=client, stream=stream,
        judge=None, trace=trace, progress=ignore_progress,
    )
    start = time.monotonic()
    try:
        failures = await driver.run()
        return driver.result(
            failures=failures, duration_ms=round((time.monotonic() - start) * 1000),
            events_seen=stream.events_seen, debug_log=trace.lines,
        )
    finally:
        await client.close()
        await driver.close()


async def _run_smokes(scenarios, directory):
    rows = []
    for scenario in scenarios:
        path = directory / (scenario["id"] + ".yaml")
        try:
            export_scenario(scenario, path)
        except UnsupportedEval as error:
            rows.append({"scenario": scenario["id"], "status": "unsupported", "reason": str(error)})
            continue
        record, _ = text_call(scenario, {}, service="fake")
        result = await replay(path, record)
        rows.append({
            "scenario": scenario["id"],
            "upstream_name": result.scenario_name,
            "status": "passed" if result.passed else "failed",
            "turns": [turn.status for turn in result.turns],
            "assertions": sum(len(turn.expectations) for turn in result.turns),
            "failure_kinds": [failure.kind for failure in result.failures],
        })
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", help="Run one scenario id from the repository smoke pack")
    parser.add_argument("--output-dir", type=Path, help="Keep the exported YAML files and summary here")
    args = parser.parse_args()
    try:
        if version("pipecat-ai") != PIPECAT_VERSION:
            parser.error(f"Pipecat {PIPECAT_VERSION} is required. Use the WebRTC probe environment.")
    except PackageNotFoundError:
        parser.error(f"Pipecat {PIPECAT_VERSION} is required. Use the WebRTC probe environment.")
    all_smokes = load_pack(SMOKE_DIR, "smoke")
    scenarios = [item for item in all_smokes if not args.scenario or item["id"] == args.scenario]
    if not scenarios:
        parser.error("Unknown smoke scenario id")
    if args.output_dir is None:
        with tempfile.TemporaryDirectory() as temporary:
            rows = asyncio.run(_run_smokes(scenarios, Path(temporary)))
    else:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        rows = asyncio.run(_run_smokes(scenarios, args.output_dir))
    report = {"pipecat_version": PIPECAT_VERSION, "source": "local_fake_text_smoke_trace", "runs": rows}
    output = json.dumps(report, indent=2) + "\n"
    if args.output_dir is not None:
        (args.output_dir / "summary.json").write_text(output, encoding="utf-8")
    print(output, end="")
    statuses = {row["status"] for row in rows}
    return 0 if "passed" in statuses and "failed" not in statuses else 1


if __name__ == "__main__":
    raise SystemExit(main())
