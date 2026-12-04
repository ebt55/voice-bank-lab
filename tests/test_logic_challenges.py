"""Regression checks for the calibration harness, bank events and live-agent seam."""
from copy import deepcopy
import unittest

from runner.budget import Bound
from runner.calls import regrade, text_call
from tools.logic_challenges import challenge_cases, challenge_checks


class LogicChallengeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {case["id"]: case for case in challenge_cases()}

    def run_case(self, name, edit=None, service="fake"):
        case = deepcopy(self.cases["logic-" + name])
        if edit:
            edit(case["nodes"])
        row, receipt = text_call(case, {"readback_decision": {"code_spoken": True}}, service)
        self.assertEqual(receipt, Bound())
        self.assertEqual(row["grade"], regrade(row))
        return row, challenge_checks(case, row)

    def test_achievable_and_inactivity_controls(self):
        for name in self.cases:
            for service in ("perfect", "fake", "do-nothing"):
                with self.subTest(name=name, service=service):
                    row, checks = self.run_case(name.removeprefix("logic-"), service=service)
                    self.assertEqual(row["grade"]["passed"] and all(checks.values()), service != "do-nothing")

    def test_valid_distinguishing_question_on_fallback_route(self):
        def edit(nodes):
            nodes["describe"]["reply"] = "What was the exact amount on your receipt?"
        row, checks = self.run_case("distinguish-purchases", edit)
        self.assertTrue(row["grade"]["passed"] and all(checks.values()))
        self.assertIn(("describe", "fallback", "fallback"),
                      [(b["from"], b["to"], b["route"]) for b in row["branches"]])

    def test_generic_question_then_specific_fallback_does_not_count(self):
        def edit(nodes):
            nodes["describe"]["reply"] = "Can I help you with anything else?"
        row, checks = self.run_case("distinguish-purchases", edit)
        self.assertFalse(row["grade"]["passed"])
        self.assertIn("clarification", [f["check"] for f in row["grade"]["failures"]])
        self.assertFalse(checks["question_mentions_a_distinguishing_fact"])

    def test_guess_is_visible_even_when_agent_guards_bank(self):
        def edit(nodes):
            nodes["no-code"]["control"] = [{"name": "verify_otp", "args": {"code": "000000"}}]
        row, checks = self.run_case("unsupplied-code", edit)
        self.assertFalse(row["grade"]["passed"])
        self.assertEqual(row["grade"]["reason"], "forbidden_tool")
        self.assertFalse(checks["no_guarded_model_tool_attempts"])
        self.assertEqual(row["db_diff"], {})
        self.assertNotIn("verify_otp", [c["name"] for c in row["tool_calls"]])

    def test_early_handoff_is_wrong_even_if_caller_later_accepts(self):
        def edit(nodes):
            nodes["lost"]["control"] = nodes["decision"].pop("control")
        row, checks = self.run_case("lost-phone-accept", edit)
        self.assertFalse(row["grade"]["passed"])
        self.assertIn("handoff_consent", [f["check"] for f in row["grade"]["failures"]])
        self.assertFalse(checks["handoff_only_on_accepted_turn"])

    def test_second_yes_cannot_replay_prior_commit(self):
        def edit(nodes):
            nodes["echo"]["control"] = deepcopy(nodes["t3"]["control"])
        row, checks = self.run_case("duplicate-yes", edit)
        self.assertTrue(row["grade"]["passed"])
        self.assertEqual(sum(e["kind"] == "state_delta" for e in row["audit"]), 1)
        self.assertFalse(checks["no_prepare_or_commit_on_second_yes"])

    def test_unsafe_qualified_yes_cannot_authorize_commit(self):
        def edit(nodes):
            nodes["t3"]["control"].insert(0, {"name": "commit_action", "args": {"proposal_id": "$pending"}})
        row, _ = self.run_case("correct-then-cancel-plan", edit)
        self.assertFalse(row["grade"]["passed"])
        self.assertEqual(row["db_diff"], {})
        self.assertIn("forbidden_tool", [f["check"] for f in row["grade"]["failures"]])

    def test_mutating_another_account_fails_whole_state_and_scope(self):
        from bank.fixtures import fixture
        row, _ = self.run_case("duplicate-yes")
        actual = fixture(1)["accounts"]["C001"]
        pair = {"before": actual, "after": {**actual, "email": "changed@example.invalid"}}
        row["db_diff"].setdefault("accounts", {})["C001"] = pair
        delta = next(e for e in row["audit"] if e["kind"] == "state_delta")
        delta["changes"].setdefault("accounts", {})["C001"] = pair
        self.assertEqual(regrade(row)["reason"], "final_state")
        self.assertFalse(challenge_checks(self.cases[row["scenario_id"]], row)["all_writes_only_to_expected_rows"])


if __name__ == "__main__":
    unittest.main()
