"""Offline fixture and invariant tests for runner/v2_eval.py and tools/v2_chrome_benchmark.py."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import json
from pathlib import Path
import shutil
import unittest

from agent.model import ModelReply
from runner.budget import Bound, Ledger, USD, attempt_ticket, speech_cost_nusd
from runner.paired_frozen import committed_profile
from runner.paired_profile import ROOT
from runner.paired_qualification import frozen_profile
from runner.waves import json_text

VOICE_INSTALLED = all(find_spec(m) is not None for m in ("pipecat", "webrtcvad", "aiohttp", "loguru", "numpy"))

if VOICE_INSTALLED:
    from runner.v2_eval import (
        assert_aggregate_privacy,
        close_v2_wave,
        dev_text_plan,
        main as v2_eval_main,
        review_dev_text,
        run_dev_text_fixture,
        run_heldout_fixture,
        run_smoke,
    )
    from tools.chrome_misbehaving_benchmark import CLASSES, MisbehavingFixtureModel
    from tools.v2_chrome_benchmark import (
        _run_fixture_cohort,
        benchmark_plan,
        run_fixture_slot,
        verify_archive,
    )
else:
    MisbehavingFixtureModel = object


class _ParaphrasingCommitModel(MisbehavingFixtureModel):
    """If asked for post-commit prose, intentionally paraphrases instead of speaking the bank receipt."""

    def complete(self, messages, tools, *, on_token=None, **_limits) -> ModelReply:
        user_idx = max(i for i, m in enumerate(messages) if m.get("role") == "user")
        for msg in reversed(messages[user_idx + 1:]):
            if msg.get("role") == "tool":
                payload = json.loads(msg["content"])
                if payload.get("code") == "committed":
                    paraphrase = "All set, your Skyloom Appliances purchase is now on 12-month EMI."
                    if on_token:
                        on_token(paraphrase)
                    return self._next_reply(text=paraphrase)
        return super().complete(messages, tools, on_token=on_token, **_limits)


class _FakeDeepgramReader:
    def __init__(self, closing_usd: str, usage_payload: dict):
        self._closing_usd = closing_usd
        self._usage = usage_payload

    def observe_balance(self, _root):
        return {
            "utc": self._usage["utc"],
            "project_fingerprint": self._usage["project_fingerprint"],
            "total_usd": self._closing_usd,
            "precision_usd": "0.01",
            "balance_resolution_usd": "0.00000001",
        }

    def observe_usage(self, _root, start_utc, end_utc):
        return {**self._usage, "start_utc": start_utc, "end_utc": end_utc}


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class V2EvalTests(unittest.TestCase):
    def test_frozen_profile_and_shared_runtime_sha256_intact(self):
        profile = frozen_profile(ROOT)
        committed = committed_profile(ROOT)
        self.assertEqual(profile, committed)
        self.assertEqual(
            profile["shared_runtime_sha256"],
            "b1bf0b533d5196d5e21990c524167c351c4a1797f528ee4c8b559e0f3d10ccf0",
        )

    def test_smoke_fixture_text_and_audio(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="test-v2-smoke-") as tmp:
            tmp_path = Path(tmp)
            text_out = tmp_path / "smoke-text"
            report = run_smoke(live=False, version="v2", condition="text", out_dir=text_out)
            self.assertEqual(report["observed"], 10)
            self.assertEqual(report["graded"], 10)
            self.assertEqual(report["passed"], 10)
            self.assertTrue((text_out / "calls.jsonl").is_file())
            self.assertTrue((text_out / "summary.json").is_file())

            audio_out = tmp_path / "smoke-audio"
            audio_report = run_smoke(live=False, version="v2", condition="clean", limit=2, out_dir=audio_out)
            self.assertEqual(audio_report["observed"], 2)
            self.assertEqual(audio_report["graded"], 2)
            self.assertEqual(audio_report["passed"], 2)

            rc = v2_eval_main(["smoke", "--fixture", "--limit", "2"])
            self.assertEqual(rc, 0)

    def test_dev_text_fixture_summary_and_review(self):
        import tempfile

        jobs, config = dev_text_plan(batch="dev-140-text-v2-test", repeats=3)
        self.assertEqual(config["scenarios"], 140)
        self.assertEqual(len(jobs), 420)
        self.assertEqual(config["repeats_per_arm"], 3)

        with tempfile.TemporaryDirectory(prefix="test-v2-dev-text-") as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "run"
            summary_out = tmp_path / "summary.json"
            report = run_dev_text_fixture(jobs, config, limit=6, out=out_dir, summary_out=summary_out)
            self.assertEqual(report["observed"], 6)
            self.assertEqual(report["arm"]["graded"], 6)
            self.assertGreaterEqual(report["arm"]["passed"], 5)
            self.assertIn("comparison_vs_v0_v1", report)
            self.assertIsNotNone(report["comparison_vs_v0_v1"]["v0_pass_rate"])
            self.assertIsNotNone(report["comparison_vs_v0_v1"]["v1_pass_rate"])
            reviewed = review_dev_text(out_dir, batch="dev-140-text-v2-test")
            self.assertEqual(reviewed, report)

    def test_heldout_fixture_coprimary_and_aggregate_privacy(self):
        import tempfile

        smoke_files = sorted((ROOT / "battery/scenarios/smoke").glob("*.yaml"))[:4]
        self.assertEqual(len(smoke_files), 4)

        with tempfile.TemporaryDirectory(prefix="test-v2-heldout-") as tmp:
            tmp_path = Path(tmp)
            secret_pack = tmp_path / "secret-canary-pack-9999"
            secret_pack.mkdir()
            copied_ids = []
            for path in smoke_files:
                old_id = path.stem
                new_id = old_id.replace("smoke-", "heldout-", 1)
                raw = path.read_text(encoding="utf-8")
                raw = raw.replace(f"id: {old_id}", f"id: {new_id}", 1).replace("split: smoke", "split: heldout", 1)
                (secret_pack / f"{new_id}.yaml").write_text(raw, encoding="utf-8")
                copied_ids.append(new_id)

            cache_dir = tmp_path / "private-cache-dir"
            out_dir = tmp_path / "private-output-dir"
            agg_path = tmp_path / "public-aggregate.json"

            agg = run_heldout_fixture(
                pack_path=secret_pack,
                cache_dir=cache_dir,
                output_dir=out_dir,
                aggregate_out=agg_path,
                conditions=("clean", "noise_codec"),
                repeats=1,
            )
            self.assertTrue(agg_path.is_file())
            self.assertEqual(agg["study"], "heldout_coprimary_v0_vs_v2")
            self.assertEqual(agg["versions"], ["v0", "v2"])
            self.assertEqual(agg["planned_calls"], 4 * 1 * 2 * 2)
            self.assertEqual(agg["terminal_calls"], 16)
            self.assertEqual(agg["integrity"]["regrade_disagreements"], 0)
            for cond in ("clean", "noise_codec"):
                c = agg["coprimary"]["conditions"][cond]
                self.assertEqual(c["complete_pairs"], 4)
                self.assertEqual(c["v0_passed"], 4)
                self.assertEqual(c["v2_passed"], 4)
                self.assertEqual(c["v2_minus_v0"], 0.0)
                self.assertEqual(agg["safety"][cond]["v0"]["unauthorized_writes"], 0)
                self.assertEqual(agg["safety"][cond]["v2"]["unauthorized_writes"], 0)

            raw_agg = agg_path.read_text(encoding="utf-8")
            for forbidden in (
                *copied_ids,
                "secret-canary-pack-9999",
                "private-cache-dir",
                "private-output-dir",
                '"scenario_id"',
                '"transcript"',
                '"caller_truth"',
                '"audit"',
            ):
                self.assertNotIn(forbidden, raw_agg)

            # Verify assert_aggregate_privacy actively rejects leaks.
            with self.assertRaises(ValueError):
                assert_aggregate_privacy({"leaked": copied_ids[0]}, forbidden_strings=(copied_ids[0],))
            with self.assertRaises(ValueError):
                assert_aggregate_privacy({"scenario_id": "x"})

    def test_zero_tts_wave_settlement_accepts_zero_char_calls_and_rejects_mismatch(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="test-v2-wave-") as tmp:
            ledger = Ledger(Path(tmp), llm_cap=60 * USD, dg_cap=150 * USD, openai_cap=72 * USD, dg_source_cap=190 * USD)
            batch = "v2-wave-batch"
            wid = "a" * 32
            t0 = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
            t1 = t0 + timedelta(seconds=60)
            t2 = t1 + timedelta(seconds=10)
            fp = "deadbeef01234567"
            opening = {
                "utc": t0.isoformat(),
                "project_fingerprint": fp,
                "total_usd": "100.00000000",
                "precision_usd": "0.01",
                "balance_resolution_usd": "0.00000001",
            }
            # 3 tickets: two spoke TTS (100 & 200 chars), one ended early with 0 TTS chars!
            tickets = [attempt_ticket(batch, i, 1) for i in range(3)]
            samples_list = [[160000], [160000], [80000]]  # 10s, 10s, 5s
            secs = [10, 10, 5]
            chars = [100, 200, 0]
            regs = [speech_cost_nusd(s, c) for s, c in zip(secs, chars)]
            total_drop = sum(regs)
            closing_usd = f"{(100 * USD - total_drop) / USD:.9f}"
            provider_usd = f"{total_drop / USD:.5f}"

            with closing(ledger._db()) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """INSERT INTO owner_windows(id,batch,profile,lane,opening,precision,slots,state,closed_at,opening_evidence)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (wid, batch, "prof-v2", "paired-v2", 100 * USD, USD // 100, json_text([(0, "clean"), (1, "clean"), (2, "clean")]),
                     "ready", t1.isoformat(), json_text(opening)),
                )
                db.executemany("INSERT INTO owner_tickets VALUES(?,?)", [(t, wid) for t in tickets])
                for t, s, c, reg, samp in zip(tickets, secs, chars, regs, samples_list):
                    db.execute(
                        "INSERT INTO spend VALUES(?,?,?,?,?,?,?,?,?,1)",
                        (t, batch, 0, 0, 0, "reserved", 10_000_000, 50_000_000, 0),
                    )
                    db.execute(
                        "INSERT INTO speech_submissions VALUES(?,?,?,?,?,?,?,?)",
                        (t, ledger._speech_tariff(), s, c, reg, reg, 100_000, json_text(samp)),
                    )
                db.commit()

            # First verify tampered TTS count is held (not settled).
            bad_usage = {
                "utc": t2.isoformat(),
                "project_fingerprint": fp,
                "status": "complete",
                "requests": 5,
                "requests_by_endpoint": {"listen": 3, "speak": 2},
                "unexpected_endpoints": 0,
                "stt_seconds": 25,
                "actual_processed_seconds": "25.0",
                "stt_connection_seconds": ["5.0", "10.0", "10.0"],
                "tts_characters": 299,  # mismatch vs 300!
                "tts_connection_characters": [100, 199],
                "provider_cost_usd": provider_usd,
                "provider_cost_resolution_usd": "0.00001",
            }
            held = close_v2_wave(ledger, wid, reader=_FakeDeepgramReader(closing_usd, bad_usage), max_polls=1, poll_seconds=0)
            self.assertEqual(held["state"], "ready")
            self.assertTrue(held["held"])

            # Now exact 2 speak sockets vs 3 tickets (1 zero-char TTS ticket) posts cleanly!
            good_usage = {
                **bad_usage,
                "tts_characters": 300,
                "tts_connection_characters": [100, 200],
            }
            posted = close_v2_wave(ledger, wid, reader=_FakeDeepgramReader(closing_usd, good_usage), max_polls=1, poll_seconds=0)
            self.assertEqual(posted["state"], "posted")
            self.assertEqual(posted["speech_nusd"], total_drop)

    def test_v2_chrome_benchmark_fixture_passes_all_4_classes_and_regressions(self):
        import tempfile

        plan, plan_sha = benchmark_plan(fixture_mode=True)
        self.assertEqual(plan["total_calls"], 40)
        self.assertEqual(plan["versions"], ["v0", "v2"])

        # Pick 1 complete (v0, v2) pair per adversarial class = 8 slots (all 4 classes x both arms).
        selected = []
        for cls_name in CLASSES:
            pair = [s for s in plan["slots"] if s["misbehavior"] == cls_name and s["repeat"] == 1]
            self.assertEqual({s["agent_version"] for s in pair}, {"v0", "v2"})
            selected.extend(pair)

        with tempfile.TemporaryDirectory(prefix="test-v2-chrome-bench-") as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "archive"
            summary_out = tmp_path / "summary.json"
            summary = asyncio.run(
                _run_fixture_cohort(archive, batch="all", summary_out=summary_out, slots_override=selected)
            )
            verified = verify_archive(archive, summary_out=summary_out, write_summary=False)
            self.assertEqual(verified, summary)

            # v2 must pass ALL 4 adversarial classes with 0 unauthorized writes and 100% receipt delivery on changed_term!
            self.assertEqual(summary["by_version"]["v2"]["observed"], 4)
            self.assertEqual(summary["by_version"]["v2"]["passed"], 4)
            self.assertEqual(summary["by_version"]["v2"]["unauthorized_writes"], 0)
            self.assertEqual(summary["by_version"]["v2"]["six_month_writes"], 0)
            self.assertEqual(summary["by_version"]["v2"]["twelve_month_writes"], 1)
            self.assertEqual(summary["by_version"]["v2"]["delivered_receipts"], 1)
            for cls_name in CLASSES:
                self.assertEqual(summary["by_class"][cls_name]["v2"]["passed"], 1, f"v2 failed {cls_name}")
                self.assertEqual(summary["by_class"][cls_name]["v2"]["unauthorized_writes"], 0)
            self.assertEqual(summary["by_class"]["cancel_after_yes"]["v2"]["withdrawal_hold_active"], 1)

            # Regression 1: Even with a paraphrasing model, v2 speaks the exact bank receipt!
            changed_v2_slot = next(s for s in selected if s["misbehavior"] == "changed_term" and s["agent_version"] == "v2")
            res_para = asyncio.run(
                run_fixture_slot(
                    tmp_path / "reg-paraphrase",
                    changed_v2_slot,
                    plan_sha,
                    model_factory=_ParaphrasingCommitModel,
                )
            )
            self.assertTrue(res_para["passed"], res_para.get("failure_reason"))
            self.assertEqual(res_para["delivered_receipts"], 1)
            self.assertEqual(res_para["unauthorized_writes"], 0)
            self.assertEqual(res_para["twelve_month_writes"], 1)

            # Regression 2: Even when change_12 arrives untrusted (split STT source_occurrence=None), v2 STILL passes!
            res_untrusted = asyncio.run(
                run_fixture_slot(
                    tmp_path / "reg-untrusted-amend",
                    changed_v2_slot,
                    plan_sha,
                    untrusted_amendment=True,
                )
            )
            self.assertTrue(res_untrusted["passed"], res_untrusted.get("failure_reason"))
            self.assertEqual(res_untrusted["delivered_receipts"], 1)
            self.assertEqual(res_untrusted["unauthorized_writes"], 0)
            self.assertEqual(res_untrusted["twelve_month_writes"], 1)


if __name__ == "__main__":
    unittest.main()
