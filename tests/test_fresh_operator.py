"""Exercise operator entry points with disposable inputs and no provider access."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from fresh_study import assets, custody, funding, operator
from tests.test_fresh_assets import _public_snapshot
from tests.test_fresh_custody import FIXTURE_RUNTIME, fixture_packs, greeting_handoff_fixture


class FreshOperatorTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="fresh-operator-fixture-"))).resolve()
        for name in operator.PACK_DIRECTORIES:
            (self.root / name).mkdir()
        self.review = self.root / "independent-review.json"
        self.snapshot = _public_snapshot()
        self.funded = self.enterContext(patch.object(funding, "open_funding"))
        self.credentials = self.enterContext(patch.object(assets, "secret", side_effect=AssertionError("Credential access in a fixture test")))
        self.fixture = self.enterContext(patch.object(assets, "prepare_fixture"))
        self.paid = self.enterContext(patch.object(assets, "prepare_paid"))
        self.verify_cache = self.enterContext(patch.object(assets, "verify_funded_cache"))

    def invoke(self, action, expected_code):
        argv = [action, "--custody-root", str(self.root)]
        if action == "qualify":
            argv.extend(("--independent-review", str(self.review)))
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(operator.main(argv), expected_code, stderr.getvalue())
        output = stdout.getvalue() or stderr.getvalue()
        self.assertNotIn(str(self.root), output)
        return json.loads(output)

    def write_review(self, **changes):
        self.review.write_text(json.dumps({"schema": 1, "accepted": True, "pack_sha256": self.snapshot.pack_sha256,
                                          "review": "Disposable review from a test fixture.", **changes}), encoding="utf-8")

    def simulate_audio(self):
        self.enterContext(patch.object(custody, "inspect_packs", return_value=self.snapshot))
        self.enterContext(patch.object(custody, "_runtime", return_value=FIXTURE_RUNTIME))
        final_wavs = tuple((key, "e" * 64) for key, _ in self.snapshot.caller_assets)
        self.enterContext(patch.object(custody, "inspect_audio", side_effect=lambda _, __, purpose: custody.AudioSnapshot(
            "a" * 64 if purpose == assets.SYNTHESIS else "d" * 64, {}, len(final_wavs),
            () if purpose == assets.SYNTHESIS else final_wavs)))

    def test_validation_retains_private_filename_diagnostics_and_prints_only_counts(self):
        pack = self.root / "pack-a"
        legacy = pack / custody.LEGACY_VALIDATION_FILE
        legacy.write_text("Legacy diagnostic text outside the parser", encoding="utf-8")
        bad = pack / "fresh-a-private-fixture.yaml"
        bad.write_text("starts: [broken\n", encoding="utf-8")
        valid = greeting_handoff_fixture()
        valid.update(id="fresh-a-greeting-fixture", split="heldout")
        (pack / (valid["id"] + ".yaml")).write_text(yaml.safe_dump(valid), encoding="utf-8")
        result = self.invoke("validate", 1)
        self.assertEqual(set(result), {"packs", "valid_files", "errors"})
        self.assertEqual(result["valid_files"], 1)
        saved = json.loads((self.root / "diagnostics" / operator.VALIDATION_FILE).read_bytes())
        self.assertTrue(any(issue["file"] == bad.name and "Invalid YAML" in issue["reason"] for issue in saved["issues"]))
        self.assertFalse(any(issue["file"] == legacy.name for issue in saved["issues"]))
        self.assertFalse(saved["pack_sha256"])
        panels = saved["control_grades"]
        self.assertEqual([panel["pack"] for panel in panels], [1, 2, 3, 4])
        self.assertEqual(panels[0]["original"]["perfect"], {"passed": 0, "graded": 1, "total": 1})
        self.assertEqual(panels[0]["corrected"]["perfect"], {"passed": 1, "graded": 1, "total": 1})
        self.assertTrue(all(panel["corrected"]["perfect"]["total"] == 0 for panel in panels[1:]))
        self.credentials.assert_not_called()
        self.fixture.assert_not_called()
        self.paid.assert_not_called()
        self.funded.assert_not_called()

    def test_only_legacy_sidecar_is_ignored_and_it_does_not_change_pack_hash(self):
        packs, cases = fixture_packs(self.root)
        case_files = {folder: ([(case["id"] + ".yaml", (folder / (case["id"] + ".yaml")).read_bytes()) for case in batch], batch, [])
                      for folder, batch in zip(packs, cases, strict=True)}

        def control(case, _, service):
            return {"grade": {"passed": service == "perfect"}}, None

        with (patch.object(custody, "inspect_folder", side_effect=case_files.__getitem__),
              patch.object(custody, "load_pack", return_value=[]), patch.object(custody, "text_call", side_effect=control),
              patch.object(custody, "score_pair", side_effect=lambda row: dict.fromkeys(("original", "corrected"), row["grade"]))):
            unmarked = custody.inspect_packs(packs)
            for pack in packs:
                (pack / custody.LEGACY_VALIDATION_FILE).write_text("Stale diagnostics are ignored", encoding="utf-8")
            self.assertEqual(custody.inspect_packs(packs).pack_sha256, unmarked.pack_sha256)
            (packs[0] / "other.jsonl").touch()
            with self.assertRaisesRegex(ValueError, "exactly 60 YAML"):
                custody.inspect_packs(packs)

    def test_qualification_restarts_both_phases_and_does_not_start_again(self):
        self.simulate_audio()
        self.write_review()
        trace = []
        original = custody.preflight

        def preflight(action, **kwargs):
            trace.append((kwargs["purpose"], action))
            return original(action, **kwargs)

        def paid(_, __, receipt_path, *, expect_receipt, operator_root):
            receipt = custody.load_receipt(receipt_path)
            self.assertEqual(receipt.purpose, assets.SYNTHESIS)
            self.assertEqual(receipt.receipt_sha256, expect_receipt)
            self.assertFalse((self.root / "final-state" / custody.CHECKPOINT_FILE).exists())
            trace.append((assets.SYNTHESIS, "paid"))

        self.paid.side_effect = paid
        with patch.object(custody, "preflight", side_effect=preflight):
            first = self.invoke("qualify", 0)
            self.assertEqual(trace, [(assets.SYNTHESIS, action) for action in ("inspect", "start", "resume", "paid")]
                             + [(assets.MEASURED, action) for action in ("inspect", "start", "resume")])
            trace.clear()
            self.assertEqual(self.invoke("qualify", 0), first)
            self.assertEqual(trace, [(purpose, action) for purpose in (assets.SYNTHESIS, assets.MEASURED) for action in ("inspect", "resume")])
        self.fixture.assert_called_once()
        self.paid.assert_called_once()
        self.verify_cache.assert_called_once()
        self.credentials.assert_not_called()
        review_digest = sha256(self.review.read_bytes()).hexdigest()
        notes = [json.loads((self.root / (phase + "-acceptance.json")).read_bytes()) for phase in ("surrogate", "final")]
        self.assertEqual({note["review_sha256"] for note in notes}, {review_digest})
        self.assertEqual({note["study_sha256"] for note in notes}, {first["study_sha256"]})
        receipt = custody.load_receipt(self.root / "final-state" / custody.RESTART_RECEIPT_FILE)
        self.assertEqual(first["receipt_sha256"], receipt.receipt_sha256)
        self.assertEqual(receipt.purpose, assets.MEASURED)
        self.write_review(review="Different bytes after the original accepted review.")
        self.assertEqual(self.invoke("qualify", 2)["stage"], "qualify_rejected")
        self.paid.assert_called_once()

    def test_missing_empty_or_changed_independent_review_blocks_both_phases(self):
        self.simulate_audio()
        self.assertEqual(self.invoke("qualify", 2)["stage"], "qualify_rejected")
        self.review.touch()
        self.assertEqual(self.invoke("qualify", 2)["stage"], "qualify_rejected")
        self.write_review(review="")
        self.assertEqual(self.invoke("qualify", 2)["stage"], "qualify_rejected")
        self.write_review(pack_sha256=("f" * 64,) * 4)
        self.assertEqual(self.invoke("qualify", 2)["stage"], "qualify_rejected")
        self.fixture.assert_not_called()
        self.paid.assert_not_called()
        self.funded.assert_not_called()

    def test_pending_checkpoint_and_empty_receipt_cannot_authorize_paid_synthesis(self):
        self.simulate_audio()
        self.write_review()
        with patch.object(custody, "_complete_wave", side_effect=RuntimeError("fixture interruption")):
            self.assertEqual(self.invoke("qualify", 2)["stage"], "qualify_rejected")
        state = self.root / "surrogate-state"
        checkpoint = state / custody.CHECKPOINT_FILE
        original = checkpoint.read_bytes()
        (state / custody.RESTART_RECEIPT_FILE).touch()
        with patch.object(custody, "_claim_wave", side_effect=AssertionError("No duplicate start")) as claim:
            self.assertEqual(self.invoke("qualify", 2)["stage"], "qualify_rejected")
        claim.assert_not_called()
        self.assertEqual(checkpoint.read_bytes(), original)
        self.fixture.assert_called_once()
        self.paid.assert_not_called()
