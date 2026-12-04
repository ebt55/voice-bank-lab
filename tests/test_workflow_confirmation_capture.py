"""Use a recorded yes lost before VAD and a yes received by the bank to check the diagnostic."""

import json
from unittest import TestCase

from tools.live_receipt_funding import read
from tools.workflow_panel_comparison import ROOT, confirmation_input


def observation(case):
    folder = ROOT / "docs/evidence/workflow-fix-voice-panel" / ("public-voice-workflow-fix-v1-" + case)
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    bank, = [e["events"] for e in trace if e["kind"] == "bank_audit"]
    return confirmation_input(folder, trace, bank, read(folder / "caller-decisions.json"),
                              read(folder / "browser.json"), read(folder / "result.json"))


class ConfirmationCapture(TestCase):
    def test_a_scheduled_caller_yes_can_be_played_and_still_lack_a_recognized_bank_turn(self):
        lost = observation("r3-hinglish-line")
        item, = lost["confirmations"]
        self.assertEqual(lost["termination"], "cost_envelope")
        self.assertEqual(lost["local_meter_audio_seconds"], lost["audio_seconds_cap"])
        self.assertTrue(item["receiver_verified_at_schedule"] and item["recorded_caller_input"])
        self.assertEqual((item["onsets_after_terms"], item["finals_after_terms"]), (0, 0))
        self.assertEqual(item["trusted_bank_affirmatives_after_schedule"], [])
        self.assertFalse(item["independently_bound_confirm_wav"])

    def test_captured_affirmative_is_distinct_from_final_receipt_delivery(self):
        item, = observation("r1-card")["confirmations"]
        self.assertTrue(item["recorded_caller_input"] and item["independently_bound_confirm_wav"])
        self.assertGreaterEqual(item["onsets_after_terms"], 1)
        self.assertGreaterEqual(item["finals_after_terms"], 1)
        self.assertEqual(len(item["trusted_bank_affirmatives_after_schedule"]), 1)
