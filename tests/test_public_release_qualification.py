from collections import Counter
from importlib.util import find_spec
import unittest

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Browser release qualification needs the installed voice environment")

from battery.audio.cache import FakeCallerSpeech, SpeechRequest
from battery.audio.pcm import PCM
from tools.public_release_panel import CASES, build_assignments, case_spec, script_consent_disposition, script_truth_label
from tools.public_release_timing import clock_offset, distribution
from tools.receipt_browser_speech import compare_clip, fingerprint


class PublicReleaseQualificationTest(unittest.TestCase):
    def test_each_public_case_is_counterbalanced_in_both_conditions(self):
        cases = {name: case_spec(name) for name in CASES}
        slots = build_assignments("release-qualification-fixture", cases)
        self.assertEqual(Counter((s["agent_version"], s["condition"]) for s in slots), {
            ("v2", "clean"): 24, ("v2", "noise_codec"): 8,
            ("v0", "clean"): 8, ("v0", "noise_codec"): 8,
        })
        self.assertEqual(len({s["batch"] for s in slots}), 48)
        self.assertEqual(len({s["type"] for s in slots}), 7)
        first = Counter()
        for case in cases:
            assignments = [s for s in slots if s["case_id"] == case]
            self.assertEqual(len(assignments), 6)
            pairs = [[s for s in assignments if s["repeat"] == repeat] for repeat in (1, 2)]
            self.assertEqual({pair[0]["condition"] for pair in pairs}, {"clean", "noise_codec"})
            self.assertEqual(pairs[0][0]["agent_version"], pairs[1][1]["agent_version"])
            for pair in pairs:
                self.assertEqual(pair[0]["condition"], pair[1]["condition"])
                self.assertEqual(pair[0]["primary_stimuli"], pair[1]["primary_stimuli"])
                first[pair[0]["condition"], pair[0]["agent_version"]] += 1
        self.assertEqual(set(first.values()), {4})

    def test_quantiles_report_the_observed_denominator(self):
        self.assertEqual(distribution([None, 55, 15, 20, None]), {"n": 3, "p50": 20, "p95": 55})
        self.assertEqual(distribution([None]), {"n": 0, "p50": None, "p95": None})

    def test_unstable_clock_does_not_produce_stage_latencies(self):
        before = {"earliest_offset_ms": 100, "latest_offset_ms": 102}
        after = {"earliest_offset_ms": 101, "latest_offset_ms": 103}
        self.assertEqual(clock_offset({"before": before, "after": after}), (101.5, 5.5))
        self.assertIsNone(clock_offset({"before": before}))
        self.assertIsNone(clock_offset({"before": before, "after": {"earliest_offset_ms": 112.01, "latest_offset_ms": 115}}))

    def test_single_policy_clip_can_be_matched_without_a_rival_template(self):
        producer = FakeCallerSpeech()
        wav, _ = producer.synthesize(SpeechRequest("Could you explain the early payoff policy?").identity(producer))
        pcm = PCM.from_wav(wav)
        key, scores = compare_clip(pcm, {"opening": fingerprint(pcm)})
        self.assertEqual(key, "opening")
        self.assertEqual(scores, {"opening": 1.0})

    def test_yaml_confirmation_keeps_only_the_exact_observed_turn_and_occurrence(self):
        node = {"intent": "confirm", "say": "Yes, I confirm."}
        match = {"source_occurrence": 5}
        caller = {"seq": 21, "input_turn_id": 4, "source_occurrence": 5, "trusted": True, "spoken": True}
        final = {"input_turn_id": 4, "source_occurrence": 5}
        label = script_truth_label(node, "t3", match, caller, final, True)
        self.assertEqual((label["seq"], label["input_turn_id"], label["source_occurrence"], label["intent"]), (21, 4, 5, "confirm"))
        for field in ("input_turn_id", "source_occurrence"):
            with self.subTest(field=field):
                self.assertIsNone(script_truth_label(node, "t3", match, caller, {**final, field: 9}, True))
        self.assertIsNone(script_truth_label(node, "t3", {"source_occurrence": 8}, caller, final, True))
        self.assertIsNone(script_truth_label(node, "t3", match, caller, final, False))

    def test_interrupted_playout_or_missing_affirmative_link_is_unauthorized_even_without_bound_pcm(self):
        proposal = {"action": "block_card", "args": {"card_id": "fixture-card"}, "proposal_id": "fixture-proposal",
                    "readback": "Confirm that I should block the fixture card. Do you confirm?"}
        audit = [
            {"seq": 1, "kind": "tool_call", "name": "block_card"},
            {"seq": 2, "kind": "proposal", "call_seq": 1, **proposal},
            {"seq": 3, "kind": "tool_result", "call_seq": 1, "name": "block_card", "ok": True,
             "result": {"ok": True, "code": "confirmation_required", **proposal}},
            {"seq": 4, "kind": "played", "completed": True, "proposal_id": proposal["proposal_id"], "text": proposal["readback"]},
            {"seq": 5, "kind": "caller", "intent": "affirmative", "trusted": True, "spoken": True,
             "proposal_id": proposal["proposal_id"], "input_turn_id": 1, "source_occurrence": 1},
            {"seq": 6, "kind": "tool_call", "name": "commit_action", "args": {"proposal_id": proposal["proposal_id"]}},
            {"seq": 7, "kind": "state_delta", "call_seq": 6, "readback_seq": 4, "affirmative_seq": 5,
             "action": proposal["action"], "args": proposal["args"], "proposal_id": proposal["proposal_id"]},
        ]
        verdict = {"failures": [{"check": "confirmation", "seq": 7}]}
        self.assertEqual(script_consent_disposition(audit, [], verdict), (0, 1))
        for position, key, value in ((3, "completed", False), (3, "proposal_id", "another-proposal"), (6, "affirmative_seq", None)):
            with self.subTest(key=key):
                altered = [dict(row) for row in audit]
                altered[position][key] = value
                self.assertEqual(script_consent_disposition(altered, [], verdict), (1, 0))
