from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from agent.model import DUPLEX_MODEL, MODEL_ID, reasoning_effort_for
from runner.budget import MODEL_RATES
from tools import duplex_pilot_report as report


ROOT = Path(__file__).resolve().parents[1]


class DuplexEvidenceTests(unittest.TestCase):
    def test_audio_onset_ignores_one_short_window_and_preserves_absolute_sample_clock(self):
        pcm = np.zeros(48000)
        pcm[0:480] = .2
        pcm[960:2400] = .05
        self.assertEqual(report.acoustic_bounds(pcm, 48000), (960, 2400))
        self.assertIsNone(report.acoustic_bounds(pcm[:960], 48000))

    @unittest.skipUnless(find_spec("soundfile"), "needs lossless audio reader")
    def test_preexisting_funded_ordinary_is_a_positive_control_for_new_scorer(self):
        folder = ROOT / "docs/evidence/spoken-receipts/model-browser"
        original = report.read
        historical = original(folder / "admission.json")
        def adapt(path):
            if path.name == "admission.json":
                return {**historical, "slot": 1, "condition": "ordinary", "repeat": 1, "mode": "live"}
            return original(path)
        with patch.object(report, "read", side_effect=adapt):
            row = report.score(folder)
        self.assertTrue(row["passed"])
        self.assertEqual((row["writes"], row["verified_writes"], row["receipts"]), (1, 1, 1))
        self.assertTrue(row["yes_after_render"] and row["receipt_playback_ack"])
        self.assertEqual((row["requests"], row["held_nusd"]), (4, 0))

    def test_model_tariffs_keep_the_two_efforts_and_charges_separate(self):
        self.assertEqual((MODEL_RATES[MODEL_ID], reasoning_effort_for(MODEL_ID)), ((50, 400), "low"))
        self.assertEqual((MODEL_RATES[DUPLEX_MODEL], reasoning_effort_for(DUPLEX_MODEL)), ((100, 500), "none"))


@unittest.skipUnless(find_spec("pipecat"), "needs voice dependencies")
class DuplexFundingTests(unittest.TestCase):
    def test_second_model_gets_only_its_own_ticket_and_incomplete_receipts_hold_full_bound(self):
        from dataclasses import asdict
        from runner.budget import Ledger, atomic_lines, ceiling, prepaid_ticket
        from runner.calibration import PILOT
        from web.check_receipt_model_journey import reconcile, reserve_once
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = Ledger(root / "ledger", calibration=True)
            meta = {"call_id": "independent-models-2", "model_id": DUPLEX_MODEL, "attempt": 1,
                    "caps": asdict(PILOT), "reasoning_effort": "none"}
            assignment = {"batch": "independent-models", "ticket": prepaid_ticket(meta)}
            out = root / "call"
            reserve_once(ledger, out, assignment, "test", meta=meta)
            with self.assertRaises(ValueError):
                reserve_once(ledger, out, assignment, "test", meta=meta)
            atomic_lines(out / "requests.jsonl", [{"kind": "started", "round": 1, "model_id": DUPLEX_MODEL}])
            found = reconcile(out, ledger, meta=meta)
            self.assertEqual(found["held_nusd"], ceiling(False, caps=PILOT, model_id=DUPLEX_MODEL).llm)
            self.assertIsNone(found["settled_nusd"])
