from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import fresh_score_controls as controls


class FreshScoreControlsTest(unittest.TestCase):
    def test_reports_each_direction_when_grades_disagree(self):
        observed = controls.counts([(True, False), (False, True), (False, True), (True, True), (False, False)])
        self.assertEqual(observed, {"cases": 5, "original_passes": 2, "corrected_passes": 3, "pass_difference": 1,
                                    "original_only_passes": 1, "corrected_only_passes": 2})

    @unittest.skipUnless(find_spec("pipecat"), "Public direct journal replay uses the installed voice environment")
    def test_archive_requires_published_record_bytes_before_scoring(self):
        from battery.scenario import load_scenario
        from fresh_study import scoring
        from runner.calls import text_call
        from tools.live_receipt_funding import plan_sha256

        case = load_scenario(controls.SCENARIOS / "smoke/smoke-policy-retrieve-emi-fee-policy.yaml")
        cohort, folder, source, _ = controls.DIRECT_COHORTS[0]
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            journal = root / folder
            journal.mkdir()
            slots = [{"call_id": f"{folder}-{i}", "scenario_id": case["id"], "agent_version": version,
                      "condition": "clean", "repeat": 1} for i, version in enumerate(("v0", "v2"), 1)]
            plan = {"batch": folder, "mode": "live_direct_pcm", "retries": 0, "slots": slots}
            plan["plan_sha256"] = plan_sha256(plan)
            (journal / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            published = []
            for slot, arm in zip(slots, ("v0", "v2.2"), strict=True):
                row, _ = text_call(case, slot)
                row.update(transport="direct_pcm", origin="synthetic", plan_sha256=plan["plan_sha256"])
                record = journal / slot["call_id"] / "record.json"
                record.parent.mkdir()
                record.write_text(json.dumps(row), encoding="utf-8")
                published.append({"case": case["id"], "arm": arm, "condition": "clean", "passed": True,
                                  "record_sha256": sha256(record.read_bytes()).hexdigest()})
            (root / source).write_text(json.dumps({"plan_sha256": plan["plan_sha256"], "calls": published}), encoding="utf-8")
            with (patch.object(controls, "EVIDENCE", root),
                  patch.object(controls, "DIRECT_COHORTS", ((cohort, folder, source, 2),))):
                self.assertEqual(controls.build_public_direct(root)["assigned_calls"], 2)
                first = journal / slots[0]["call_id"] / "record.json"
                first.write_bytes(first.read_bytes() + b"\n")
                with patch.object(scoring, "score_pair") as replay:
                    with self.assertRaisesRegex(ValueError, "published fingerprint"):
                        controls.build_public_direct(root)
                    replay.assert_not_called()
