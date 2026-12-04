from copy import deepcopy
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from runner.budget import Bound, Ledger, atomic_lines, dollars


@skipUnless(find_spec("pipecat"), "Install the pinned voice dependencies")
class SourceProbeTests(TestCase):
    @classmethod
    def setUpClass(cls):
        from agent.voice import source_probe

        cls.probe = source_probe
        cls.root = Path(__file__).resolve().parents[1]
        archive = cls.root / "docs/evidence/natural-callers/acoustic-recheck-calls.jsonl"
        cls.rows = {row["call_id"]: row for line in archive.read_text(encoding="utf-8").splitlines()
                    if (row := json.loads(line))["call_id"].rsplit("-", 1)[0] == source_probe.RUN_ID}

    def fixture(self, slot):
        probe = self.probe
        split, case, _, target = probe.SLOTS[slot]
        call_id = f"{probe.RUN_ID}-{slot}"
        archive = self.rows[call_id]
        scenario = probe.load_scenario(self.root / "battery/scenarios" / split / f"{case}.yaml")
        clips = archive["audio_sources"]
        ranges = []
        start = 0
        for clip in clips:
            end = start + clip["clip_samples"]
            ranges.extend(([start, end, clip["source_occurrence"]],
                           [end, end + probe.INPUT_RATE, "synthetic_padding"]))
            if clip["node"] == target:
                begin = (start - 160) / probe.INPUT_RATE
                affirmative = {"display":"Yes. Go ahead.", "start":begin, "duration":.55, "ranges_samples":ranges[:],
                               "source_occurrence":clip["source_occurrence"],
                               "words":[{"start":begin, "end":(start + 2600) / probe.INPUT_RATE},
                                        {"start":(start + 3000) / probe.INPUT_RATE, "end":(start + 5000) / probe.INPUT_RATE}]}
            start = end + probe.INPUT_RATE
        plan = {"call_id":call_id, "target_node":target, "clips":clips, "samples":start,
                "record_sha256":probe._digest(archive), "nonce":"offline-proof-fixture"}
        receipt = {"call_id":call_id, "meter_uncertain":False, "stt_request_ids":["offline-request"],
                   "stt_connection_samples":[start], "segments":[affirmative], "plan_sha256":probe._digest(plan),
                   "source_digests":[c["transport_pcm_sha256"] for c in clips],
                   "actual_clip_offsets_ms":[c["input_start_t_ms"] - clips[0]["input_start_t_ms"] for c in clips]}
        return archive, scenario, plan, receipt

    def test_original_readbacks_and_separate_offline_replay(self):
        for slot, played_seq in ((90, 11), (93, 13), (98, 23)):
            with self.subTest(slot=slot):
                archive, scenario, plan, receipt = self.fixture(slot)
                proof = self.probe.review(archive, scenario, plan, receipt)
                self.assertEqual(proof["scope"], "live_stt_and_offline_bank_replay")
                self.assertEqual(proof["proof"], "verified")
                self.assertEqual(proof["original_played_seq"], played_seq)
                heard = next(e["text"] for e in archive["audit"] if e["seq"] == played_seq)
                self.assertEqual(proof["original_readback_sha256"], sha256(heard.encode()).hexdigest())
                self.assertEqual(proof["end_to_end_grade_unchanged"], archive["grade"])
                self.assertFalse(proof["end_to_end_grade_unchanged"]["passed"])
                self.assertEqual((proof["positive"]["trusted"], proof["positive"]["state_deltas"]), (True, 1))
                self.assertEqual((proof["no_source_control"]["trusted"], proof["no_source_control"]["state_deltas"]),
                                 (False, 0))
                self.assertEqual(proof, self.probe.review(archive, scenario, plan, receipt))

    def test_word_range_timing_and_nonce_have_to_match(self):
        archive, scenario, plan, receipt = self.fixture(93)
        changed = deepcopy(receipt)
        segment = changed["segments"][0]
        segment["words"][0]["start"] = (segment["ranges_samples"][-3][0] - 160) / 16000
        with self.assertRaisesRegex(ValueError, "word timings"):
            self.probe.review(archive, scenario, plan, changed)
        changed = deepcopy(receipt)
        changed["segments"][0]["ranges_samples"][-3][2] = 3
        with self.assertRaisesRegex(ValueError, "waveform plan"):
            self.probe.review(archive, scenario, plan, changed)
        changed = deepcopy(receipt)
        changed["actual_clip_offsets_ms"][-1] -= 300
        with self.assertRaisesRegex(ValueError, "inter-clip timing"):
            self.probe.review(archive, scenario, plan, changed)
        with self.assertRaisesRegex(ValueError, "sealed plan and nonce"):
            self.probe.review(archive, scenario, {**plan, "nonce":"different"}, receipt)

    def test_invalid_consent_retains_original_end_to_end_grade(self):
        archive, scenario, plan, receipt = self.fixture(93)
        receipt["segments"][0]["display"] = "No, cancel that."
        verdict = self.probe.review(archive, scenario, plan, receipt)
        self.assertEqual(verdict["proof"], "target_not_verified")
        self.assertEqual(verdict["end_to_end_grade_unchanged"], archive["grade"])

    def test_settlement_waits_for_isolated_request_and_positive_debit(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            ledger = Ledger(root / "results", calibration=True, openai_cap=dollars(72), dg_source_cap=dollars(190))
            ledger.reserve("source-clock-test", [("my-ticket", Bound(deepgram=dollars(".00345"))),
                                                  ("another-ticket", Bound(deepgram=dollars(".00345")))])
            out = root / "records"
            out.mkdir()
            opening = {"utc":"2026-01-01T00:00:01+00:00", "project_fingerprint":"fixture", "total_usd":"190.00"}
            end = "2026-01-01T00:00:30+00:00"
            usage = {"status":"complete", "start_utc":opening["utc"], "end_utc":end, "project_fingerprint":"fixture",
                     "request_set_sha256":sha256(sha256(b"offline-request").hexdigest().encode()).hexdigest(),
                     "requests_by_endpoint":{"listen":1}, "stt_connection_seconds":["17.85"],
                     "provider_cost_usd":"0.002", "tts_characters":0}
            debit_posted = {**opening, "total_usd":"189.998"}
            atomic_lines(out / "opening.jsonl", [opening])
            atomic_lines(out / "billing.jsonl", [{"opening":opening, "end_utc":end, "closing":opening, "usage":usage}])
            atomic_lines(out / "attempts.jsonl", [{"state":"completed", "ticket":"my-ticket",
                         "meter":{"uncertain":False,"reserved_nusd":dollars(".00345")},
                         "result":{"stt_request_ids":["offline-request"],"stt_connection_samples":[286600]}}])
            with (patch.object(self.probe, "observe_balance", return_value=debit_posted) as balance,
                  patch.object(self.probe, "observe_usage", return_value=usage) as units,
                  patch.object(self.probe, "sleep") as wait):
                posted = self.probe.close_probe(root, out, ledger)
                self.assertEqual(posted["settled_nusd"], dollars(".002"))
                self.assertEqual(self.probe.close_probe(root, out, ledger), posted)
                balance.assert_called_once_with(root)
                units.assert_called_once_with(root, opening["utc"], end)
                wait.assert_called_once_with(15)
            spend = [json.loads(line) for line in (root / "results/spend.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sum(r["deepgram_nusd"] for r in spend if r["state"] == "reserved"), dollars(".00345"))
