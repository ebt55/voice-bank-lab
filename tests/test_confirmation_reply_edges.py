"""Public immediate replies, ambiguous source spans and delayed provider segments."""

import importlib.util
import unittest


@unittest.skipUnless(importlib.util.find_spec("pipecat") and importlib.util.find_spec("aiortc"), "requires pinned voice dependencies")
class ConfirmationReplyEdgesTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_audio_gap_matrix_and_early_source_refusals(self):
        from tools.confirmation_reply_edges import ACK, GAPS, RATE, measure, stimuli

        rows = await measure(stimuli())
        for item in rows:
            with self.subTest(case=item["condition"], gap=item["gap_ms"]):
                if item["condition"] in ("readback_echo_half_gain", "readback_echo_unattenuated"):
                    self.assertEqual(len(item["onsets"]), 1)
                    self.assertIsNone(item["synthetic_interior_span_source"])
                elif item["condition"] not in ("clean", "noise_codec"):
                    self.assertFalse(item["onsets"])
                elif item["gap_ms"] < 0:
                    self.assertIsNone(item["synthetic_interior_span_source"])
                    self.assertIsNone(item["shifted_recorded_word_source"])
                else:
                    self.assertEqual(len(item["onsets"]), 1)
                    self.assertEqual(len(item["endpoints"]), 1)
                    self.assertGreater(item["onsets"][0], ACK + item["gap_ms"] * RATE / 1000)
                    self.assertEqual(item["synthetic_interior_span_source"], 1)
                    self.assertEqual(item["shifted_recorded_word_source"], 1 if item["gap_ms"] == 400 else None)
        self.assertEqual(len(rows), 2 * len(GAPS) + 5)

    async def test_real_deadlines_reoffer_and_withdrawal_sqlite_outcomes(self):
        from tools.confirmation_reply_edges import conversation_trials

        rows = {r["case"]: r for r in await conversation_trials()}
        self.assertEqual(rows["split_across_900ms"]["source_segment_ids"], [[1, 2]])
        self.assertEqual(rows["split_across_900ms"]["sqlite_domain_writes"], 1)
        self.assertEqual(rows["split_after_deadline"]["repeat_reasons"], ["late_confirmation_fragment"])
        self.assertEqual(rows["split_after_deadline"]["sqlite_domain_writes"], 0)
        self.assertEqual(rows["late_without_first_part"]["repeat_reasons"], ["no_final_at_reply_deadline"])
        self.assertEqual(rows["incomplete_at_deadline"]["repeat_reasons"], ["unbound_or_incomplete_confirmation"])
        self.assertEqual(rows["incomplete_at_deadline"]["sqlite_domain_writes"], 0)
        self.assertEqual(rows["unbound_twice"]["observations"][-1], "closed_after_second_ambiguous_reply")
        self.assertEqual(rows["unbound_twice"]["sqlite_domain_writes"], 0)
        self.assertEqual(rows["unbound_then_fresh"]["repeat_reasons"], ["unbound_or_incomplete_confirmation"])
        self.assertEqual(rows["unbound_then_fresh"]["sqlite_domain_writes"], 1)
        self.assertEqual(rows["withdraw_at_one_second"]["sqlite_domain_writes"], 0)

