from collections import Counter
import unittest

from runner.calls import text_call
from tools.logic_preflight import counts, observations, plan


class PreflightTest(unittest.TestCase):
    def test_fixed_repeat_plan_excludes_study_and_speech(self):
        seen = set()
        for suite in ("smoke", "challenges"):
            directory, jobs, config = plan(suite)
            self.assertEqual((directory, jobs, config), plan(suite))
            self.assertEqual(Counter(r for s, c, r in jobs), {1: 10, 2: 10, 3: 10})
            ids = {s["id"] for s, c, r in jobs if s["split"] == "smoke" and c == "text"}
            self.assertEqual(len(ids), 10)
            self.assertFalse(seen & ids)
            seen.update(ids)
            self.assertTrue(config["readback_decision"]["code_spoken"])

    def test_perfect_control_cannot_count_as_a_paid_result(self):
        _, jobs, config = plan("challenges")
        s, _, _ = jobs[0]
        row, _ = text_call(s, config)
        row["model_usage"] = {"complete": True}
        row["logic"] = observations(s, row)
        summary = counts([row])
        self.assertEqual(summary["grade_reproduced"], 1)
        self.assertEqual(summary["receipts_verified"], 0)
        self.assertEqual(summary["supplemental_flags"], {})

    def test_missing_trace_is_visible(self):
        row = {"termination": "infrastructure", "grade": {"passed": None}}
        self.assertEqual(counts([row]), {"jobs": 1, "terminations": {"infrastructure": 1}, "task_pass": 0,
                                       "grade_reproduced": 0, "receipts_verified": 0, "supplemental_flags": {}})
