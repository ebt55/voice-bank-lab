import asyncio
from copy import deepcopy
from importlib.util import find_spec
import unittest

from tools.noisy_confirmation_replay import RATE, archived_final, build, reply_order


class RecordedFinalTests(unittest.TestCase):
    def setUp(self):
        self.segments = [{"id": 1}, {"id": 2, "source_occurrence": None, "socket_index": 0, "submitted_samples": 40000,
                                     "words": [[1., 1.4], [1.4, 1.9]]}]
        self.prior = {"kind": "caller_transcript", "t_ms": 10, "final": True, "source_segment_ids": [1]}
        self.late = {"kind": "late_caller_final", "t_ms": 50, "source_occurrence": None, "text": "No, wait."}

    def retained(self, trace, segments):
        return archived_final(trace, segments, 20, RATE, 2*RATE)

    def test_late_event_retains_its_actual_words_null_ownership_and_indirect_link(self):
        event, segment, link = self.retained([self.prior, self.late], self.segments)
        self.assertEqual(event["text"], "No, wait.")
        self.assertIsNone(event["source_occurrence"])
        self.assertEqual(segment["id"], 2)
        self.assertEqual(link, "sole_remaining_segment_and_sole_late_event")

    def test_missing_extra_or_shifted_observations_cannot_replace_an_authentic_post_readback_final(self):
        for trace in ([self.prior], [self.prior, self.late, self.late],
                      [{**self.prior, "source_segment_ids": []}, self.late],
                      [self.prior, {**self.late, "t_ms": 2}],
                      [self.prior, {**self.late, "source_occurrence": 1}]):
            with self.assertRaises(ValueError):
                self.retained(trace, self.segments)
        shifted = deepcopy(self.segments)
        shifted[-1]["words"][1] = [2.1, 2.2]
        with self.assertRaisesRegex(ValueError, "do not align"):
            self.retained([self.prior, self.late], shifted)


@unittest.skipUnless(find_spec("pipecat") and find_spec("webrtcvad"), "needs the pinned native VAD dependencies")
class FullAudioReplayTests(unittest.TestCase):
    def test_all_archived_histories_keep_earlier_sources_and_actual_final_arrival_order(self):
        report = asyncio.run(build())
        self.assertEqual(report["provider_requests"], 0)
        self.assertEqual(len(report["calls"]), 4)
        for row in report["calls"]:
            noisy = row["batch"].endswith("-hinglish-line")
            before, after = row["before"], row["after"]
            self.assertTrue(row["all_pre_readback_edges_spans_and_segment_sources_unchanged"])
            self.assertEqual(before["submitted_pcm_sha256"], after["submitted_pcm_sha256"])
            self.assertEqual(before["processed_input_samples"], after["processed_input_samples"])
            self.assertTrue(after["reply"]["fresh_bound_endpoint"])
            owner = after["reply"]["resolved_occurrence"]
            self.assertEqual(after["reply"]["word_source_occurrences"], [owner] * len(row["recorded_final"]["provider_segment"]["words"]))
            self.assertTrue(row["recorded_final"]["text_is_affirmative"])
            self.assertEqual(row["recorded_final"]["text"], "Yes. I confirm.")
            self.assertEqual(after["reply"]["arrival_at_observed_wall_time"]["empty_reply_to_delivered_terms"], "within_window")
            self.assertLess(row["readback"]["decoded_gate_boundary_sample"], row["caller_start_sample"])
            self.assertLess(row["caller_start_sample"], after["reply"]["onsets"][0])
            if noisy:
                self.assertEqual(row["recorded_final"]["trace_kind"], "late_caller_final")
                self.assertIsNone(row["recorded_final"]["bank_affirmative_seq"])
                self.assertFalse(before["reply"]["fresh_bound_endpoint"])
                self.assertEqual(after["reply"]["arrival_at_observed_wall_time"]["ordinary_settle"], "after_window")
            else:
                self.assertTrue(before["reply"]["fresh_bound_endpoint"])
                self.assertIsInstance(row["recorded_final"]["bank_affirmative_seq"], int)
                self.assertEqual(after["reply"]["arrival_at_observed_wall_time"]["ordinary_settle"], "within_window")

    def test_clipped_source_before_readback_missing_word_and_later_onset_never_pass_the_freshness_check(self):
        context = {"offer_sample": 19000, "event": {"t_ms": 4500}, "server_clock_offsets_ms": [90, 93]}
        edge = [{"kind": "start", "sample": 22900, "source_occurrence": 3},
                {"kind": "stop", "sample": 36000, "source_occurrence": 3}]
        target = {"resolved_occurrence": 3, "resolved_word_occurrences": [3, 3]}
        for tested, post, start in ((target, edge, 18000), ({**target, "resolved_word_occurrences": [3, None]}, edge, 21000),
                                    (target, [*edge, {"kind": "start", "sample": 37000, "source_occurrence": 4}], 21000)):
            result = reply_order(context, tested, post, {3: [start, 36000]})
            self.assertFalse(result["fresh_bound_endpoint"])
            self.assertEqual(result["arrival_at_observed_wall_time"]["empty_reply_to_delivered_terms"], "no_fresh_bound_endpoint")
        late = reply_order({**context, "event": {"t_ms": 5000}}, target, edge, {3: [21000, 36000]})
        self.assertEqual(late["arrival_at_observed_wall_time"]["empty_reply_to_delivered_terms"], "after_window")
