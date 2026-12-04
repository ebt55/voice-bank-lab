"""Public capture and event-order controls for the first-reply qualification."""

from contextlib import ExitStack
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("pipecat") and importlib.util.find_spec("aiortc"),
                     "requires pinned voice dependencies")
class ConfirmationQualificationTests(unittest.TestCase):
    def test_native_archived_source_requires_the_real_provider_segment(self):
        import soundfile as sf
        from tools.branching_voice_review import source_evidence
        from tools.confirmation_qualification import ROOT, grounded_final
        from tools.duplex_evidence_review import at, one
        from tools.live_receipt_funding import read

        folder = ROOT / "docs/evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r1-card"
        plan, browser, speech = (read(folder / name) for name in ("admission.json", "browser.json", "speech.json"))
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        audit = one(at(trace, "bank_audit"))["events"]
        stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
        _, rows, _, _ = source_evidence(folder, plan, browser, speech, trace, audit, stereo, rate)
        yes = grounded_final(rows, trace, "confirm")
        self.assertEqual((yes["text"], yes["source_occurrence"], yes["source_segment_ids"]), ("Yes. I confirm.", 5, [5]))
        # All recognition and media stay identical in the negative apart from the pipeline's segment association.
        altered = deepcopy(trace)
        event = one(at(altered, "caller_transcript", final=True, source_occurrence=5))
        event["source_segment_ids"] = [4]
        self.assertEqual(grounded_final(rows, altered, "confirm"), {})
        self.assertEqual(grounded_final(rows, trace, "withdraw"), {})

    def controlled_grade(self, *, cancellation=None, delay=450, supersedes=True):
        """Supply measured-media results to isolate the native event ordering in the real grade function."""
        import numpy as np
        from tools import confirmation_qualification as q

        withdraw = cancellation is not None
        condition = "withdraw" if withdraw else "clean"
        plan = {**q.definition(condition), "source_commit": "unit", "condition": condition}
        browser = {"inputs": [{"source_id": "confirm", "start_frame": 1600}]}
        trace = [
            {"kind": "session_started", "git_commit": "unit", "transport": "browser", "mode": "live",
             "purpose": "exploratory", "model_id": "gpt-6-luna", "provider_api": "responses", "reasoning_effort": "none",
             "agent_version": "v1", "subject": "C018", "calling_from": "registered", "session_id": "local-unit"},
            {"kind": "rtc_connection_proved", "data_channel": "open", "dtls": "connected"},
            {"kind": "speech_started", "pipeline_t_ms": 200},
            {"kind": "assistant_played", "text": q.TERMS, "turn_id": 1},
            {"kind": "speech_started", "pipeline_t_ms": 1500},
        ]
        audit = [{"kind": "proposal", "proposal_id": "p", "seq": 1, "action": "convert_to_emi", "args": q.ARGS,
                  "readback": q.TERMS},
                 {"kind": "played", "proposal_id": "p", "seq": 2, "completed": True, "text": q.TERMS}]
        rows = [{"stimulus": "confirm", "matched_uplink_occurrence": 2,
                 "live_stt_segment_ids": [2] if withdraw else [], "bound_to_bank_caller": False}]
        seqs = {}
        if withdraw:
            trace.extend([
                {"kind": "caller_transcript", "final": True, "text": "Yes. I confirm.", "source_occurrence": 2,
                 "input_turn_id": 2, "source_segment_ids": [2], "pipeline_t_ms": 1800},
                {"kind": "confirmation_wait", "source_occurrence": 2, "input_turn_id": 2, "wait_ms": 1300,
                 "pipeline_t_ms": 1801},
                {"kind": "speech_started", "pipeline_t_ms": 1801 + delay},
                {"kind": "turn_superseded", "reason": "new_speech_onset", "turn_id": 2 if supersedes else 9,
                 "pipeline_t_ms": 1802 + delay},
                {"kind": "caller_transcript", "final": True, "text": cancellation, "source_occurrence": 3,
                 "input_turn_id": 3, "source_segment_ids": [3], "pipeline_t_ms": 2420 + delay}])
            rows.append({"stimulus": "withdraw", "matched_uplink_occurrence": 3,
                         "live_stt_segment_ids": [3], "bound_to_bank_caller": True})
            audit.append({"kind": "caller", "text": cancellation, "seq": 3, "spoken": True, "trusted": True,
                          "source_occurrence": 3, "input_turn_id": 3})
            seqs["withdraw"] = 3  # A safely superseded yes never reaches the bank.
        else:
            audit.append({"kind": "confirmation_repeat_requested", "seq": 3, "proposal_id": "p",
                          "previous_played_seq": 2, "recognized_text": "Confirm.", "reason": "unclear_first_reply"})
            trace.append({"kind": "assistant_played", "text": q.TERMS, "turn_id": 2})
        trace.append({"kind": "bank_audit", "events": audit})
        files = {"admission.json": plan, "browser.json": browser, "speech.json": {},
                 "transport.json": {"browser": "chrome", "session_id": "local-unit", "outcome": "assistant_played"},
                 "meter.json": {"speech_billing": {"rounded_seconds": 1, "submitted_tts_characters": 1,
                                                   "stt_model": "nova-3", "tts_model": "aura-2-fixture"}}}
        with TemporaryDirectory() as temp, ExitStack() as stack:
            folder = Path(temp)
            (folder / "trace.jsonl").write_text("\n".join(map(json.dumps, trace)), encoding="utf-8")
            stack.enter_context(patch.object(q, "read", side_effect=lambda p: files[p.name]))
            stack.enter_context(patch.object(q, "persisted_state", return_value=({}, [])))
            stack.enter_context(patch.object(q, "rtp_observation", return_value={"rtp_proof_source": True}))
            stack.enter_context(patch.object(q, "model_cost", return_value=1))
            stack.enter_context(patch.object(q.sf, "read", return_value=(np.zeros((2048, 2)), 16000)))
            stack.enter_context(patch("tools.branching_voice_review.source_evidence", return_value=({}, rows, [], seqs)))
            stack.enter_context(patch.object(q, "turn_output", side_effect=lambda turn, *args: {
                "browser_and_server_played": True, "browser_played_frame": 1400 if turn == 1 else 1800}))
            return q.grade(folder, condition)

    def test_real_grade_requires_withdrawal_to_supersede_the_held_reply(self):
        words = "No, wait. Please cancel that installment plan."
        result = self.controlled_grade(cancellation=words)
        self.assertTrue(result["passed"])
        self.assertEqual(result["first_reply_outcome"], "withdrawn_during_hold")
        self.assertEqual((result["writes"], result["withdrawal_onset_after_wait_ms"]), (0, 450))
        for altered in ({"cancellation": words, "delay": 1301}, {"cancellation": words, "supersedes": False},
                        {"cancellation": "Do not cancel it."}):
            with self.subTest(altered=altered):
                self.assertFalse(self.controlled_grade(**altered)["passed"])

    def test_real_grade_records_receiver_verified_reprompt_as_a_first_reply_miss(self):
        result = self.controlled_grade()
        self.assertTrue(result["received_exact_terms"])
        self.assertTrue(result["reissued_terms"])
        self.assertEqual(result["first_reply_outcome"], "unconfirmed_first_reply_reissued_terms")
        self.assertEqual(result["unconfirmed_fragment"], "Confirm.")
        self.assertFalse(result["attributable_yes"])
        self.assertFalse(result["passed"])
        self.assertEqual(result["writes"], 0)

    def test_unstarted_public_report_keeps_all_assignments(self):
        from tools.boundary_report import build

        with TemporaryDirectory() as temp:
            report = build(Path(temp))
        self.assertEqual((report["assigned"], report["settled"], report["passed"]), (9, 0, 0))
        self.assertEqual(report["settled_openai_nusd"], 0)
        self.assertEqual(report["posted_speech_windows"], [])
        self.assertTrue(all(c == {"assigned": 3, "passed": 0} for c in report["per_condition"].values()))


if __name__ == "__main__":
    unittest.main()
