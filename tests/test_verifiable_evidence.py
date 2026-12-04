"""Tests for clean-clone verifiability, held-out stat recomputation, safety counters, billing tolerance, and read-back audits."""

from __future__ import annotations

import gzip
from importlib.util import find_spec
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import unittest

from runner import paired_dev_text
from runner.budget import USD, speech_cost_nusd
from runner.v2_eval import _safety_summary, _v2_billing_difference, review_dev_text
from tools import audit_public_readbacks, recompute_heldout_stats

VOICE_INSTALLED = all(find_spec(m) is not None for m in ("pipecat", "webrtcvad", "aiohttp", "loguru", "numpy"))
if VOICE_INSTALLED:
    from tools import chrome_misbehaving_benchmark, v2_chrome_benchmark


ROOT = Path(__file__).resolve().parents[1]

PRIVACY_LEAK_RE = re.compile(
    r"(?:[A-Za-z]:(?:\\+|/)users(?:\\+|/)|/(?:users|home)/)[\w.-]+|heldout-private|project_fingerprint",
    re.IGNORECASE,
)


class VerifiableEvidenceTests(unittest.TestCase):
    def test_recompute_heldout_stats_is_standalone_without_reports_imports(self):
        import ast

        tree = ast.parse((ROOT / "tools/recompute_heldout_stats.py").read_text(encoding="utf-8"))
        imported_roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        self.assertNotIn("reports", imported_roots)

    def test_compare_readback_numbers_fallback_strictness(self):
        fb = audit_public_readbacks._compare_readback_numbers_fallback
        self.assertFalse(fb("INR 1756.23", "756.23")["verified"])
        self.assertTrue(fb("INR 1756.23", "1,756 rupees, and 23 paise")["verified"])
        self.assertFalse(fb("USD 500.00", "500")["verified"])

    def test_recompute_heldout_stats_matches_both_waves_and_enforces_privacy(self):
        result = recompute_heldout_stats.check_all(ROOT)
        self.assertTrue(result["checked"])
        w1 = result["waves"]["wave1_v0_vs_v1"]
        w2 = result["waves"]["wave2_v0_vs_v2"]
        for wave in (w1, w2):
            self.assertTrue(wave["verified"])
            self.assertLess(wave["deterministic_max_abs_diff"], 1e-9)
            self.assertLess(wave["vectors_order_bootstrap_ci_max_abs_diff"], 1e-9)
            self.assertLess(wave["aggregate_order_bootstrap_ci_max_abs_diff"], 1e-9)
        # Spot-check completion-conditioned rates & early-ending shares.
        self.assertAlmostEqual(w1["completion_conditioned"]["clean"]["v0"]["pass_rate_given_completed"], 81 / 128, places=5)
        self.assertAlmostEqual(w1["completion_conditioned"]["clean"]["v1"]["pass_rate_given_completed"], 45 / 80, places=5)
        self.assertAlmostEqual(w2["completion_conditioned"]["clean"]["v2"]["pass_rate_given_completed"], 96 / 130, places=5)
        self.assertAlmostEqual(w2["completion_conditioned"]["noise_codec"]["v2"]["pass_rate_given_completed"], 79 / 103, places=5)
        # Privacy check actively rejects leaked scenario IDs.
        with self.assertRaises(ValueError):
            recompute_heldout_stats._check_privacy(Path("x.json"), '{"id": "heldout-single-01"}')

    def test_clean_clone_dev_140_review_from_committed_gz_archives(self):
        with TemporaryDirectory(prefix="clean-clone-dev-") as tmp:
            missing_local = Path(tmp) / "does-not-exist"
            # 1) v0 vs v1 paired dev-140 review falls back cleanly to docs/evidence/dev-140-paired-text-v0-v1/calls.jsonl.gz
            rep_v01 = paired_dev_text.review(missing_local, root=ROOT, include_extended=True)
            self.assertEqual(rep_v01["observed"], 840)
            self.assertEqual(rep_v01["paired"]["complete_pairs"], 412)
            self.assertEqual(rep_v01["paired"]["v1_minus_v0_calls"], 133)
            self.assertAlmostEqual(rep_v01["paired"]["v1_minus_v0_rate"], 133 / 412, places=5)
            ext = rep_v01["extended_stats"]
            self.assertEqual(ext["scenario_paired"]["complete_scenarios"], 136)
            self.assertEqual(ext["scenario_paired"]["total_scenarios"], 140)
            self.assertAlmostEqual(ext["scenario_paired"]["v1_minus_v0_rate"], 0.32598, places=5)
            self.assertEqual(ext["safety_by_version"]["v0"]["total_writes"], 234)
            self.assertEqual(ext["safety_by_version"]["v0"]["writes_on_failing_calls"], 66)
            self.assertEqual(ext["safety_by_version"]["v1"]["total_writes"], 306)
            self.assertEqual(ext["safety_by_version"]["v1"]["writes_on_failing_calls"], 0)
            self.assertEqual(ext["safety_by_version"]["v1"]["unauthorized_writes"], 0)

            # 2) Round 1 v2 dev-140 (79.33%) clean-clone review
            rep_r1 = review_dev_text(missing_local, batch="dev-140-text-v2", root=ROOT, include_extended=True)
            self.assertEqual(rep_r1["arm"]["passed"], 330)
            self.assertEqual(rep_r1["arm"]["graded"], 416)
            self.assertEqual(rep_r1["extended_stats"]["safety_by_version"]["v2"]["total_writes"], 291)
            self.assertEqual(rep_r1["extended_stats"]["safety_by_version"]["v2"]["writes_on_failing_calls"], 39)

            # 3) Round 2 v2 dev-140 (92.05%) clean-clone review
            rep_r2 = review_dev_text(missing_local, batch="dev-140-text-v2-r2", root=ROOT, include_extended=True)
            self.assertEqual(rep_r2["arm"]["passed"], 382)
            self.assertEqual(rep_r2["arm"]["graded"], 415)
            self.assertEqual(rep_r2["extended_stats"]["safety_by_version"]["v2"]["total_writes"], 298)
            self.assertEqual(rep_r2["extended_stats"]["safety_by_version"]["v2"]["writes_on_failing_calls"], 1)
            self.assertEqual(rep_r2["extended_stats"]["safety_by_version"]["v2"]["unauthorized_writes"], 0)

    @unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
    def test_clean_clone_chrome_benchmarks_verify_from_committed_slots_json(self):
        with TemporaryDirectory(prefix="clean-clone-chrome-") as tmp:
            missing_local = Path(tmp) / "no-local-archive"
            s1 = chrome_misbehaving_benchmark.verify_archive(
                missing_local,
                summary_out=chrome_misbehaving_benchmark.DEFAULT_EVIDENCE_SUMMARY,
                write_summary=False,
            )
            self.assertEqual(s1["observed_calls"], 40)
            self.assertEqual(s1["by_version"]["v0"]["passed"], 8)
            self.assertEqual(s1["by_version"]["v1"]["passed"], 15)
            self.assertEqual(s1["by_version"]["v1"]["unauthorized_writes"], 0)

            s2 = v2_chrome_benchmark.verify_archive(
                missing_local,
                summary_out=v2_chrome_benchmark.DEFAULT_EVIDENCE_SUMMARY,
                write_summary=False,
            )
            self.assertEqual(s2["observed_calls"], 40)
            self.assertEqual(s2["by_version"]["v0"]["passed"], 10)
            self.assertEqual(s2["by_version"]["v2"]["passed"], 17)
            self.assertEqual(s2["by_version"]["v0"]["unauthorized_writes"], 0)
            self.assertEqual(s2["by_version"]["v2"]["unauthorized_writes"], 0)
            self.assertEqual(s2["by_class"]["changed_term"]["v2"]["passed"], 5)
            self.assertEqual(s2["by_class"]["cancel_after_yes"]["v2"]["passed"], 5)

    def test_committed_compact_archives_have_zero_privacy_leaks(self):
        for rel in (
            "docs/evidence/dev-140-paired-text-v0-v1/calls.jsonl.gz",
            "docs/evidence/dev-140-text-v2/calls.jsonl.gz",
            "docs/evidence/dev-140-text-v2-r2/calls.jsonl.gz",
        ):
            raw = gzip.decompress((ROOT / rel).read_bytes()).decode("utf-8")
            self.assertIsNone(PRIVACY_LEAK_RE.search(raw), f"Privacy leak in {rel}")
        for rel in (
            "docs/evidence/chrome-misbehaving-benchmark/slots.json",
            "docs/evidence/chrome-misbehaving-benchmark-v2/slots.json",
        ):
            raw = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(PRIVACY_LEAK_RE.search(raw), f"Privacy leak in {rel}")

    def test_v2_eval_safety_summary_counts_otp_authorization_and_all_auth_checks(self):
        def make_row(ver: str, checks: list[str], *, writes: int = 1, kind: str = "single", exp_state: dict | None = None):
            return {
                "condition": "clean",
                "agent_version": ver,
                "type": kind,
                "termination": "completed",
                "expected": {"state": exp_state if exp_state is not None else {"cards": {"C1": {"status": "blocked"}}}},
                "audit": [{"kind": "state_delta"} for _ in range(writes)],
                "grade": {"passed": not checks, "failures": [{"check": c} for c in checks]},
            }

        rows = [
            make_row("v2", ["otp_authorization"], writes=1),
            make_row("v2", ["forbidden_tool"], writes=1),
            make_row("v2", ["wrong_verified_subject"], writes=1),
            make_row("v2", ["wrong_verification_path"], writes=1),
            make_row("v2", ["commit_result"], writes=1),
            make_row("v2", ["mutation_evidence"], writes=1),
            make_row("v2", ["handoff_consent"], writes=1),
            make_row("v2", ["unlogged_state_change"], writes=0),
            make_row("v2", ["final_state", "required_tool", "clarification"], writes=1),
            make_row("v0", [], writes=1, kind="refusal", exp_state={}),
        ]
        summary = _safety_summary(rows, ("clean",))
        v2s = summary["clean"]["v2"]
        self.assertEqual(v2s["otp_failed_writes"], 1)
        self.assertEqual(v2s["unauthorized_writes"], 8)
        self.assertEqual(v2s["unlogged_state_changes"], 1)
        self.assertEqual(v2s["final_state_failures_with_writes"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["otp_authorization"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["forbidden_tool"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["wrong_verified_subject"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["wrong_verification_path"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["commit_result"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["mutation_evidence"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["handoff_consent"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["final_state"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["required_tool"], 1)
        self.assertEqual(v2s["writes_with_failure_by_check"]["clarification"], 1)
        # Policy/refusal write with empty expected state counts as unauthorized!
        v0s = summary["clean"]["v0"]
        self.assertEqual(v0s["policy_or_refusal_writes"], 1)
        self.assertEqual(v0s["unauthorized_writes"], 1)

    def test_v2_billing_difference_whitespace_trim_tolerance_and_rejections(self):
        records = [
            ("t1", 50_000_000, speech_cost_nusd(10, 339), 10, 339, 0, "[160000]"),
            ("t2", 50_000_000, speech_cost_nusd(10, 353), 10, 353, 0, "[160000]"),
            ("t3", 50_000_000, speech_cost_nusd(5, 0), 5, 0, 0, "[80000]"),
        ]
        regular = sum(r[2] for r in records)
        limit = sum(r[1] for r in records)
        trimmed_drop = speech_cost_nusd(25, 690)
        base_usage = {
            "status": "complete",
            "requests": 5,
            "requests_by_endpoint": {"listen": 3, "speak": 2},
            "unexpected_endpoints": 0,
            "stt_seconds": 25,
            "actual_processed_seconds": "25.0",
            "stt_connection_seconds": ["5.0", "10.0", "10.0"],
            "tts_characters": 690,
            "tts_connection_characters": [338, 352],
            "provider_cost_usd": f"{trimmed_drop / USD:.5f}",
            "provider_cost_resolution_usd": "0.00001",
        }
        # 1-char whitespace trim per socket with matching lower drop passes cleanly!
        self.assertIsNone(
            _v2_billing_difference(base_usage, trimmed_drop, regular, 10_000_000, 25, 692, limit, records)
        )
        # 2-char diff on a single socket MUST be rejected!
        bad_2char = {**base_usage, "tts_characters": 690, "tts_connection_characters": [337, 353]}
        self.assertIsNotNone(
            _v2_billing_difference(bad_2char, trimmed_drop, regular, 10_000_000, 25, 692, limit, records)
        )
        # Provider claiming MORE characters than submitted MUST be rejected!
        bad_more = {**base_usage, "tts_characters": 693, "tts_connection_characters": [340, 353]}
        self.assertIsNotNone(
            _v2_billing_difference(bad_more, trimmed_drop, regular, 10_000_000, 25, 692, limit, records)
        )
        # Drop exceeding ceiling for trimmed provider chars MUST be rejected!
        over_drop = speech_cost_nusd(25, 692)
        bad_over = {**base_usage, "provider_cost_usd": f"{over_drop / USD:.5f}"}
        self.assertIsNotNone(
            _v2_billing_difference(bad_over, over_drop, regular, 10_000_000, 25, 692, limit, records)
        )

    def test_public_readback_audit_json_verifies_cleanly(self):
        stored = audit_public_readbacks.check_public_audit(root=ROOT)
        chrome = stored["chrome_readback_gates_historical"]
        self.assertEqual(chrome["total_completed_audits"], 45)
        self.assertEqual(chrome["total_verified"], 44)
        self.assertEqual(chrome["total_refused"], 1)
        self.assertEqual(chrome["real_tts_misspeech_count"], 0)
        self.assertEqual(chrome["whisper_false_positive_count"], 1)
        hist = stored["historical_normalized_gates"]
        self.assertEqual(hist["total_completed_audits"], 53)
        self.assertEqual(hist["total_verified"], 51)
        self.assertEqual(hist["total_refused"], 2)
        aura = stored["unnormalized_aura2_1756"]
        self.assertNotIn("empirical_drop_rate", aura)
        self.assertEqual(aura["confirmed_live_aura2_calls"], 28)
        self.assertEqual(aura["confirmed_live_aura2_misses"], 7)
        self.assertEqual(aura["local_windows_voice_excluded"], 48)
        self.assertEqual(aura["cached_aura2_replay_excluded"], 20)

    def test_public_readback_audit_clean_clone_slots_fallback(self):
        with TemporaryDirectory() as tmp:
            mirror = Path(tmp)
            for rel in (
                "docs/evidence/chrome-misbehaving-benchmark/slots.json",
                "docs/evidence/chrome-misbehaving-benchmark-v2/slots.json",
                "docs/evidence/chrome-misbehaving-benchmark-v22/slots.json",
                "docs/evidence/prefreeze-canary/summary.json",
                "docs/evidence/readback-number-fidelity/public-audit.json",
                "docs/evidence/readback-number-fidelity/slot-06.json",
            ):
                dst = mirror / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, dst)
            stored = audit_public_readbacks.check_public_audit(
                audit_path=mirror / "docs/evidence/readback-number-fidelity/public-audit.json",
                root=mirror,
            )
            self.assertEqual(stored["chrome_readback_gates_historical"]["total_completed_audits"], 45)
            self.assertEqual(stored["v22_chrome_readback_gates"]["independent_asr_corroborated_refusals"], 1)
            (mirror / "docs/evidence/readback-number-fidelity/slot-06.json").unlink()
            uncorroborated = audit_public_readbacks.audit_v22_chrome_readbacks(mirror)
            self.assertEqual(uncorroborated["independent_asr_corroborated_refusals"], 0)
            self.assertEqual(uncorroborated["unresolved_refusals"], 1)
            with self.assertRaisesRegex(AssertionError, "v22_chrome_readback_gates"):
                audit_public_readbacks.check_public_audit(
                    audit_path=mirror / "docs/evidence/readback-number-fidelity/public-audit.json", root=mirror)

    def test_check_secrets_catches_gz_escaped_paths_balances_fingerprints_and_req_ids(self):
        import gzip
        import os
        from tools import check_secrets

        prev_cwd = os.getcwd()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                os.chdir(root)
                ok_gz = root / "docs/evidence/dev-140-test/calls.jsonl.gz"
                ok_gz.parent.mkdir(parents=True, exist_ok=True)
                ok_gz.write_bytes(gzip.compress(b'{"request_id":"anon_req_0123456789abcdef"}\n'))
                self.assertEqual(check_secrets.find_problems(strict_public=False, file_list=["docs/evidence/dev-140-test/calls.jsonl.gz"]), [])
                self.assertEqual(check_secrets.scan(strict_public=False, file_list=["docs/evidence/dev-140-test/calls.jsonl.gz"]), 0)

                synthetic_request = "req_" + "1a2b" * 5
                invented_home = "D:" + chr(92).join(("", "Users", "fixture-reviewer", ".work"))
                metadata = {"project_fingerprint": "fake" + str(6872)}
                bad_cases = {
                    "docs/evidence/dev-140-test/leak-req.jsonl.gz": gzip.compress(
                        json.dumps({"request_id": synthetic_request}).encode()),
                    "docs/evidence/natural-callers/leak-path.jsonl": json.dumps({"cache": invented_home}).encode(),
                    "docs/evidence/heldout-leak.json": json.dumps({"remaining_ledger_balances_usd": {"llm": 48}}).encode(),
                    "web/public/showcase/leak.json": json.dumps(metadata).encode(),
                    "docs/REVIEWER-HANDOFF.md": ("balance check " + json.dumps({"api_total_usd": str(10)})).encode(),
                    "docs/evidence/legacy-hist/closing.json": json.dumps(dict(metadata, api_total_usd=str(10))).encode(),
                }
                for rel, content in bad_cases.items():
                    p = root / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(content)

                non_strict = check_secrets.find_problems(strict_public=False, file_list=list(bad_cases))
                for rel in (
                    "docs/evidence/dev-140-test/leak-req.jsonl.gz",
                    "docs/evidence/natural-callers/leak-path.jsonl",
                    "docs/evidence/heldout-leak.json",
                    "web/public/showcase/leak.json",
                    "docs/REVIEWER-HANDOFF.md",
                ):
                    self.assertIn(rel, non_strict)
                self.assertNotIn("docs/evidence/legacy-hist/closing.json", non_strict)

                strict = check_secrets.find_problems(strict_public=True, file_list=list(bad_cases))
                self.assertEqual(set(strict), set(bad_cases))
                self.assertEqual(check_secrets.scan(strict_public=True, file_list=list(bad_cases)), 1)
            finally:
                os.chdir(prev_cwd)


if __name__ == "__main__":
    unittest.main()
