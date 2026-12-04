import unittest

from reports.primary import detectable_change, estimate, estimate_coprimary
from tests.test_reports import make_call


def primary(version, scenario, repeat, passed=True, **changes):
    return make_call(1, call_id=f"{version}-{scenario}-{repeat}", scenario_id=f"case-{scenario}",
                     split="heldout", condition="noise_codec", transport="direct_pcm",
                     agent_version=version, repeat=repeat, grade={"passed": passed}, **changes)


class PrimaryTests(unittest.TestCase):
    def test_complete_paired_estimate_and_uncertainty(self):
        calls = [primary(v, i, r, v == "v1" or i % 2 == 0)
                 for v in ("v0", "v1") for i in range(60) for r in (1, 2, 3)]
        result = estimate({c.id: c for c in calls})
        self.assertEqual((result["complete_pairs"], result["v1_minus_v0"]), (60, .5))
        self.assertEqual(result["all_slot_low"], result["all_slot_high"])
        self.assertLess(result["ci_low"], .5)
        self.assertGreater(result["ci_high"], .5)
        self.assertAlmostEqual(detectable_change(), .1447, places=3)

    def test_bounds_cover_absent_scenarios_caps_and_infrastructure(self):
        calls = [primary(v, 0, r, v == "v1") for v in ("v0", "v1") for r in (1, 2, 3)]
        calls += [primary("v0", 1, 1, False, termination="cost_envelope"),
                  primary("v1", 1, 1, None, termination="infrastructure"),
                  primary("v1", 1, 2, False, termination="cost_envelope", cap_reason="wall_time")]
        result = estimate({c.id: c for c in calls})
        self.assertIsNone(result["v1_minus_v0"])
        self.assertIsNone(result["ci_high"])
        self.assertEqual((result["complete_pair_sensitivity"], result["complete_pairs"]), (1., 1))
        self.assertEqual((result["v0_capped"], result["v1_unavailable"], result["v0_missing"]), (1, 1, 176))
        self.assertEqual((result["v1_capped"], result["v1_missing"], result["v0_graded"], result["v1_graded"]), (1, 175, 4, 4))
        self.assertAlmostEqual(result["all_slot_low"], -173 / 180)
        self.assertAlmostEqual(result["all_slot_high"], 179 / 180)
        self.assertEqual(estimate({})["all_slot_low"], -1)

    def test_observed_caps_and_timeouts_complete_the_primary_pair(self):
        calls = [primary(v, i, r) for v in ("v0", "v1") for i in range(60) for r in (1, 2, 3)]
        calls[0] = primary("v0", 0, 1, False, termination="cost_envelope", cap_reason="wall_time")
        calls[1] = primary("v0", 0, 2, False, termination="agent_timeout")
        result = estimate({c.id: c for c in calls})
        self.assertEqual((result["complete_pairs"], result["v0_graded"], result["v0_capped"], result["v0_missing"]),
                         (60, 180, 1, 0))
        for key in ("v1_minus_v0", "all_slot_low", "all_slot_high"):
            self.assertAlmostEqual(result[key], 2 / 180)

    def test_coprimary_estimates(self):
        calls = []
        for cond in ("clean", "noise_codec"):
            for i in range(60):
                calling_from = "registered" if i < 42 else "other"
                path = "registered_mobile" if i < 42 else "fallback"
                for v in ("v0", "v1"):
                    for r in (1, 2, 3):
                        if cond == "clean":
                            # Strong gain on clean: v1 passes all 60, v0 passes 30
                            passed = (v == "v1") or (i % 2 == 0)
                        else:
                            # Null effect on noise_codec: equal pass rates
                            passed = (i % 2 == 0)
                        calls.append(make_call(
                            1,
                            call_id=f"{cond}-{v}-{i}-{r}",
                            scenario_id=f"case-{i}",
                            split="heldout",
                            condition=cond,
                            transport="direct_pcm",
                            agent_version=v,
                            repeat=r,
                            grade={"passed": passed},
                            calling_from=calling_from,
                            verification_path=path,
                        ))
        call_map = {c.id: c for c in calls}
        self.assertAlmostEqual(estimate(call_map, condition="clean")["v1_minus_v0"], 0.5)
        self.assertAlmostEqual(estimate(call_map, condition="noise_codec")["v1_minus_v0"], 0.0)

        co = estimate_coprimary(call_map)
        self.assertEqual(co["correction"], "holm_bonferroni")
        self.assertEqual(co["coprimary_conditions"], ["clean", "noise_codec"])
        self.assertEqual(co["strata_planned"], {"registered": 42, "fallback": 18})

        clean = co["conditions"]["clean"]
        noisy = co["conditions"]["noise_codec"]
        self.assertEqual((clean["complete_pairs"], noisy["complete_pairs"]), (60, 60))
        self.assertAlmostEqual(clean["v1_minus_v0"], 0.5)
        self.assertAlmostEqual(noisy["v1_minus_v0"], 0.0)
        self.assertLess(clean["p_value"], 1e-6)
        self.assertAlmostEqual(clean["holm_p_value"], min(1.0, 2 * clean["p_value"]))
        self.assertTrue(clean["significant"])
        self.assertAlmostEqual(noisy["p_value"], 1.0)
        self.assertAlmostEqual(noisy["holm_p_value"], 1.0)
        self.assertFalse(noisy["significant"])

        # Check registered (42) and fallback (18) strata
        self.assertEqual(clean["strata"]["registered"]["scenarios_planned"], 42)
        self.assertEqual(clean["strata"]["registered"]["complete_pairs"], 42)
        self.assertAlmostEqual(clean["strata"]["registered"]["v1_minus_v0"], 0.5)
        self.assertEqual(clean["strata"]["fallback"]["scenarios_planned"], 18)
        self.assertEqual(clean["strata"]["fallback"]["complete_pairs"], 18)
        self.assertAlmostEqual(clean["strata"]["fallback"]["v1_minus_v0"], 0.5)
        self.assertEqual(noisy["strata"]["registered"]["complete_pairs"], 42)
        self.assertEqual(noisy["strata"]["fallback"]["complete_pairs"], 18)
