"""Inspect ordinary recorded calls from both versions without accessing providers or changing state."""

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from runner.calls import text_call
from tests.scenario_fixtures import card_case
from tools import inspect_transaction as inspect


def example(*, version="v1", question=None):
    case = card_case()
    if question:
        case["nodes"]["ask"]["reply"] = question
    return text_call(case, {"call_id": "public-test", "agent_version": version,
                            "readback_decision": {"code_spoken": True}, "origin": "fake"}, "fake")[0]


class TransactionInspectionTests(unittest.TestCase):
    def test_known_unrelated_and_unknown_questions_keep_the_independent_task_grade(self):
        for words, semantic in (("What is your favorite color?", "unrelated"), ("Can you hear me?", "unrelated"),
                                ("Does that work for you?", "unresolved"), ("Which of the two?", "selection")):
            with self.subTest(words=words):
                row = inspect.inspect_call(example(version="v0", question=words))
                self.assertTrue(row["task_grade"]["agreement"])
                self.assertEqual(row["task_grade"]["replayed"], semantic == "selection")
                selection, = row["clarification"]["details"]
                self.assertEqual(selection["review"], semantic)
                self.assertLess(selection["lookup_seq"], selection["question_seq"])
                self.assertLess(selection["question_seq"], selection["detail_seq"])

    def test_write_needs_scoped_identity_independent_consent_bank_result_and_matching_final_diff(self):
        original = example()
        result = inspect.inspect_call(original)
        write, = result["writes"]
        self.assertTrue(write["authorization_verified"] and write["receipt_verified"])
        self.assertEqual((result["proposals"], result["complete_exact_readbacks"], result["independently_affirmed_proposals"],
                          result["commit_requests"], result["structured_receipts_delivered"]), (1, 1, 1, 1, 1))
        no_source = deepcopy(original)
        for item in no_source["caller_truth"]:
            item.pop("source", None)
        self.assertFalse(inspect.inspect_call(no_source)["writes"][0]["authorization_verified"])
        no_state = {**original, "db_diff": {}}
        bad = inspect.inspect_call(no_state)
        self.assertFalse(bad["final_state_matches_audited_changes"])
        self.assertFalse(bad["writes"][0]["authorization_verified"] or bad["writes"][0]["receipt_verified"])
        wrong = deepcopy(original)
        commit, = (e for e in wrong["audit"] if e["kind"] == "tool_result" and e["name"] == "commit_action")
        commit["result"]["proposal_id"] = "some earlier proposal"
        self.assertFalse(inspect.inspect_call(wrong)["writes"][0]["commit_link_verified"])

    def test_v0_provenance_and_legacy_postcommit_speech_are_reported_as_unobserved(self):
        row = inspect.inspect_call(example(version="v0"))
        self.assertIsNone(row["tools"]["model_requests"])
        self.assertIsNone(row["tools"]["runtime_requests"])
        self.assertEqual(row["tools"]["unattributed_requests"], row["tools"]["bank_calls"])
        self.assertEqual(row["structured_receipts_delivered"], 0)
        self.assertTrue(row["writes"][0]["authorization_verified"])
        self.assertFalse(row["writes"][0]["receipt_verified"])

    def test_known_unrelated_delivered_question_is_visible_when_the_caller_never_answers(self):
        original = example(version="v0", question="What is your favorite color?")
        observed, = original["grade"]["clarification_evidence"]
        incomplete = {**observed, "detail_seq": None}
        detail, = inspect._clarifications(original, {"clarification_evidence": [incomplete]})["details"]
        self.assertFalse(detail["structural_sequence_complete"])
        self.assertEqual(detail["review"], "unrelated")

    def test_actor_attempts_do_not_double_count_a_guard_and_a_bank_refusal(self):
        tools = inspect._bank_tools([
            {"kind": "agent_tool_attempt", "source": "model", "name": "handoff_to_human"},
            {"kind": "tool_guard", "name": "handoff_to_human", "reason": "handoff_consent_required"},
            {"kind": "agent_tool_attempt", "source": "runtime", "name": "commit_action"},
            {"kind": "tool_call", "name": "commit_action"},
            {"kind": "tool_result", "name": "commit_action", "ok": False, "result": {"code": "confirmation_missing"}}])
        self.assertEqual((tools["model_requests"], tools["runtime_requests"], tools["bank_calls"],
                          tools["guard_refusals"], tools["bank_refusals"], tools["unattributed_requests"]), (1, 1, 1, 1, 1, 0))

    def test_missing_record_stages_and_read_only_cli_filter(self):
        partial = {"call_id": "unstarted", "scenario_id": "test", "split": "smoke", "termination": "infrastructure",
                   "audit": [], "grade": {"passed": None, "reason": "retry_exhausted"}, "db_diff": {}}
        missing = inspect.totals([inspect.inspect_call(partial)])
        self.assertEqual(missing["calls_without_bank_audit"], 1)
        self.assertEqual(missing["calls_with_db_diff_checked"], 0)
        self.assertEqual(missing["task_grade"]["unobserved"], 1)
        self.assertEqual(missing["clarification_expectations_known_in_calls"], 0)
        with TemporaryDirectory() as tmp:
            original = Path(tmp) / "public-calls.jsonl"
            data = "\n".join(json.dumps(r) for r in (partial, example())).encode()
            original.write_bytes(data)
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(inspect.main([str(original), "--call-id", "public-test", "--json"]), 0)
            result = json.loads(out.getvalue())
            self.assertEqual(result["stages"]["calls"], 1)
            self.assertEqual(result["calls"][0]["call_id"], "public-test")
            self.assertEqual(original.read_bytes(), data)
            self.assertEqual(list(Path(tmp).iterdir()), [original])
