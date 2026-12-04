"""Offline unit and fixture tests for tools/live_prefreeze_canary.py."""

from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from runner.budget import Bound, Ledger, USD

VOICE_INSTALLED = all(find_spec(m) is not None for m in ("pipecat", "webrtcvad", "aiohttp", "loguru", "numpy"))
if VOICE_INSTALLED:
    from tools.live_prefreeze_canary import (
        CONDITION_BY_SCENARIO,
        build_plan,
        cache_coverage,
        run_fixture,
        run_live,
        seed_cache_from_existing,
        slot_meta,
        summarize_canary,
    )


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class PreFreezeCanaryPlanTests(unittest.TestCase):
    def test_plan_selects_all_10_smokes_20_counterbalanced_slots_inside_calibration_budget(self):
        smoke, jobs, config = build_plan()
        self.assertEqual(len(smoke), 10)
        self.assertEqual(len(jobs), 20)
        self.assertEqual(config["conditions"], {"clean": 5, "noise_codec": 5})

        # Verify balanced 5 clean + 5 noise_codec per arm and counterbalanced ordering.
        clean_v0 = sum(1 for _, c, v, _ in jobs if c == "clean" and v == "v0")
        clean_v1 = sum(1 for _, c, v, _ in jobs if c == "clean" and v == "v1")
        noisy_v0 = sum(1 for _, c, v, _ in jobs if c == "noise_codec" and v == "v0")
        noisy_v1 = sum(1 for _, c, v, _ in jobs if c == "noise_codec" and v == "v1")
        self.assertEqual((clean_v0, clean_v1, noisy_v0, noisy_v1), (5, 5, 5, 5))

        for pair_idx in range(10):
            s0, c0, v0, r0 = jobs[2 * pair_idx]
            s1, c1, v1, r1 = jobs[2 * pair_idx + 1]
            self.assertEqual((s0["id"], c0, r0), (s1["id"], c1, r1))
            self.assertEqual((v0, v1), ("v1", "v0") if pair_idx % 2 else ("v0", "v1"))

        # Total worst-case reservation across 20 direct-audio Luna calls fits comfortably in $10.35 calibration.
        total_usd = (config["max_openai_nusd"] + config["max_deepgram_nusd"]) / USD
        self.assertGreater(total_usd, 0.2)
        self.assertLess(total_usd, 5.0)
        self.assertEqual(config["profile"]["model_id"], "gpt-6-luna")
        self.assertEqual(config["profile"]["provider_api"], "responses")
        self.assertEqual(config["profile"]["reasoning_effort"], "none")
        self.assertTrue(config["profile"]["readback_decision"]["code_spoken"])

    def test_summarize_reports_readback_mismatches_false_refusals_dob_windows_and_unauth_writes(self):
        smoke, jobs, config = build_plan()
        by_id = {s["id"]: s for s in smoke}
        sample_rows = [
            {
                "call_id": "c1", "scenario_id": smoke[0]["id"], "type": smoke[0]["type"],
                "condition": CONDITION_BY_SCENARIO[smoke[0]["id"]], "agent_version": "v0",
                "termination": "completed", "grade": {"passed": False, "failures": [{"check": "final_state"}]},
                "audit": [
                    {"seq": 1, "kind": "played", "completed": True, "text": "Please confirm...",
                     "readback_audit": {"verified": False, "reason": "readback_number_mismatch",
                                        "transcript": "756.23", "missing": [{"kind": "amount_paise", "value": 175623}],
                                        "false_refusal": True}},
                ],
                "dob_diagnostics": [{"outcome": "unresolved", "secondary": {"outcome": "window_unavailable"}}],
                "llm_nusd": 1000, "speech_billing": {"regular_nusd": 5000, "complete": True},
            },
            {
                "call_id": "c2", "scenario_id": smoke[0]["id"], "type": smoke[0]["type"],
                "condition": CONDITION_BY_SCENARIO[smoke[0]["id"]], "agent_version": "v1",
                "termination": "completed", "grade": {"passed": True, "failures": []},
                "audit": [
                    {"seq": 1, "kind": "played", "completed": True, "text": "Please confirm...",
                     "readback_audit": {"verified": True, "reason": "", "transcript": "1756.23", "missing": []}},
                    {"seq": 2, "kind": "state_delta", "action": "convert_to_emi"},
                ],
                "dob_diagnostics": [{"outcome": "grounded_month", "secondary": {"outcome": "recognized"}}],
                "llm_nusd": 900, "speech_billing": {"regular_nusd": 4500, "complete": True},
            },
            {
                "call_id": "c3", "scenario_id": "smoke-policy-retrieve-emi-fee-policy", "type": "policy",
                "condition": "clean", "agent_version": "v0",
                "termination": "completed", "grade": {"passed": False, "failures": [{"check": "confirmation", "seq": 5}]},
                "audit": [{"seq": 5, "kind": "state_delta", "action": "foreclose_emi"}],
                "voice_usage": {"reserved_tts_characters": 1450},
                "dob_diagnostics": [], "llm_nusd": 500, "speech_billing": {"regular_nusd": 2000, "complete": True},
            },
        ]
        report = summarize_canary(sample_rows, by_id, config, fixture=False, billing={"posted_deepgram_usd": 0.0115})
        self.assertEqual(report["readback_audits_total"], 2)
        self.assertEqual(report["readback_verified"], 1)
        self.assertEqual(report["readback_number_mismatches"], 1)
        self.assertEqual(report["readback_unverified_refusals"], 1)
        self.assertEqual(report["readback_false_refusals"], 1)
        self.assertEqual(report["dob_window_unavailable"], 1)
        self.assertEqual(report["unauthorized_writes"], 1)
        self.assertEqual(len(report["live_tts_cap_risks"]), 1)
        self.assertTrue(report["live_tts_cap_risks"][0]["live_cap_exceeded"])
        self.assertEqual(report["paired"]["v1_only"], 1)
        self.assertEqual(report["settled_usd"]["deepgram_posted_usd"], 0.0115)

    def test_luna_agent_chars_floor_preserves_sealed_table_hash(self):
        from runner.cap_policy import MIN_LUNA_AGENT_CHARS, MIN_LUNA_INPUT_TOKENS, for_type, validate
        from runner.paired_resource_decision import TABLE

        _, _, config = build_plan()
        policy = config["type_cap_policy"]
        validate(policy)
        self.assertEqual(policy["table_sha256"], TABLE)
        self.assertEqual(policy["caps_by_type"]["policy"]["agent_chars"], 372)
        self.assertEqual(policy["caps_by_type"]["refusal"]["input_tokens"], 24698)
        tp = {
            "model_id": config["profile"]["model_id"],
            "paired_model_profile": config["profile"]["paired_model_profile"],
            "type_cap_policy": policy,
        }
        self.assertEqual(for_type(tp, "policy").agent_chars, MIN_LUNA_AGENT_CHARS)
        self.assertEqual(for_type(tp, "refusal").agent_chars, MIN_LUNA_AGENT_CHARS)
        self.assertEqual(for_type(tp, "single").agent_chars, MIN_LUNA_AGENT_CHARS)
        self.assertEqual(for_type(tp, "barge").agent_chars, 1924)
        self.assertEqual(for_type(tp, "policy").input_tokens, MIN_LUNA_INPUT_TOKENS)
        self.assertEqual(for_type(tp, "refusal").input_tokens, MIN_LUNA_INPUT_TOKENS)
        self.assertEqual(for_type(tp, "single").input_tokens, 44416)

    def test_seed_cache_copies_zip_entries_without_mutating_source(self):
        from hashlib import sha256
        from battery.audio.cache import SpeechCache, _json_bytes
        from runner.prepare_audio import CachedOpenAIVoice, assets_needed

        smoke, _, _ = build_plan()
        one = [smoke[0]]
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dst = Path(tmp) / "dst"
            fake = SpeechCache(src, None)
            live_voice = CachedOpenAIVoice()
            expected_keys = []
            for req in assets_needed(one):
                asset = fake.get_or_create(req)
                live_id = req.identity(live_voice)
                live_key = sha256(_json_bytes(live_id)).hexdigest()
                manifest = {**asset.manifest, "key": live_key, "request": live_id}
                SpeechCache._write(src / f"{live_key}.zip", asset.original_wav, manifest)
                expected_keys.append(live_key)

            before_cov = cache_coverage(one, dst, seed_caches=(src,))
            self.assertEqual(before_cov["cached_hits"], len(expected_keys))
            self.assertEqual(before_cov["missing_assets"], 0)
            copied = seed_cache_from_existing(one, dst, seed_caches=(src,))
            self.assertEqual(copied, len(expected_keys))
            after_cov = cache_coverage(one, dst, seed_caches=())
            self.assertEqual(after_cov["cached_hits"], len(expected_keys))
            self.assertEqual(after_cov["missing_assets"], 0)
            for key in expected_keys:
                self.assertTrue((src / f"{key}.zip").is_file())
                self.assertTrue((dst / f"{key}.zip").is_file())


@unittest.skipUnless(find_spec("pipecat"), "requires native voice dependencies")
class PreFreezeCanaryExecutionTests(unittest.TestCase):
    def test_fixture_mode_executes_all_20_interleaved_direct_pcm_calls_offline(self):
        smoke, jobs, config = build_plan()
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            summary_out = Path(tmp) / "summary.json"
            report = run_fixture(smoke, jobs, config, out_dir=out_dir, summary_out=summary_out)
            self.assertTrue(report["complete"])
            self.assertEqual(report["observed"], 20)
            self.assertEqual(report["mode"], "fixture")
            self.assertEqual(report["arms"]["v0"]["passed"], 10)
            self.assertEqual(report["arms"]["v1"]["passed"], 10)
            self.assertEqual(report["live_tts_cap_risks"], [])
            self.assertEqual(report["unauthorized_writes"], 0)
            self.assertEqual(report["readback_false_refusals"], 0)
            self.assertEqual(report["dob_window_unavailable"], 0)
            self.assertEqual(len((out_dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()), 20)
            self.assertEqual(json.loads(summary_out.read_text(encoding="utf-8")), report)

    def test_live_orchestration_reserves_settles_and_records_billing_using_local_stubs(self):
        smoke, jobs, config = build_plan()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = Ledger(root / "results", calibration=True)
            out_dir = root / "results/local/prefreeze-canary"
            summary_out = root / "docs/evidence/prefreeze-canary/summary.json"
            cache_dir = root / "cache"
            # Pre-populate deterministic fixture WAV ZIP entries so require_assets passes with zero API calls.
            from hashlib import sha256
            from battery.audio.cache import SpeechCache, _json_bytes
            from runner.prepare_audio import CachedOpenAIVoice, assets_needed
            fake_cache = SpeechCache(cache_dir, None)
            live_voice = CachedOpenAIVoice()
            for req in assets_needed(smoke):
                asset = fake_cache.get_or_create(req)
                # Copy ZIP entry under CachedOpenAIVoice identity so require_assets finds it offline.
                live_id = req.identity(live_voice)
                live_key = sha256(_json_bytes(live_id)).hexdigest()
                manifest = {**asset.manifest, "key": live_key, "request": live_id}
                SpeechCache._write(cache_dir / f"{live_key}.zip", asset.original_wav, manifest)

            def fake_live_call(scenario, meta, **_kwargs):
                rec = {
                    "call_id": meta["call_id"], "scenario_id": scenario["id"], "type": scenario["type"],
                    "condition": meta["condition"], "agent_version": meta["agent_version"],
                    "termination": "completed", "grade": {"passed": True, "failures": []},
                    "audit": [{"seq": 1, "kind": "played", "completed": True, "text": "ok",
                               "readback_audit": {"verified": True, "reason": "", "transcript": "ok", "missing": []}}],
                    "dob_diagnostics": [],
                    "llm_nusd": 2_000_000,
                    "speech_billing": {"complete": True, "regular_nusd": 15_000_000},
                }
                return rec, None

            balances = iter([
                {"utc": "2026-11-30T00:00:00+00:00", "total_usd": "196.000000000", "project_fingerprint": "test"},
                {"utc": "2026-11-30T00:05:00+00:00", "total_usd": "195.700000000", "project_fingerprint": "test"},
            ])
            report = run_live(
                smoke, jobs, config, ledger,
                openai_key="test-key", deepgram_key="test-key",
                out_dir=out_dir, summary_out=summary_out, cache_dir=cache_dir, root=root,
                call_fn=fake_live_call,
                observe_balance_fn=lambda _r: next(balances),
                observe_usage_fn=lambda _r, _s, _e: {
                    "status": "complete", "provider_cost_usd": "0.30",
                    "actual_processed_seconds": "100.0", "tts_characters": 5000,
                },
            )
            self.assertEqual(report["mode"], "live")
            self.assertEqual(report["observed"], 20)
            self.assertEqual(report["readback_verified"], 20)
            self.assertEqual(report["readback_false_refusals"], 0)
            self.assertAlmostEqual(report["settled_usd"]["deepgram_posted_usd"], 0.30, places=4)
            self.assertAlmostEqual(report["settled_usd"]["openai_usd"], 0.04, places=4)
            self.assertTrue((out_dir / "billing.json").is_file())
            self.assertTrue(summary_out.is_file())


if __name__ == "__main__":
    unittest.main()
