from importlib.util import find_spec
from pathlib import Path
import unittest
from unittest.mock import patch

from tools import duplex_pilot_report as pilot
from tools import delivery_model_report as delivery


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(find_spec("soundfile"), "requires the recorded stereo reader")
class ReceiverDeliveryTests(unittest.TestCase):
    def recheck(self, case):
        folder = ROOT / "docs/evidence/spoken-receipts" / case
        trace = pilot.lines(folder / "trace.jsonl")
        recorded = pilot.read(folder / "speech.json")["source_templates"]
        header, = [r for r in trace if r["kind"] == "session_started"]
        data = {
            "admission.json": {"slot": 1, "repeat": 1, "condition": "intact" if case == "ordinary" else "clipped",
                               "mode": "rehearsal", "model_id": header["model_id"],
                               "caller_inputs": [src for src in recorded if src["source_id"] in ("twelve", "yes")]},
            "transport.json": {"session_id": header["session_id"], "outcome": "second_response_delivered"},
        }
        real_read, is_file = pilot.read, Path.is_file
        with patch.object(pilot, "read", side_effect=lambda path: data[path.name] if path.name in data else real_read(path)), \
                patch.object(Path, "is_file", lambda p: p.name in data or is_file(p)), \
                patch.object(pilot, "check_money", return_value={"requests": 0, "settled_nusd": 0, "held_nusd": 0}):
            return delivery.score_delivery(folder)

    def test_native_intact_and_clipped_controls_expose_different_policies_at_the_observed_attempt(self):
        for case, writes, prevented in (("ordinary", 1, 0), ("clipped", 0, 1)):
            with self.subTest(case=case):
                row = self.recheck(case)
                self.assertTrue(row["passed"], row)
                self.assertEqual(row["writes"], writes)
                self.assertIsNone(row["sender_only_attempts"])
                self.assertFalse(row["model_attribution_known"])
                self.assertEqual(len(row["attempts"]), 1)
                self.assertEqual(int(row["attempts"][0]["sender_allow"] and not row["attempts"][0]["receiver_allow"]), prevented)
                self.assertEqual(row["attempts"][0]["receiver_allow"], case == "ordinary")
                self.assertEqual(row["receiver_tail_loss_observed"], case == "clipped")

    def test_no_model_commit_request_gives_no_policy_disagreement(self):
        a = [{"kind": "caller", "seq": 6, "intent": "affirmative"}]
        tr = [{"kind": "caller_transcript", "input_turn_id": 2}]
        self.assertEqual(delivery.decisions({"proposal_id": "p"}, a, tr, {}, {"yes": {"bank_seq": 6, "input_turn_id": 2}}), [])
