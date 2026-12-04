"""Only the birth-month answer may change between the two enrolled caller vocabularies."""

from copy import deepcopy
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch

from tools import voice_study, workflow_panel_caller, workflow_voice_study as workflow
from tools.live_receipt_funding import read
from tools.voice_study_slots import BY_BATCH, IDENTITY_STUDY, SLOTS, WORKFLOW_STUDY, assignment
from tools.workflow_panel_comparison import match


def offline_month(case_id):
    words = workflow_panel_caller.case_manifest(case_id)["caller_definition"]["birth_month"]
    audio = words.encode()
    return {"birth_month": (audio, {"text": words, "source_id": "birth_month", "source_sha256": sha256(audio).hexdigest()})}


class WorkflowPlan(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prior = workflow.previous_plan(voice_study.ROOT)
        cls.runtime = {**cls.prior["runtime"], "source_commit": "b" * 40, "agent_and_bank_sha256": "e" * 64}
        with patch.object(workflow_panel_caller, "additional_inputs", side_effect=offline_month):
            cls.plan, cls.clips = workflow.matched_plan(voice_study.ROOT, cls.runtime)

    def test_all_24_workflows_have_a_distinct_assignment_and_keep_every_original_recording(self):
        self.assertTrue(all(BY_BATCH[s.batch] == s for s in SLOTS[WORKFLOW_STUDY]))
        for old, new in zip(SLOTS[IDENTITY_STUDY], SLOTS[WORKFLOW_STUDY], strict=True):
            historic = read(voice_study.ROOT / workflow.ARCHIVE / old.batch / "admission.json")
            release = assignment(self.plan, new)
            match(historic, release)
            self.assertNotEqual(old.batch, new.batch)
            self.assertEqual(len(release["caller_inputs"]), len(historic["caller_inputs"]) + 1)
            self.assertTrue(all(m["source_sha256"] in self.clips for m in historic["caller_inputs"]))

    def test_changing_the_original_waveform_month_or_predecessor_is_detected(self):
        one = SLOTS[WORKFLOW_STUDY][0]
        for change in ("waveform", "month", "predecessor"):
            with self.subTest(change=change):
                plan = deepcopy(self.plan)
                case = plan["cases"][one.case_id]
                if change == "waveform":
                    next(x for x in case["caller_inputs"] if x["source_id"] == "opening")["source_sha256"] = "0" * 64
                if change == "month":
                    case["caller_definition"]["birth_month"] = "May."
                    next(x for x in case["caller_inputs"] if x["source_id"] == "birth_month")["text"] = "May."
                if change == "predecessor":
                    plan["matched_study_plan_sha256"] = "0" * 64
                with self.assertRaises(ValueError):
                    assignment(plan, one)
