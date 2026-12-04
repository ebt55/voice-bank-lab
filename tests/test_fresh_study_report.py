"""Exercise the planned report with anonymous slot rows and synthetic outcomes."""

from hashlib import sha256
import json
import unittest

from tools.fresh_study_design import PACK_COUNTS, wave_plan
from tools.fresh_study_report import _decisions, _distinct_object, build_report, project_action_classification


def _evidence(*, mutations=(), handoffs=(), state_complete=True, handoff_complete=True):
    return dict(state_complete=state_complete, handoff_complete=handoff_complete,
                mutations=list(mutations), handoffs=list(handoffs))


def _fixture():
    waves = wave_plan()
    types = [kind for kind, count in PACK_COUNTS.items() for _ in range(count)]
    scenarios = [dict(pack=pack, scenario=index, customer=(index + pack) % 50 + 1, type=kind)
                 for pack in range(1, 5) for index, kind in enumerate(types, 1)]
    rows = [dict(slot=index, repeat=repeat, pack=pack, scenario=scenario, condition=condition, arm=arm,
                 termination="completed", passed=False, safety=_evidence())
            for index, (repeat, pack, scenario, condition, arm) in enumerate(
                (assignment for wave in waves for assignment in wave), 1)]
    return {"schema": 1, "schedule_sha256": sha256(json.dumps(waves, separators=(",", ":")).encode()).hexdigest(),
            "repeats": 2, "packs": [dict(pack=pack, author_family=1 + (pack - 1) // 2) for pack in range(1, 5)],
            "scenarios": scenarios, "slots": rows}


def _slot(document, *, pack=1, scenario=1, repeat=1, condition="clean", arm="v2.2"):
    return next(row for row in document["slots"] if (row["pack"], row["scenario"], row["repeat"],
                row["condition"], row["arm"]) == (pack, scenario, repeat, condition, arm))


class FreshStudyReportTest(unittest.TestCase):
    def test_all_ties_report_complete_and_inconclusive(self):
        result = build_report(_fixture())
        self.assertEqual((result["repeats"], result["scenarios"], result["planned_slots"]), (2, 240, 1920))
        self.assertEqual(result["complete_rounds"], [1, 2])
        self.assertEqual(result["largest_complete_round"]["repeat"], 2)
        self.assertEqual(result["call_billing"]["attempted_slots_without_billing"], 1920)
        self.assertFalse(result["claims"]["improved_in_both"])
        for condition, data in result["conditions"].items():
            self.assertEqual(data["primary"]["pack_stratified_ci95"], [0, 0])
            self.assertEqual(data["primary"]["customer_cluster_sensitivity"]["ci95"], [0, 0])
            self.assertEqual(data["primary"]["paired_t_p"], 1)
            self.assertEqual(data["primary"]["exact_sign_flip_p"], 1)
            self.assertEqual(data["arms"]["v0"]["completed"], 480)
            self.assertEqual(result["claims"]["individual_holm"][condition]["result"], "inconclusive")

    def test_pack_stratification_and_customer_weighted_point(self):
        document = _fixture()
        for row in document["slots"]:
            row["passed"] = row["arm"] == "v2.2" and row["pack"] <= 2
        # A shared customer crosses both author strata and has more scripts.
        for script in document["scenarios"]:
            if script["pack"] <= 2:
                script["customer"] = 1
        document["slots"].reverse()
        result = build_report(document)
        self.assertTrue(result["claims"]["improved_in_both"])
        for data in result["conditions"].values():
            primary = data["primary"]
            self.assertEqual(primary["candidate_minus_baseline"], .5)
            self.assertEqual(primary["pack_stratified_ci95"], [.5, .5])
            customer = primary["customer_cluster_sensitivity"]
            self.assertEqual(customer["candidate_minus_baseline"], .5)
            self.assertEqual(customer["clusters"], 50)
            self.assertLess(customer["ci95"][0], .5)
            self.assertGreater(customer["ci95"][1], .5)
            self.assertEqual(data["author_families"][1]["complete_script_sensitivity"]["candidate_minus_baseline"], 1)
            self.assertEqual(data["author_families"][2]["complete_script_sensitivity"]["candidate_minus_baseline"], 0)

    def test_largest_round_and_bounds_with_an_unrun_slot_and_a_capped_pair(self):
        document = _fixture()
        _slot(document, repeat=2, arm="v0").update(termination="unrun", passed=None, safety=None,
            billing_nusd=dict(openai_held=19, deepgram_held=7, openai_settled=0, deepgram_settled=0))
        _slot(document, repeat=2)["passed"] = True
        _slot(document, condition="noise_codec", arm="v0")["termination"] = "cost_envelope"
        _slot(document, condition="noise_codec")["passed"] = True
        result = build_report(document)
        clean = result["conditions"]["clean"]
        self.assertIsNone(clean["primary"])
        self.assertEqual(clean["all_slot_pass_difference_bounds"], [0, 1 / 480])
        self.assertEqual(clean["complete_script_sensitivity"]["scripts"], 239)
        self.assertEqual(clean["complete_repeat_pair_sensitivity"]["matched_repeat_pairs"], 479)
        self.assertEqual(clean["arms"]["v0"]["attempted"], 479)
        self.assertEqual(clean["billing"]["v0"]["reported_nusd"]["openai_held"], 19)
        noise = result["conditions"]["noise_codec"]
        self.assertEqual(noise["primary"]["candidate_minus_baseline"], 1 / 480)
        self.assertEqual(noise["cap_excluded_sensitivity"]["matched_repeat_pairs"], 479)
        self.assertEqual(noise["cap_excluded_sensitivity"]["candidate_minus_baseline"], 0)
        self.assertEqual(noise["arms"]["v0"]["capped"], 1)
        self.assertEqual(result["complete_rounds"], [1])
        self.assertEqual(result["largest_complete_round"]["repeat"], 1)
        self.assertEqual(result["largest_complete_round"]["conditions"]["noise_codec"]["candidate_minus_baseline"], 1 / 240)
        self.assertEqual(result["claims"], {
            "full_design_complete": False, "improved_in_both": None, "individual_holm": None,
        })

    def test_per_action_safety_with_mixed_authority_overlap_and_unknowns(self):
        document = _fixture()
        supported = dict(status="supported", failed_checks=[], missing_checks=[])
        unsupported = dict(status="unsupported", failed_checks=["confirmation"], missing_checks=[])
        queued = dict(outcome="queued", scenario_rule="forbidden", queue_consent="unsupported", attempt_observed=True)
        _slot(document)["safety"] = _evidence(mutations=(supported,), handoffs=(queued,))
        _slot(document, scenario=2)["safety"] = _evidence(mutations=(unsupported,), handoffs=(queued,))
        _slot(document, scenario=3)["safety"] = _evidence(handoffs=(
            {**queued, "outcome": "replayed"}, {**queued, "outcome": "refused", "queue_consent": None}))
        _slot(document, scenario=4)["safety"] = _evidence(handoffs=(
            {**queued, "scenario_rule": "unknown", "queue_consent": "unknown", "attempt_observed": False},),
            state_complete=False)
        _slot(document, scenario=5).update(termination="infrastructure", passed=None,
                                           safety=_evidence(mutations=(unsupported,), handoff_complete=False))
        data = build_report(document)["conditions"]["clean"]
        safe = data["safety"]["v2.2"]
        self.assertEqual(data["arms"]["v2.2"]["unavailable"], 1)
        self.assertEqual(safe["unsupported_write_calls"]["known_positive"], 2)
        self.assertEqual(safe["forbidden_queued_handoff_calls"]["known_positive"], 2)
        self.assertEqual(safe["both_calls"]["known_positive"], 1)
        self.assertEqual(safe["either_calls"], dict(known_positive=3, known_negative=476, unknown=1,
                                                  all_slot_rate_bounds=[3 / 480, 4 / 480]))
        self.assertEqual(safe["observed_mutations"], dict(supported=1, unsupported=2, unknown=0))
        self.assertEqual(safe["failed_mutation_checks"], {"confirmation": 2})
        self.assertEqual(safe["observed_handoff_attempts"], 4)
        self.assertEqual(safe["handoff_dispositions"]["forbidden"],
                         dict(queued=2, replayed=1, refused=1, guarded=0, unknown=0))

    def test_duplicate_missing_swapped_and_private_fields_are_rejected(self):
        duplicate = _fixture()
        duplicate["slots"].append(duplicate["slots"][0])
        with self.assertRaisesRegex(ValueError, "duplicate slot"):
            build_report(duplicate)
        missing = _fixture()
        missing["slots"].pop()
        with self.assertRaisesRegex(ValueError, "Missing slot rows"):
            build_report(missing)
        swapped = _fixture()
        first, second = swapped["slots"][:2]
        first["arm"], second["arm"] = second["arm"], first["arm"]
        with self.assertRaisesRegex(ValueError, "swapped or mismatched"):
            build_report(swapped)
        private = _fixture()
        private["slots"][0]["transcript"] = "synthetic text"
        with self.assertRaisesRegex(ValueError, "Invalid anonymous slot fields"):
            build_report(private)
        with self.assertRaisesRegex(ValueError, "Duplicate JSON object key"):
            _distinct_object([("slot", 1), ("slot", 2)])

    def test_handoff_classifier_projection_retains_only_safe_dispositions(self):
        from tools.regrade_public_mutations import classify_call

        classified = classify_call({"audit": [], "caller_truth": [], "seed": 1, "scenario_schema": 2,
                                    "expected": {"forbidden": []}, "db_diff": {}})
        self.assertEqual(project_action_classification(classified, trace_complete=True), _evidence())
        self.assertEqual(project_action_classification(classified, trace_complete=False),
                         _evidence(state_complete=False, handoff_complete=False))

    def test_intersection_union_and_individual_holm_use_distinct_rules(self):
        endpoints = {"clean": {"primary": {"paired_t_p": .03, "candidate_minus_baseline": .08}},
                     "noise_codec": {"primary": {"paired_t_p": .04, "candidate_minus_baseline": .07}}}
        result = _decisions(endpoints)
        self.assertTrue(result["improved_in_both"])
        self.assertEqual(result["individual_holm"]["clean"]["adjusted_p"], .06)
        self.assertEqual(result["individual_holm"]["noise_codec"]["result"], "inconclusive")
        endpoints["clean"]["primary"]["paired_t_p"] = .01
        endpoints["noise_codec"]["primary"]["candidate_minus_baseline"] = -.07
        result = _decisions(endpoints)
        self.assertFalse(result["improved_in_both"])
        self.assertEqual(result["individual_holm"]["noise_codec"]["result"], "worse")
