from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from runner.paired_profile import ROOT, file_sha, model_contract
from runner.paired_qualification import PIN, main, shared_runtime, stage_plan
from runner import paired_resource_decision as decisions


PROPOSAL = "06f00013cb92d0e9109cb2a215aefb78b0bc68850f50b849478ba8321a7323da"


class PairedResourceDecisionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proposal = decisions.resource_proposal(ROOT)

    def test_default_operator_replays_real_archive_without_funding_or_corpus_access(self):
        output = io.StringIO()
        with redirect_stdout(output), patch("runner.paired_qualification.derive", side_effect=AssertionError), \
                patch("runner.__main__.key_from_local", side_effect=AssertionError), \
                patch("runner.packaudit.inspect_folder", side_effect=AssertionError):
            self.assertEqual(main(["propose"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["profile_sha256"], PROPOSAL)
        self.assertEqual(result["cap_table"]["table_sha256"], decisions.TABLE)
        self.assertEqual(sum(s["sizing_eligible"] for s in result["stages"].values()), 22)
        self.assertEqual(sum(s["raw_task_passes"] for s in result["stages"].values()), 15)
        self.assertEqual({d["class"] for d in result["task_review"]}, {"agent-behaviour", "verification-stage", "otp-stage", "measurement-stage"})
        self.assertEqual(len(result["baseline_qualification"]["unresolved"]), 4)
        self.assertFalse(result["baseline_qualification"]["ready_to_pin"])
        self.assertEqual(result["official_speech_window"]["status"], "deferred_to_first_measured_wave")

    def test_source_bridge_is_limited_to_the_two_exact_versions(self):
        path = ROOT / decisions.CONTROLLER
        self.assertEqual(file_sha(path), decisions.REVIEW_CONTROLLER)
        self.assertEqual(decisions.acquisition_controller_hash(path, file_sha(path)), decisions.ORIGINAL_CONTROLLER)
        self.assertEqual(decisions.acquisition_controller_hash(path, "0" * 64), "0" * 64)
        contract = model_contract(ROOT)
        current = shared_runtime(ROOT, contract)
        self.assertEqual(self.proposal["resource_profile"]["shared_runtime_sha256"], decisions.SHARED_RUNTIME)
        self.assertEqual(self.proposal["current_shared_runtime_sha256"], current)
        changed = {**contract, "source_sha256_lf": {**contract["source_sha256_lf"], "agent/model.py": "f" * 64}}
        self.assertNotEqual(shared_runtime(ROOT, changed), current)
        self.assertEqual(stage_plan(ROOT, "long-text")[1]["shared_runtime_sha256"], current)

    def test_mutated_official_or_raw_evidence_never_returns_an_approvalable_proposal(self):
        with TemporaryDirectory() as tmp:
            archive = Path(tmp)
            for name in decisions.EVIDENCE:
                p = archive / name
                p.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / decisions.ARCHIVE / name, p)
            self.assertEqual(decisions.evidence_seal(archive), decisions.SEAL)
            for name in ("acoustic/official-window.json", "long-text/calls.jsonl", "assessments.json"):
                with self.subTest(name=name):
                    original = (archive / name).read_bytes()
                    (archive / name).write_bytes(original.replace(b"0", b"9", 1))
                    with self.assertRaisesRegex(ValueError, "sealed evidence"):
                        decisions.resource_proposal(ROOT, archive=archive)
                    (archive / name).write_bytes(original)

    def test_explicit_table_or_profile_acceptance_and_owner_accepted_pinning(self):
        from runner.paired_frozen import slot_config
        from runner.paired_qualification import frozen_profile

        common = model_contract(ROOT)
        runtime = shared_runtime(ROOT, common)
        with TemporaryDirectory() as tmp, patch.object(decisions, "resource_proposal", return_value=self.proposal), \
                patch("runner.paired_qualification.model_contract", return_value=common), \
                patch("runner.paired_qualification.shared_runtime", return_value=runtime):
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "does not match"):
                decisions.accept(root, self.proposal, expected_table="f" * 64)
            with self.assertRaisesRegex(ValueError, "separate owner resource decision"):
                decisions.reviewed_command(root, ["pin", "--owner-accepted", "--expect-plan", PROPOSAL])
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as missing_flag:
                decisions.reviewed_command(root, ["pin", "--expect-plan", PROPOSAL])
            self.assertEqual(missing_flag.exception.code, 2)
            self.assertFalse((root / decisions.DECISION).exists())
            self.assertFalse((root / PIN).exists())

            with redirect_stdout(io.StringIO()):
                self.assertEqual(decisions.reviewed_command(root, ["approve-caps", "--owner-accepted", "--expect-table", decisions.TABLE]), 0)
                first = (root / decisions.DECISION).read_bytes()
                self.assertEqual(decisions.reviewed_command(root, ["approve-caps", "--owner-accepted", "--expect-plan", PROPOSAL]), 0)
            self.assertEqual(first, (root / decisions.DECISION).read_bytes())
            self.assertEqual(json.loads(first)["scope"], "scenario_type_resource_caps")
            self.assertFalse((root / PIN).exists())

            fake_release = {"sizing_rows_sha256": decisions.SOURCE_ROWS,
                            "paired_luna_acoustic_pilot": "calibration/" + decisions.PUBLIC_BATCH}
            with self.assertRaisesRegex(ValueError, "unresolved"):
                decisions.require_profile_entitlement(root, fake_release)
            with self.assertRaisesRegex(ValueError, "cannot change"):
                decisions.require_profile_entitlement(root, {**fake_release, "sizing_rows_sha256": "f" * 64})
            with self.assertRaisesRegex(ValueError, "does not identify"):
                decisions.reviewed_command(root, ["pin", "--owner-accepted", "--expect-plan", "f" * 64])
            self.assertFalse((root / PIN).exists())

            pin_out = io.StringIO()
            with redirect_stdout(pin_out):
                self.assertEqual(decisions.reviewed_command(root, ["pin", "--owner-accepted", "--expect-plan", PROPOSAL]), 0)
                self.assertEqual(decisions.reviewed_command(root, ["pin", "--owner-accepted", "--expect-table", decisions.TABLE]), 0)
            pinned_summary = json.loads(pin_out.getvalue().splitlines()[0])
            self.assertTrue((root / PIN).is_file())
            loaded = frozen_profile(root)
            self.assertEqual(loaded["profile_sha256"], pinned_summary["profile_sha256"])
            self.assertEqual(loaded["shared_runtime_sha256"], runtime)
            self.assertTrue(loaded["owner_accepted_baseline"])
            self.assertEqual(len(loaded["accepted_baseline_misses"]), 4)
            self.assertEqual(slot_config(loaded, "single")["cap_table_sha256"], decisions.TABLE)


if __name__ == "__main__":
    unittest.main()
