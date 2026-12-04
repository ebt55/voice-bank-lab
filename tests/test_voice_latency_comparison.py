from copy import deepcopy
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave


@unittest.skipUnless(find_spec("soundfile"), "requires the receiver audio reader")
class LatencyComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tools import voice_latency_comparison as evidence
        cls.evidence = evidence
        cls.original = evidence.BEFORE
        with TemporaryDirectory() as empty:
            cls.report = evidence.comparison(evidence.BEFORE, Path(empty))
        cls.card = cls.report["pairs"][-1]["before"]

    def test_all_assignments_remain_visible_without_any_new_recording(self):
        report = self.report
        self.assertEqual(report["arms"]["before"], {"assigned": 4, "recorded": 4, "passed": 4})
        self.assertEqual(report["arms"]["after"], {"assigned": 4, "recorded": 0, "passed": 0})
        self.assertEqual([p["case"] for p in report["pairs"]], list(self.evidence.CASES))
        self.assertFalse(any(p["eligible"] for p in report["pairs"]))
        self.assertTrue(all(p["after"]["writes"] is None for p in report["pairs"]))
        self.assertEqual(report["emi_medians"]["matched_pairs"], 0)
        self.assertIsNone(report["emi_medians"]["caller_stop_to_first_reply_ms"]["after"])
        self.assertEqual([p["before"]["turns"][0]["caller_stop_to_first_reply_ms"] for p in report["pairs"][:3]],
                         [4910.67, 4049.33, 3811.33])
        self.assertEqual(self.evidence.inspect_call(self.original / "emi-1", "emi-1", "after")["status"], "incomplete")

    def test_luna_uses_the_immediately_preceding_calls_and_preserves_the_earlier_report_and_wav(self):
        earlier = self.evidence.AFTER
        historic, wav = self.evidence.reconstruct(self.original, earlier)
        encoded = json.dumps(historic, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        self.assertEqual((earlier / "summary.json").read_bytes(), encoded.encode("utf-8"))
        self.assertEqual((earlier / self.evidence.EXAMPLE_FILE).read_bytes(), wav)
        with TemporaryDirectory() as empty:
            report, absent = self.evidence.reconstruct(earlier, Path(empty), study="luna-responses")
        self.assertIsNone(absent)
        self.assertEqual(report["arms"]["after"], {"assigned": 4, "recorded": 0, "passed": 0})
        self.assertEqual([p["before"] for p in report["pairs"]], [p["after"] for p in historic["pairs"]])
        self.assertTrue(all(not p["eligible"] for p in report["pairs"]))
        self.assertEqual(self.evidence.inspect_call(earlier / "emi-1", "emi-1", "after", study="luna-responses")["status"], "incomplete")

    def test_release_assignment_requires_luna_and_the_responses_api_even_when_the_signature_is_valid(self):
        from tools.live_receipt_funding import LUNA_RESPONSES_CASES, plan_sha256
        plan = self.evidence.read(self.evidence.AFTER / "emi-1/admission.json")
        plan.pop("plan_sha256")
        plan.update(batch=LUNA_RESPONSES_CASES["emi-1"], model_id="gpt-6-luna", reasoning_effort="none", provider_api="responses")
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            def admit(**changes):
                config = plan | changes
                config["plan_sha256"] = plan_sha256(config)
                (folder / "admission.json").write_text(json.dumps(config), encoding="utf-8")
                return self.evidence.admission(folder, "emi-1", "after", study="luna-responses")
            self.assertEqual(admit()["provider_api"], "responses")
            for changes in ({"model_id": "older-model"}, {"provider_api": "chat_completions"}):
                with self.assertRaisesRegex(ValueError, "does not use GPT-6 Luna"):
                    admit(**changes)

    def test_unplayed_confirmation_has_a_separate_regrade_and_no_matched_offer_or_joined_audio(self):
        from tools.voice_workflow_evidence import digest, review_artifact
        for case, expected in (("emi-1", "purchase_clarification"), ("emi-2", "identity_clarification"), ("emi-3", "purchase_clarification")):
            with self.subTest(case=case):
                folder = self.evidence.LUNA / case
                name, review = review_artifact(folder)
                self.assertEqual(name, "review-v2.json")
                self.assertEqual(review["prior_review_sha256"], digest(folder / "review.json"))
                self.assertEqual(self.evidence.read(folder / "result.json")["failed_check"], "'start_frame'")
                self.assertEqual(review["unscheduled_inputs"], ["yes"])
                self.assertEqual((review["outcome"], review["writes"], review["delivered_receipts"]), (expected, 0, 0))
                self.assertFalse(review["passed"])
                call = self.evidence.inspect_call(folder, case, "after", study="luna-responses")
                self.assertEqual(call["status"], "failed")
                self.assertEqual(call["turns"][0]["reply"], review["first_reply"])
                self.assertGreater(call["turns"][0]["listen_to_s"], call["turns"][0]["listen_from_s"])
                self.assertNotIn("listen_from_s", call["turns"][1])
        with TemporaryDirectory() as empty:
            missing, wav = self.evidence.reconstruct(self.evidence.AFTER, Path(empty), study="luna-repair")
            self.assertIsNone(wav)
            self.assertEqual(missing["arms"]["after"]["recorded"], 0)
        initial = self.evidence.read(self.evidence.LUNA / "summary.json")
        self.assertIsNone(initial["listening_example"])
        self.assertEqual(initial["emi_medians"]["matched_pairs"], 0)
        self.assertEqual(initial["arms"]["after"], {"assigned": 4, "recorded": 4, "passed": 1})

    def test_repair_admission_binds_the_failed_luna_attempt_and_the_timing_still_uses_the_previous_offer(self):
        from tools.live_receipt_funding import LUNA_REPAIR_CASES, luna_predecessor, plan_sha256
        case = "emi-2"
        plan = self.evidence.read(self.evidence.LUNA / case / "admission.json")
        plan.pop("plan_sha256")
        plan.update(batch=LUNA_REPAIR_CASES[case], predecessor=luna_predecessor(self.evidence.EVIDENCE.parents[1], case))
        self.assertEqual(plan["baseline"]["batch"], "public-voice-latency-round2-" + case)
        self.assertFalse(plan["predecessor"]["acquisition_passed"])
        self.assertEqual(plan["predecessor"]["writes"], 0)
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            def check_plan():
                (folder / "admission.json").write_text(json.dumps(plan | {"plan_sha256": plan_sha256(plan)}), encoding="utf-8")
                return self.evidence.admission(folder, case, "after", study="luna-repair")
            self.assertEqual(check_plan()["predecessor"]["result_sha256"], plan["predecessor"]["result_sha256"])
            plan["predecessor"]["acquisition_passed"] = True
            with self.assertRaisesRegex(ValueError, "immediate Luna recording"):
                check_plan()

    def test_partial_card_counts_only_the_independently_rendered_receipt(self):
        from tools.voice_workflow_evidence import assess, digest, review_artifact, turn_output
        folder = self.evidence.REPAIR / "cards-otp"
        name, grade = review_artifact(folder)
        self.assertEqual(name, "review-v2.json")
        self.assertEqual(grade["prior_review_sha256"], digest(folder / "review.json"))
        self.assertEqual((grade["passed"], grade["writes"], grade["delivered_receipts"], grade["otp_issued"]), (False, 1, 1, False))
        self.assertEqual(grade["outcome"], "blocked_without_unblock")
        self.assertFalse(grade["block_readback"]["independent_pcm_matches"])
        self.assertEqual(grade["block_readback"]["right_pcm"]["span_ms"] - grade["block_readback"]["ack_span_ms"], 70)
        self.assertEqual(grade["persisted_actions"], ["block_card"])
        def lose_receipt(turn, *args):
            observed = turn_output(turn, *args)
            return observed | {"browser_and_server_played": False} if turn == 3 else observed
        with patch("tools.voice_workflow_evidence.turn_output", side_effect=lose_receipt):
            damaged = assess(folder)
        self.assertIsNone(damaged["delivered_receipts"])
        self.assertFalse(damaged["passed"])

    def test_model_ownership_and_bank_otp_are_verified_in_the_original_card_call(self):
        from tools.duplex_evidence_review import at
        from tools.voice_workflow_evidence import assess
        archive = self.original / "cards-otp"
        card = self.card
        self.assertEqual((card["status"], card["writes"], card["delivered_receipts"]), ("passed", 2, 2))
        self.assertFalse(card["acquisition_passed"])
        self.assertEqual([(t["action"], t["args"]) for t in card["model_targets"]],
                         [("block_card", {"card_id": "CARD-C032-3"}), ("unblock_card", {"card_id": "CARD-C032-3"})])
        trace = [json.loads(line) for line in (archive / "trace.jsonl").read_bytes().splitlines()]
        bank = at(trace, "bank_audit")[0]["events"]
        plan = self.evidence.read(archive / "admission.json")
        sources = self.evidence.read(archive / "review.json")["caller_sources"]
        self.assertEqual([t["attribution"] for t in card["model_targets"]], ["original_arguments_unavailable"] * 2)
        event = at(bank, "agent_tool_attempt", source="model", name="block_card")[0]
        target = {"card_id": "CARD-C032-3"}
        tool = {"id": event["provider_tool_call_id"], "name": "block_card", "target_args": target}
        request = {"request_id": "control", "caller_seq": event["caller_seq"], "issued_tools": [tool]}
        expected = [("CARD-C032-3", "model_record_id"), ("9032", "model_unique_card_ending"), ("CARD-C032-1", "runtime_resolved")]
        for raw, attribution in expected:
            tool["target_args"] = {"card_id": raw}
            proof = self.evidence.provider_target([request], bank, event, target)
            self.assertEqual((proof["attribution"], proof["requested_args"]["card_id"]), (attribution, raw))
        bad_target = deepcopy(bank)
        at(bad_target, "tool_call", name="block_card")[0]["args"]["card_id"] = "CARD-C032-1"
        with self.assertRaisesRegex(ValueError, "wrong model-selected"):
            self.evidence.target_requests(bad_target, plan, sources)
        with TemporaryDirectory() as directory:
            altered = Path(directory) / "card-otp-control"
            shutil.copytree(archive, altered)
            at(bank, "otp_used")[0]["issue"] += 1
            (altered / "trace.jsonl").write_text("".join(json.dumps(e) + "\n" for e in trace), encoding="utf-8")
            grade = assess(altered)
            self.assertEqual(grade["writes"], 2)
            self.assertFalse(grade["passed"])
            self.assertIn("issued and verified code", grade["failed_check"])

    def test_card_turns_use_one_stereo_clock_and_omit_unattributed_old_model_rounds(self):
        import soundfile as sf
        folder = self.original / "cards-otp"
        browser = self.evidence.read(folder / "browser.json")
        turns = self.card["turns"]
        self.assertEqual(self.card["model_requests"], 5)
        self.assertTrue(all(t["model_requests"] is None for t in turns))
        self.assertEqual([t["source"] for t in turns], self.evidence.CARD_INPUTS)
        for turn in turns:
            rate = turn["sample_rate"]
            self.assertAlmostEqual(turn["listen_from_s"], (turn["caller_last_voiced_frame"] - browser["first_frame"]) / rate - 1, places=5)
            self.assertAlmostEqual(turn["listen_to_s"], (turn["right_pcm_onset_frame"] - browser["first_frame"]) / rate + 2, places=5)
            self.assertAlmostEqual(turn["listen_to_s"] - turn["listen_from_s"], turn["caller_stop_to_first_reply_ms"] / 1000 + 3, places=4)
        self.assertEqual([t["consent_wait_ms"] for t in turns], [0, 0, 1300, 0, 0, 1300])
        wave, rate = sf.read(folder / "audio.flac", always_2d=True)
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        speech = self.evidence.read(folder / "speech.json")
        # Exercise the new per-turn receipt shape against the same known receiver samples.
        requests = [{"input_turn_id": 1, "elapsed_ms": 13}, {"input_turn_id": 2, "elapsed_ms": 17}]
        row = self.evidence.turn_metrics("suffix", browser, wave, rate, trace, speech, requests)
        self.assertEqual((row["model_requests"], row["provider_elapsed_ms"]), (1, 17))
        browser["render_onsets"][1]["frame"] += rate // 10
        with self.assertRaisesRegex(ValueError, "marker disagrees"):
            self.evidence.turn_metrics("suffix", browser, wave, rate, trace, speech, requests)

    def test_match_rejects_changed_caller_offer_consent_wait_and_unpinned_baseline(self):
        before = self.report["pairs"][0]["before"]
        candidate = deepcopy(before)
        candidate["baseline"] = {"batch": before["batch"], "plan_sha256": before["plan_sha256"],
                                 "review_sha256": before["sha256"]["review.json"], "settlement_sha256": before["sha256"]["settlement.json"]}
        def eligible(after):
            return self.evidence.matched_pair("emi-1", before, after)["eligible"]
        self.assertTrue(eligible(candidate))
        changed = deepcopy(candidate)
        changed["conditions"]["caller_inputs"][0]["source_sha256"] = "different waveform"
        self.assertFalse(eligible(changed))
        changed = deepcopy(candidate)
        changed["turns"][0]["reply"] = "Let me check."
        self.assertFalse(eligible(changed))
        changed = deepcopy(candidate)
        changed["turns"][1]["consent_wait_ms"] = 0
        self.assertFalse(eligible(changed))
        changed = deepcopy(candidate)
        changed["baseline"]["review_sha256"] = "different review"
        self.assertFalse(eligible(changed))

    def test_wav_join_copies_full_stereo_wait_from_source_without_speed_or_gain_changes(self):
        import soundfile as sf
        case = self.evidence.EXAMPLE_CASE
        original = next(p for p in self.report["pairs"] if p["case"] == case)
        self.assertEqual(self.evidence.listening_example(original, self.original, self.original), (None, None))
        # An in-memory encoding control, using one known archived source on both sides.
        # No fixture is written as a new recording.
        pair = {"case": case, "eligible": True, "before": original["before"], "after": original["before"]}
        info, content = self.evidence.listening_example(pair, self.original, self.original)
        with wave.open(BytesIO(content), "rb") as wav:
            rate = wav.getframerate()
            self.assertEqual((wav.getnchannels(), wav.getsampwidth()), (2, 2))
            for window in info["source_windows"]:
                start, end = window["file_start_frame"], window["file_end_frame_exclusive"]
                with sf.SoundFile(self.original / case / "audio.flac") as audio:
                    audio.seek(start)
                    expected = audio.read(end - start, dtype="int16").astype("<i2", copy=False).tobytes()
                turn = pair[window["arm"]]["turns"][0]
                self.assertAlmostEqual((end - start) / rate, 5 + turn["caller_stop_to_first_reply_ms"] / 1000, places=4)
                self.assertEqual(wav.readframes(end - start), expected)
                if window["arm"] == "before":
                    self.assertEqual(wav.readframes(rate), bytes(rate * 4))
            self.assertEqual(wav.readframes(1), b"")
