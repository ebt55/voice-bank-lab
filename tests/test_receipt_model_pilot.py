"""Funded-pilot planning, anonymous common grading and durable accounting, entirely offline."""

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent.model import MODEL_ID, ModelReply, TokenUsage, ToolCall, reasoning_effort_for
from runner.budget import Ledger
from runner.calibration import digest
from tools import receipt_model_pilot as pilot


class LocalProvider:
    """Exercise the normal metered text adapter with deterministic replies and no connection."""
    calls = 0

    def __init__(self, *, api_key, model_id):
        self.model_id = model_id
        self.reasoning_effort = reasoning_effort_for(model_id)

    def complete(self, messages, tools, *, on_first_delta, **kwargs):
        type(self).calls += 1
        on_first_delta()
        last = messages[-1]
        calls = ()
        if last["role"] == "tool":
            calls = (ToolCall("get_balance", {}),)
        elif "November" in last["content"]:
            calls = (ToolCall("verify_identity", {"date_of_birth": "1985-11-07", "full_name": "", "mobile_last4": ""}),)
        return ModelReply(text="What is your date of birth?", tool_calls=calls, model_id=self.model_id,
                          request_id=f"local-test-{self.calls}", usage=TokenUsage(10, 8))


class ReceiptModelPilotTests(unittest.TestCase):
    def test_dry_plan_reads_pinned_baseline_and_never_initializes_funding(self):
        with patch.object(pilot, "project_ledger", side_effect=AssertionError("No funding in dry preview")), \
                patch.object(pilot, "key_from_local", side_effect=AssertionError("No credentials in dry preview")), \
                redirect_stdout(StringIO()) as visible:
            self.assertEqual(pilot.main([]), 0)
        plan = json.loads(visible.getvalue())
        self.assertEqual((plan["mode"], plan["public_scenarios"], plan["repeats"], plan["model_id"]),
                         ("dry_run", 10, 1, MODEL_ID))
        self.assertEqual((plan["per_attempt_nusd"], plan["first_attempts_max_nusd"],
                          plan["including_retry_max_nusd"], plan["speech_max_nusd"]), (7_600_000, 76_000_000, 152_000_000, 0))
        self.assertEqual((plan["historical"]["observed"], plan["historical"]["task_pass"], plan["historical"]["writes"],
                          plan["historical"]["normal_endings"]), (30, 27, 20, 29))
        self.assertEqual(plan["historical_provider"], {"requests": 190, "receipt_cost_nusd": 38_336_250})
        jobs, config, _ = pilot.plan()
        self.assertEqual(plan["plan_sha256"], digest(config))
        self.assertEqual(len(config["public_input_files"]), len(jobs))

    def test_version_and_saved_scores_are_absent_from_the_common_grader(self):
        jobs, _, _ = pilot.plan()
        raw = pilot.archive_rows()[0]
        case = next(case for case, _, _ in jobs if case["id"] == raw["scenario_id"])
        trial = pilot.blind_input(raw, case)
        self.assertFalse({"call_id", "agent_version", "grade", "repeat", "model_events", "suite", "scenario_id"} & trial.keys())
        for event in trial["audit"]:
            self.assertNotIn("t_ms", event)
            self.assertFalse({"receipt", "receipt_delivered", "spoken_text", "consent"} & event.get("result", {}).keys())
        altered = deepcopy(raw)
        altered["agent_version"] = "concealed"
        altered["grade"] = {"passed": False}
        self.assertEqual(trial, pilot.blind_input(altered, case))
        self.assertEqual(pilot.blind_score(trial)["passed"], raw["grade"]["passed"])

    def test_single_funded_slot_uses_normal_adapter_settles_once_and_joins_blind_review(self):
        jobs, config, bound = pilot.plan()
        selected = [job for job in jobs if job[0]["id"] == "smoke-single-verified-funds"]
        with TemporaryDirectory() as tmp, patch("runner.calls.OpenAIChatModel", LocalProvider):
            work = Path(tmp) / "journal"
            ledger = Ledger(Path(tmp) / "test_ledger", calibration=True)
            LocalProvider.calls = 0
            first = pilot.run_pilot(work, selected, config, bound, ledger, "local-test-only")
            before = LocalProvider.calls
            self.assertGreater(before, 0)
            self.assertEqual(pilot.run_pilot(work, selected, config, bound, ledger, "local-test-only"), first)
            self.assertEqual(LocalProvider.calls, before)
            summary = pilot.compare(jobs, pilot.archive_rows(), first, destination=work)
            self.assertEqual((summary["blind_scores"], summary["totals"]["v1"]["task_pass"],
                              summary["totals"]["v1"]["observed"], summary["totals"]["v1"]["assigned"]), (31, 1, 1, 10))
            cost = pilot.settlement(work, ledger)
            self.assertEqual((cost["attempts"], cost["settled_nusd"], cost["unsettled_liability_nusd"]),
                             (1, summary["provider"]["v1"]["receipt_cost_nusd"], 0))
            for file in ("blind-inputs.jsonl", "blind-scores.jsonl", "unblinding-key.jsonl", "comparison.json"):
                self.assertTrue((work / file).is_file())
            with self.assertRaisesRegex(ValueError, "every fixed assignment"):
                pilot.compare(jobs, pilot.archive_rows(), first, complete=True)
            changed = [{**first[0], "manifest_sha256": "different"}]
            with self.assertRaisesRegex(ValueError, "pinned"):
                pilot.compare(jobs, pilot.archive_rows(), changed)

    def test_a_new_checkout_cannot_create_an_alternative_live_ledger(self):
        with TemporaryDirectory() as tmp, patch.object(pilot, "ROOT", Path(tmp)), \
                patch.object(pilot, "project_ledger", side_effect=AssertionError("Unfunded checkout")):
            with self.assertRaisesRegex(ValueError, "existing credit-only"):
                pilot.shared_ledger()
            self.assertEqual(list(Path(tmp).iterdir()), [])
