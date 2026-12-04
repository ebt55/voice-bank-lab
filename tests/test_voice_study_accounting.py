"""Reconstruct a disconnected synthetic socket using an isolated project ledger and no providers."""

from copy import deepcopy
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

from runner.budget import atomic_lines
from tests import test_voice_study as fixtures
from tests.test_live_receipt_probe import CLOSE, OPEN, SESSION, TICKET, balance, official
from tools import live_receipt_funding as funding, voice_study as study, voice_study_accounting as accounting
from tools.voice_study_slots import SLOTS


class DisconnectedPosting(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.FixedVoiceStudies()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.plan = f.pin("panel")
        self.slot = f.slot
        browser, config = f.begin(self.plan)
        self.folder = browser.out
        browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        f.receipt(browser)
        trace = [funding.json.loads(line) for line in (self.folder / "trace.jsonl").read_bytes().splitlines()]
        meter = funding.read(self.folder / "meter.json")
        meter["termination"] = "peer_disconnected"
        meter["speech_billing"].update(complete=False, dob_recovery_submissions=[])
        trace[-1].update(deepcopy(meter))
        trace.extend([{"kind": "agent_text", "turn_id": 1},
                      {"kind": "tts_stream", "turn_id": 1, "starts": 1, "stops": 1, "samples": 300},
                      {"kind": "stopped", "session_id": SESSION.removeprefix("interactive-voice-"), "reason": "peer_disconnected"}])
        atomic_lines(self.folder / "trace.jsonl", trace)
        funding.save(self.folder / "meter.json", meter)
        sf.write(self.folder / "uplink.flac", np.arange(32000, dtype=np.int16), 16000, subtype="PCM_16")
        usage = official()
        next(r for r in usage["request_meters"] if r["endpoint"] == "listen")["provider_cost_usd"] = "0.00030"
        usage["provider_cost_usd"] = "0.00630"
        f.reader.observe_usage.return_value = usage
        f.reader.observe_balance.side_effect = [balance(CLOSE, "9.99369556")]
        held = funding.reconcile(f.root, f.ledger, self.folder, f.reader, batch=self.slot.batch)
        self.assertTrue(accounting.is_candidate(held))
        funding.save(self.folder / "result.json", {"passed": False})
        funding.save(self.folder / "source-integrity.json", {"after_plan_sha256": funding.plan_sha256(config)})

    def test_zero_network_settlement_replays_original_refusal_and_preserves_negative_grade(self):
        f, folder, slot = self.f, self.folder, self.slot
        preserved = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
        preview = accounting.proof(folder, slot.batch)
        self.assertEqual((preview["submitted_uplink_seconds"], preview["provider_processed_seconds"]), ("2", "1.98"))
        self.assertEqual((preview["openai_nusd"], preview["deepgram_nusd"]), (27_600, 6_304_440))
        posted = accounting.apply_locked(f.root, f.ledger, slot)
        self.assertEqual(accounting.apply_locked(f.root, f.ledger, slot), posted)
        self.assertEqual({name: (folder / name).read_bytes() for name in preserved}, preserved)
        self.assertEqual(funding.read(folder / "settlement.json")["status"], "retained")
        self.assertEqual(funding.reservation(f.ledger, batch=slot.batch)[1:5], ("settled", 27_600, 6_304_440, 0))
        with accounting.accounting_adapter():
            self.assertTrue(study.completed(f.root, f.ledger, slot))
            study.check_predecessors(f.root, f.ledger, SLOTS["panel"][1])
        archive = f.root / "portable"
        shutil.copytree(folder, archive / slot.batch)
        funding.save(archive / "plan.json", self.plan)
        self.assertEqual(accounting.effective_bill(archive / slot.batch), posted)
        with patch.object(study, "grade_call", return_value={"passed": False}):
            report = accounting.review(archive, "panel")
        self.assertEqual((report["settled"], report["passed"], report["rows"][0]["acquisition_billing_status"]), (1, 0, "retained"))
        (archive / slot.batch / accounting.SOURCE).write_bytes(b"# changed supplemental rule")
        with self.assertRaisesRegex(ValueError, "archived rule source"):
            accounting.effective_bill(archive / slot.batch)

    def test_crash_after_existing_ticket_posts_resumes_without_releasing_it_twice(self):
        f, slot, folder = self.f, self.slot, self.folder
        with patch.object(f.ledger, "export", side_effect=RuntimeError("synthetic interruption")):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                accounting.apply_locked(f.root, f.ledger, slot)
        self.assertEqual(funding.reservation(f.ledger, batch=slot.batch)[1], "settled")
        self.assertTrue((folder / accounting.DECISION).exists())
        self.assertFalse((folder / accounting.SUPPLEMENT).exists())
        with accounting.accounting_adapter():
            self.assertEqual(study.finish_billing(f.root, f.ledger, folder, slot, 0)["deepgram_nusd"], 6_304_440)
            self.assertTrue(study.completed(f.root, f.ledger, slot))

    def test_unposted_or_conflicting_debit_never_settles(self):
        f, slot, folder = self.f, self.slot, self.folder
        for amount, expected in (("10", "not yet cover"), ("9.98", "cannot be isolated")):
            with self.subTest(amount=amount):
                closing = balance(CLOSE, amount)
                funding.save(folder / "001-closing.json", closing)
                original = funding.read(folder / "settlement.json")
                debit = 10_000_000_000 - funding.balance_amount(closing)[0]
                original.update(posted_project_delta_nusd=debit, largest_observed_project_debit_nusd=debit)
                original["speech"]["posted_project_delta_nusd"] = debit
                funding.save(folder / "settlement.json", original)
                with self.assertRaisesRegex(ValueError, expected):
                    accounting.proof(folder, slot.batch)
        self.assertEqual(funding.reservation(f.ledger, batch=slot.batch)[1], "reserved")
        self.assertFalse((folder / accounting.SUPPLEMENT).exists())

    def test_original_conflict_or_different_socket_blocks_before_posting(self):
        folder, slot = self.folder, self.slot
        original = funding.read(folder / "settlement.json")
        funding.save(folder / "settlement.json", {**original, "reason": "attribution_conflict"})
        with self.assertRaisesRegex(ValueError, "not an attributed"):
            accounting.proof(folder, slot.batch)
        funding.save(folder / "settlement.json", original)
        usage = funding.read(folder / "001-usage.json")
        usage["request_meters"][0]["fingerprint"] = "c" * 64
        funding.save(folder / "001-usage.json", usage)
        with self.assertRaises(ValueError):
            accounting.proof(folder, slot.batch)


if __name__ == "__main__":
    unittest.main()
