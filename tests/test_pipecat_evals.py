from copy import deepcopy
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from battery.pipecat_evals import PIPECAT_VERSION, SMOKE_DIR, UnsupportedEval, export_scenario, replay
from battery.scenario import load_scenario
from runner.calls import text_call


VERIFIED_FUNDS = SMOKE_DIR / "smoke-single-verified-funds.yaml"


def pinned_evals_installed():
    try:
        return version("pipecat-ai") == PIPECAT_VERSION
    except PackageNotFoundError:
        return False


class PipecatExportTests(unittest.TestCase):
    def test_export_compatible_turns_and_reject_dynamic_route(self):
        scenario = load_scenario(VERIFIED_FUNDS)
        dynamic = load_scenario(SMOKE_DIR / "smoke-barge-replace-confirmation-after-interruption.yaml")
        with TemporaryDirectory() as output:
            path = Path(output) / "export.yaml"
            export_scenario(scenario, path)
            turns = yaml.safe_load(path.read_text(encoding="utf-8"))["scenarios"][0]["turns"]
            self.assertEqual(len(turns), 2)
            self.assertEqual(turns[1]["expect"][0]["event"], "function_call")
            self.assertEqual(turns[1]["expect"][0]["calls"], scenario["nodes"]["t2"]["control"])
            with self.assertRaises(UnsupportedEval):
                export_scenario(dynamic, path)


@unittest.skipUnless(pinned_evals_installed(), f"requires Pipecat {PIPECAT_VERSION}")
class PipecatOfflineIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_parser_and_driver_check_arguments_and_deadlines(self):
        scenario = load_scenario(VERIFIED_FUNDS)
        record, _ = text_call(scenario, {}, service="fake")
        with TemporaryDirectory() as output, patch(
            "socket.create_connection", side_effect=AssertionError("Network in Pipecat replay")
        ):
            path = Path(output) / "export.yaml"
            export_scenario(scenario, path, timeout_ms=250)
            passed = await replay(path, record)
            self.assertTrue(passed.passed, passed.failures)
            self.assertEqual([turn.status for turn in passed.turns], ["passed", "passed"])
            self.assertEqual(sum(len(turn.expectations) for turn in passed.turns), 3)

            wrong_argument = deepcopy(record)
            wrong_argument["tool_calls"][0]["args"]["date_of_birth"] = "1985-11-08"
            failed_args = await replay(path, wrong_argument)
            self.assertFalse(failed_args.passed)
            self.assertIn("function_args_mismatch", {failure.kind for failure in failed_args.failures})

            late = deepcopy(record)
            late["transcript"][1]["t_ms"] += 1000
            failed_timing = await replay(path, late)
            self.assertFalse(failed_timing.passed)
            self.assertEqual(failed_timing.failures[0].kind, "timeout")
            self.assertEqual(failed_timing.turns[1].status, "not_run")
