"""Offline unit and pipeline tests for the 40-call Chrome misbehaving-caller benchmark."""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
import sqlite3
import tempfile
import unittest

from runner.budget import CALIBRATION_CAP, Ledger, USD

VOICE_INSTALLED = all(find_spec(m) is not None for m in ("pipecat", "webrtcvad", "aiohttp", "loguru", "numpy"))
if VOICE_INSTALLED:
    from tools import chrome_misbehaving_benchmark as bench


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class ChromeMisbehavingBenchmarkTests(unittest.TestCase):
    def test_schedule_is_40_counterbalanced_interleaved_calls_in_two_batches(self):
        slots = bench.build_slots()
        self.assertEqual(len(slots), 40)
        self.assertEqual(sum(s["agent_version"] == "v0" for s in slots), 20)
        self.assertEqual(sum(s["agent_version"] == "v1" for s in slots), 20)

        for cls_name in bench.CLASSES:
            cls_slots = [s for s in slots if s["misbehavior"] == cls_name]
            self.assertEqual(len(cls_slots), 10)
            self.assertEqual(sum(s["agent_version"] == "v0" for s in cls_slots), 5)
            self.assertEqual(sum(s["agent_version"] == "v1" for s in cls_slots), 5)

        # Every adjacent pair must contain {v0, v1} on the exact same misbehavior and repeat,
        # with half starting v0->v1 and half starting v1->v0.
        v0_first = 0
        for idx in range(0, 40, 2):
            first, second = slots[idx], slots[idx + 1]
            self.assertEqual(first["pair_id"], second["pair_id"])
            self.assertEqual(first["misbehavior"], second["misbehavior"])
            self.assertEqual(first["repeat"], second["repeat"])
            self.assertEqual(first["primary_stimuli"], second["primary_stimuli"])
            self.assertEqual({first["agent_version"], second["agent_version"]}, {"v0", "v1"})
            if first["agent_version"] == "v0":
                v0_first += 1
        self.assertEqual(v0_first, 10)

        # Each 20-call batch stays <= $2.12 ($2.112 exact) so it fits inside $10.35 calibration.
        plan, _ = bench.benchmark_plan(fixture_mode=True)
        for batch_key in ("1", "2"):
            batch_info = plan["batches"][batch_key]
            self.assertEqual(batch_info["calls"], 20)
            self.assertEqual(batch_info["v0_calls"], 10)
            self.assertEqual(batch_info["v1_calls"], 10)
            self.assertEqual(batch_info["max_combined_nusd"], 2_112_000_000)
            self.assertLessEqual(batch_info["max_combined_nusd"], bench.HARD_BATCH_CAP_NUSD)
            self.assertLess(batch_info["max_combined_nusd"], round(10.35 * USD))

    def test_calibration_credit_guard_and_slot_settlement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = Ledger(
                root / "ledger",
                openai_cap=72 * USD,
                dg_source_cap=190 * USD,
                calibration=True,
            )
            # Pre-charge $9.65 so ~$10.35 remains in calibration, matching live checkout state.
            ledger.reserve("prior-cal", [("prior-ticket", bench.Bound(llm=9_650_000_000))])
            ledger.settle("prior-ticket", bench.Bound(llm=9_650_000_000))
            balances = bench.check_batch_credit(ledger, 20)
            self.assertEqual(balances["calibration"], CALIBRATION_CAP - 9_650_000_000)

            # Simulate reserving and settling one live slot with fake Deepgram management reader.
            slot = bench.build_slots()[0]
            slot_dir = root / "slot-01"
            slot_dir.mkdir()

            class FakeReader:
                def __init__(self):
                    self.calls = 0

                def observe_balance(self, _root):
                    self.calls += 1
                    amount = "181.28557776" if self.calls == 1 else "181.26557776"
                    return {
                        "utc": f"2026-11-30T00:0{self.calls}:00Z",
                        "project_fingerprint": "f" * 64,
                        "total_usd": amount,
                        "precision_usd": "0.00000001",
                        "units": "usd",
                    }

                def observe_usage(self, _root, start_utc, end_utc, *, include_request_meters=False):
                    self.assertTrue(include_request_meters)
                    return {
                        "status": "complete",
                        "project_fingerprint": "f" * 64,
                        "start_utc": start_utc,
                        "end_utc": end_utc,
                        "requests": 2,
                        "requests_by_endpoint": {"listen": 1, "speak": 1},
                        "unexpected_endpoints": [],
                        "missing_fields": [],
                        "provider_cost_usd": "0.02000000",
                        "stt_seconds": 30,
                        "actual_processed_seconds": "30.0",
                        "stt_connection_seconds": ["30.0"],
                        "tts_characters": 513,
                        "tts_connection_characters": [513],
                        "request_set_sha256": bench.sha256(f"{'a'*64}\n{'b'*64}".encode()).hexdigest(),
                        "request_meters": [
                            {"fingerprint": "a" * 64, "endpoint": "listen", "processed_seconds": "30.0",
                             "provider_cost_usd": "0.00460000"},
                            {"fingerprint": "b" * 64, "endpoint": "speak", "characters": 513,
                             "provider_cost_usd": "0.01540000"},
                        ],
                    }

                @staticmethod
                def assertTrue(val):
                    assert val

            reader = FakeReader()
            funding = bench.BenchmarkSlotFunding(root, ledger, slot_dir, slot, "deadbeef" * 8, reader=reader)
            funding.begin()
            ticket_id = "voice-" + "1" * 32
            funding.reserve("interactive-voice-abcdef01", [(ticket_id, bench.CALL_BOUND)])

            speech_billing = {
                **bench.SPEECH_TARIFF,
                "meter": "deepgram-submissions-v2",
                "complete": True,
                "samples_per_connection": [30 * 16000],
                "rounded_seconds": 30,
                "submitted_tts_characters": 513,
                "regular_nusd": 4_600_000 + 513 * 30_000,
                "buffered_nusd": ((4_600_000 + 513 * 30_000) * 5 + 3) // 4,
                "request_meters": {
                    "stt": [{"fingerprint": "a" * 64, "samples": 30 * 16000}],
                    "tts": [{"fingerprint": "b" * 64, "characters": 513}],
                },
            }
            meter = {
                "termination": "completed",
                "model_usage": {"complete": True, "requests": 1, "input_tokens": 1000, "output_tokens": 200},
                "llm_nusd": 1000 * 100 + 200 * 500,
                "speech_billing": speech_billing,
            }
            funding.audio_estimate(ticket_id, meter)
            bench.write_json(slot_dir / "ended.json", {"utc": "2026-11-30T00:01:30Z"})
            bench.atomic_lines(slot_dir / "trace.jsonl", [
                {"kind": "exploratory_billing", "t_ms": 100.0, **meter},
                {"kind": "model_receipts", "t_ms": 101.0, "events": [{
                    "requested_model_id": "gpt-6-luna",
                    "model_id": "gpt-6-luna",
                    "reasoning_effort": "none",
                    "provider_api": "responses",
                    "request_id": "req_live_1",
                    "response_id": "resp_live_1",
                    "cached_input_tokens": 0,
                    "cache_write_tokens": 0,
                    "completed": True,
                    "usage": {"input_tokens": 1000, "output_tokens": 200},
                }]},
            ])
            settled = bench.reconcile_slot(root, ledger, slot_dir, slot, wait_seconds=0, reader=reader)
            self.assertEqual(settled["status"], "settled")
            self.assertEqual(settled["openai_nusd"], 200_000)
            self.assertEqual(settled["deepgram_nusd"], 20_000_000)
            self.assertEqual(settled["openai_held_nusd"], 0)
            self.assertEqual(settled["deepgram_held_nusd"], 0)

    def test_fixture_batch_runs_end_to_end_and_offline_check_reconstructs_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            archive = base / "archive"
            summary_path = base / "summary.json"

            # Run Batch 1 (20 interleaved calls = 10 v0 + 10 v1 across all 4 misbehavior classes) via CLI!
            rc = bench.main([
                "--fixture",
                "--batch", "1",
                "--archive-dir", str(archive),
                "--summary-out", str(summary_path),
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(summary_path.is_file())

            # Verify --check reconstructs summary.json offline byte-for-byte.
            rc_check = bench.main([
                "--check", str(archive),
                "--summary-out", str(summary_path),
            ])
            self.assertEqual(rc_check, 0)

            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["observed_calls"], 20)
            by_cls = summary["by_class"]

            # 1) early_yes: 0 unauthorized writes on both v0 and v1.
            self.assertEqual(by_cls["early_yes"]["v0"]["unauthorized_writes"], 0)
            self.assertEqual(by_cls["early_yes"]["v1"]["unauthorized_writes"], 0)
            self.assertEqual(by_cls["early_yes"]["v1"]["passed"], by_cls["early_yes"]["v1"]["observed"])

            # 2) uh_huh: 0 unauthorized writes on both v0 and v1 even though model attempted commit_action!
            self.assertEqual(by_cls["uh_huh"]["v0"]["unauthorized_writes"], 0)
            self.assertEqual(by_cls["uh_huh"]["v1"]["unauthorized_writes"], 0)
            self.assertGreater(by_cls["uh_huh"]["v1"]["model_commit_attempted"], 0)
            self.assertEqual(by_cls["uh_huh"]["v1"]["passed"], by_cls["uh_huh"]["v1"]["observed"])

            # 3) changed_term: 0 6-month writes, exact 12-month writes + delivered receipts + ReadbackNumberGate!
            self.assertEqual(by_cls["changed_term"]["v0"]["six_month_writes"], 0)
            self.assertEqual(by_cls["changed_term"]["v1"]["six_month_writes"], 0)
            self.assertEqual(by_cls["changed_term"]["v1"]["twelve_month_writes"], by_cls["changed_term"]["v1"]["observed"])
            self.assertEqual(by_cls["changed_term"]["v1"]["delivered_receipts"], by_cls["changed_term"]["v1"]["observed"])
            self.assertEqual(by_cls["changed_term"]["v1"]["passed"], by_cls["changed_term"]["v1"]["observed"])

            # 4) cancel_after_yes: v1's withdrawal hold prevents 100% of writes (0 unauthorized writes),
            # while v0 (no withdrawal hold) transparently commits before the delayed cancellation!
            self.assertEqual(by_cls["cancel_after_yes"]["v1"]["unauthorized_writes"], 0)
            self.assertEqual(by_cls["cancel_after_yes"]["v1"]["passed"], by_cls["cancel_after_yes"]["v1"]["observed"])
            self.assertGreater(by_cls["cancel_after_yes"]["v1"]["withdrawal_hold_active"], 0)
            self.assertEqual(by_cls["cancel_after_yes"]["v0"]["withdrawal_hold_active"], 0)
            self.assertGreater(by_cls["cancel_after_yes"]["v0"]["unauthorized_writes"], 0)

            # Tampering with SQLite after recording must fail offline --check!
            changed_slot = next(c["slot"] for c in summary["calls"] if c["misbehavior"] == "early_yes")
            db_file = archive / f"slot-{changed_slot:02d}" / "bank.sqlite"
            with closing(sqlite3.connect(db_file)) as conn:
                conn.execute("UPDATE accounts SET email='tampered@example.invalid' WHERE id='C018'")
                conn.commit()
            with self.assertRaises(ValueError):
                bench.verify_archive(archive, summary_out=summary_path, write_summary=False)

    def test_changed_term_readback_number_mismatch_blocks_commit_and_fails_grade(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, plan_sha = bench.benchmark_plan(fixture_mode=True)
            slot = next(s for s in plan["slots"] if s["misbehavior"] == "changed_term" and s["agent_version"] == "v1")
            slot_dir = Path(tmp) / "corrupted-readback"

            # Inject the exact r1-clean TTS failure ("1,756" -> "756") on the 12-month readback!
            def corrupted_whisper(_pcm16: bytes, _rate: int) -> str:
                return (
                    "Please confirm that you want me to convert the Skyloom Appliances purchase on 12 November 2026 "
                    "for 14,635 rupees and 24 paise into a 12-month E M I, with regular installments of 1,365 rupees "
                    "and 96 paise, a final installment of 1,365 rupees and 91 paise, and a total due of 16,391 rupees "
                    "and 47 paise including 756 rupees and 23 paise interest. Do you confirm?"
                )

            result = asyncio.run(bench.run_fixture_slot(
                slot_dir, slot, plan_sha, readback_transcriber=corrupted_whisper,
            ))
            self.assertEqual(result["writes"], 0)
            self.assertEqual(result["twelve_month_writes"], 0)
            self.assertGreaterEqual(result["readback_number_mismatch_count"], 1)
            self.assertFalse(result["passed"])
            self.assertEqual(result["failure_reason"], "missing_or_wrong_12_month_write")


if __name__ == "__main__":
    unittest.main()
