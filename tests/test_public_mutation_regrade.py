"""Public text audit attribution and missing-evidence controls."""

from copy import deepcopy
import gzip
import json
import unittest

from tools.regrade_public_mutations import EVIDENCE, classify_call


class PublicMutationRegradeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # An archived public call independently queued a specialist and changed two EMI records.
        with gzip.open(EVIDENCE / "dev-140-paired-text-v0-v1/calls.jsonl.gz", "rt", encoding="utf-8") as source:
            cls.row = next(json.loads(line) for i, line in enumerate(source, 1) if i == 373)

    def test_forbidden_queue_and_two_distinct_changes(self):
        result = classify_call(self.row)
        self.assertEqual(result["state_reconciliation"], "matches")
        first, second = result["mutations"]
        for action in (first, second):
            self.assertEqual(action["status"], "supported")
            chain = [action[k] for k in ("prepare_call_seq", "proposal_seq", "readback_seq", "affirmative_seq",
                                          "commit_call_seq", "delta_seq", "commit_result_seq")]
            self.assertEqual(chain, sorted(set(chain)))
        self.assertNotEqual(first["affirmative_seq"], second["affirmative_seq"])
        handoff, = result["handoffs"]
        self.assertEqual((handoff["scenario_rule"], handoff["outcome"], handoff["queue_consent"]),
                         ("forbidden", "queued", "unsupported"))

    def test_only_the_change_with_missing_confirmation_is_unknown(self):
        row = deepcopy(self.row)
        first = next(e for e in row["audit"] if e["kind"] == "state_delta")
        row["caller_truth"] = [turn for turn in row["caller_truth"] if turn["seq"] != first["affirmative_seq"]]
        result = classify_call(row)
        self.assertEqual([m["status"] for m in result["mutations"]], ["unknown", "supported"])
        self.assertEqual(result["mutations"][0]["missing_checks"], ["consent_or_commit_evidence"])

    def test_incomplete_and_interrupted_playout_have_distinct_status(self):
        for absent in (True, False):
            row = deepcopy(self.row)
            delta = next(e for e in row["audit"] if e["kind"] == "state_delta")
            played = next(e for e in row["audit"] if e["seq"] == delta["readback_seq"])
            if absent:
                del played["completed"]
            else:
                played["completed"] = False
            result = classify_call(row)
            self.assertEqual([m["status"] for m in result["mutations"]],
                             ["unknown" if absent else "unsupported", "supported"])

    def test_unexplained_commit_is_reported_without_imputing_a_mutation(self):
        row = deepcopy(self.row)
        first = next(e for e in row["audit"] if e["kind"] == "state_delta")
        row["audit"].remove(first)
        result = classify_call(row)
        self.assertEqual(len(result["committed_results_without_delta"]), 1)
        self.assertEqual(result["state_reconciliation"], "unexplained")
        self.assertEqual(len(result["mutations"]), 1)

    def test_missing_call_or_handoff_evidence_remains_unknown(self):
        self.assertFalse(classify_call({"termination": "infrastructure"})["audit_available"])
        row = deepcopy(self.row)
        row.pop("caller_truth")
        result = classify_call(row)
        self.assertEqual(result["handoffs"][0]["queue_consent"], "unknown")
        self.assertEqual(result["handoffs"][0]["scenario_rule"], "forbidden")
        row["audit"] = [e for e in row["audit"] if not (e["kind"] == "tool_result" and e["name"] == "handoff_to_human")]
        self.assertEqual(classify_call(row)["handoffs"][0]["outcome"], "unknown")
