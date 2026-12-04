from collections import Counter
import unittest

from tools import fresh_study_design as design


class FreshStudyDesignTests(unittest.TestCase):
    def test_rounds_have_unique_complete_blocks_and_balanced_order(self):
        waves = design.wave_plan()
        self.assertEqual(waves, design.wave_plan())
        self.assertNotEqual(waves, design.wave_plan(10))
        assignments = [slot for wave in waves for slot in wave]
        self.assertEqual(len(assignments), len(set(assignments)))
        cell_counts = Counter((repeat, condition, arm) for repeat, _, _, condition, arm in assignments)
        self.assertEqual(len(cell_counts), 8)
        self.assertEqual(set(cell_counts.values()), {240})
        self.assertEqual([len(wave) for wave in waves], ([148] * 6 + [72]) * 2)
        first_arms = Counter()
        for wave in waves:
            self.assertEqual(len({r[0] for r in wave}), 1)
            for off in range(0, len(wave), 4):
                block = wave[off:off + 4]
                self.assertEqual(len({r[:3] for r in block}), 1)
                self.assertEqual({r[3:] for r in block}, {(c, a) for c in design.CONDITIONS for a in design.ARMS})
                self.assertEqual(block[0][3], block[1][3])
                first_arms.update([(block[0][0], block[0][3], block[0][4]), (block[2][0], block[2][3], block[2][4])])
        self.assertEqual(set(first_arms.values()), {120})

    def test_fixed_caller_cost_is_invariant_and_power_is_per_condition(self):
        output = design.build()
        quote = output["historical_length_estimate_usd"]
        self.assertEqual(quote[2]["openai_caller"], quote[3]["openai_caller"])
        self.assertAlmostEqual(quote[2]["total"], 31.736256)
        power = output["per_condition_planning_power"]
        self.assertAlmostEqual(power["clean_2"]["power_alpha_025_at_3_5_8pp"][2], .8568)
        self.assertLess(power["noise_2"]["power_alpha_025_at_8pp_customer_icc_10pct"], .71)

    def test_missing_or_unsettled_pairs_cannot_be_priced_as_full_coverage(self):
        rows = []
        for kind in design.PACK_COUNTS:
            for i, condition in enumerate(design.CONDITIONS, 1):
                for arm in design.ARMS:
                    rows.append(dict(type=kind, case=kind + "-case", condition=condition, repeat=i, arm=arm,
                                     pair_id=f"{kind}-{i}", session_bound=True, meter_complete=True, billing="settled",
                                     aura_submitted_chars=100, nova_rounded_seconds=10, openai_nusd=20, deepgram_nusd=90))
        full = design.matched_usage({"calls": rows})
        self.assertEqual(full["matched_metered_pairs"], 14)
        self.assertEqual(full["projected_1920_calls_excludes_fixed_caller_tts"]["aura_submitted_chars"], 192000)
        rows[0]["billing"] = "retained"
        partial = design.matched_usage({"calls": rows})
        self.assertEqual(partial["matched_metered_pairs"], 13)
        self.assertIsNone(partial["projected_1920_calls_excludes_fixed_caller_tts"])
        self.assertEqual(len(partial["missing_cells"]), 2)

    def test_direct_quote_weights_the_posted_window_and_retains_cap_gaps(self):
        caps = {kind: {"input_tokens": 10, "output_tokens": 10, "request_output": 2, "audio_seconds": 10,
                       "wall_seconds": 10, "agent_chars": 50} for kind in design.PACK_COUNTS}
        rows = [dict(type=kind, arm=arm, condition=condition, termination="completed", openai_nusd=1000,
                     speech_meter_complete=True, eligible_for_type_maxima=True, resource_observation_complete=True,
                     generated_agent_chars=50, aura_submitted_chars=100, nova_rounded_seconds=10, input_tokens=20,
                     input_token_preflight=95, output_tokens=12, max_request_output_tokens=3, wall_seconds=5.1)
                for kind in caps for condition in design.CONDITIONS for arm in design.ARMS]
        observed = {"calls": rows, "billing": "posted", "deepgram_posted_nusd": 28 * 12345}
        report = design.direct_estimate(observed, caps)
        forecast = report["expected_study_usage"]
        self.assertEqual(forecast["openai_agent_nusd"], 1920 * 1000)
        self.assertEqual(forecast["deepgram_nusd_mix_weighted_at_multilingual_list"], 1920 * 12345)
        common = report["direct_only_cap_review"]["single"]["common_reservation_floor"]
        self.assertEqual((common["input_tokens"], common["wall_seconds"], common["agent_chars"]), (95, 11, 200))
        for row in rows:
            if row["type"] == "single" and row["arm"] == "v0":
                row["termination"] = "desync"
        sparse = design.direct_estimate(observed, caps)
        sparse_single = sparse["direct_only_cap_review"]["single"]
        self.assertIsNone(sparse_single["common_reservation_floor"])
        self.assertEqual(sparse_single["pooled_arms"], ["v0"])
        self.assertEqual(sparse_single["provisional_caps"], common)
        self.assertGreater(sparse["provisional_first_attempt_nusd"]["maximum_148_call_wave_combined"], 0)
        observed["billing"] = "retained"
        self.assertIsNone(design.direct_estimate(observed, caps)["expected_study_usage"])
        rows.append(rows[0])
        with self.assertRaisesRegex(ValueError, "one assigned observation"):
            design.direct_estimate(observed, caps)

    def test_published_cost_and_readiness_recompute_from_all_28_slots(self):
        report = design.build(direct=design.EVIDENCE / "release-qualification/direct-cost.json")["public_direct_pcm"]
        self.assertEqual(report["assigned"], 28)
        self.assertAlmostEqual(report["current_voice_forecast_usd"]["total"], 37.806952)
        self.assertEqual(report["proposed_readiness_screen"]["thresholds_exceeded"], ["v0:desync"])

    def test_common_sizing_keeps_denied_preflights_and_requires_complete_distinct_cohorts(self):
        root = design.EVIDENCE / "release-qualification"
        old = design.read(root / "direct-cost.json")
        new = design.read(root / "birthday-cost.json")
        self.assertGreaterEqual(design.public_sizing([old])["direct_only_cap_review"]["barge"]["provisional_caps"]["input_tokens"],
                                53103)
        proposal = design.public_sizing([old, new])
        self.assertEqual(proposal["assignments"], 56)
        self.assertEqual(proposal["normally_completed_by_condition"]["hinglish"]["v0"], {"clean": 0, "noise_codec": 0})
        with self.assertRaisesRegex(ValueError, "distinct"):
            design.public_sizing([old, old])
        with self.assertRaisesRegex(ValueError, "matched"):
            design.public_sizing([old, {**new, "calls": new["calls"][:-1]}])
