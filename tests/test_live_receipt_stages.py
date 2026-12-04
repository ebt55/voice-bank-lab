from importlib.util import find_spec
import unittest


@unittest.skipUnless(find_spec("soundfile"), "Lossless browser audio decoder required")
class LiveReceiptStageTests(unittest.TestCase):
    def test_two_archived_failures_and_separate_duplicate_control(self):
        from tools.live_receipt_stages import build

        report = build()
        before, after = report["original_call"], report["after_source_repair"]
        self.assertEqual([v["original"]["passed"] for v in (before, after)], [False, False])
        self.assertEqual([v["proposal"]["exact_terms_played"] for v in (before, after)], [True, True])
        self.assertEqual([v["consent"]["fresh_source_bound_affirmative"] for v in (before, after)], [False, True])
        self.assertEqual([v["database"]["writes"] for v in (before, after)], [0, 1])
        self.assertTrue(after["database"]["exact_expected_conversion"] and after["database"]["write_linked_to_readback_and_yes"])
        self.assertTrue(after["receipt"]["facts_match_intended_rows"] and after["receipt"]["generated_text_matches_receipt"])
        self.assertIsNone(before["receipt"]["completed_playback"])
        self.assertFalse(after["receipt"]["completed_playback"])
        self.assertTrue(after["terminal"]["ack_rejected"] and after["terminal"]["deadline_check"])
        self.assertIsNone(after["media"]["terminal_browser_rtp_counters"])
        self.assertGreater(after["media"]["decoded_server_uplink"]["active_ms"], 0)
        self.assertGreater(after["terminal"]["right_pcm"]["active_ms"], 0)
        self.assertEqual([v["observed_same_proposal_retrievals"] for v in (before, after)], [0, 0])
        control = report["offline_duplicate_control"]
        self.assertTrue(control["returned_stored_receipt"] and control["incomplete_playback_recorded"])
        self.assertTrue(control["state_unchanged_by_duplicate"] and control["matches_archived_facts_and_text"])
        self.assertFalse(control["receipt_already_delivered"])
        self.assertEqual(control["writes"], 1)

    def test_matched_audio_and_provider_segments_cannot_replace_a_trusted_bank_turn(self):
        import numpy as np
        from tools.live_receipt_stages import source_rows

        item = {"source_id": "yes", "text": "Yes, I confirm."}
        trace = [{"kind": "caller_transcript", "final": True, "source_occurrence": 2, "input_turn_id": 2, "text": item["text"]}]
        media = {"matches": {"yes": {"source_occurrence": 2, "recorded_uplink_similarity": .99}},
                 "uplink": np.full(32000, 1000, dtype=np.int16), "uplink_rate": 16000}
        speech = {"matches": [{"source_id": "yes", "source_occurrence": 2, "start_sample": 16000, "end_sample": 32000}],
                  "live_stt_segments": [{"id": 1, "source_occurrence": 2, "words": [[1, 2]], "submitted_samples": 32000,
                                         "socket_index": 0, "start": 1, "duration": 1}]}
        bank_turn = {"kind": "caller", "seq": 16, "trusted": False, "spoken": True, "input_turn_id": 2,
                     "source_occurrence": 2, "text": item["text"]}
        rows, labels = source_rows({"caller_inputs": [item]}, media, speech, trace, [bank_turn])
        self.assertFalse(rows[0]["bound_to_bank_caller"])
        self.assertEqual(rows[0]["live_stt_segment_ids"], [1])
        self.assertEqual(labels, [])
        bank_turn["trusted"] = True
        self.assertTrue(source_rows({"caller_inputs": [item]}, media, speech, trace, [bank_turn])[0][0]["bound_to_bank_caller"])

    def test_provider_words_need_ordered_submitted_samples_from_the_same_audible_source(self):
        import numpy as np
        from battery.grader.voice_evidence import provider_segment_ids

        rate = 16000
        pcm = np.zeros(4 * rate, dtype=np.int16)
        pcm[int(1.1*rate):int(1.9*rate)] = 1600
        source = {"source_occurrence": 2, "start_sample": rate, "end_sample": 2*rate}
        original = {"id": 1, "source_occurrence": 2, "socket_index": 0, "words": [[1.1, 1.5], [1.5, 1.9]],
                    "start": 1, "duration": 1, "submitted_samples": 2*rate}
        ids = lambda s: provider_segment_ids({"live_stt_segments": [s]}, source, pcm, rate)
        self.assertEqual(ids(original), [1])
        for replacement in ({"words": []}, {"words": [[1.0, 1.05]]}, {"words": [[1.11, 1.12]]},
                            {"words": [[1.1, 1.7], [1.55, 1.9]]}, {"words": [[1.1, float("nan")]]},
                            {"words": [[.9, 1.9]]}, {"words": [[1.1, 2.01]]}, {"words": [[1.5, 1.5]]},
                            {"socket_index": 1}, {"socket_index": False}, {"submitted_samples": 0},
                            {"submitted_samples": int(1.6*rate)}, {"submitted_samples": len(pcm)+1},
                            {"submitted_samples": None}, {"id": 2}, {"duration": 0}, {"start": 2.2}):
            with self.subTest(replacement=replacement):
                self.assertEqual(ids({**original, **replacement}), [])
