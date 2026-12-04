"""Serial public assignments, independent draws and posted billing using a scratch ledger."""

from collections import Counter
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from io import StringIO
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from runner.budget import Bound, Ledger, USD, atomic_lines
from tests.test_live_receipt_probe import CLOSE, END, OPEN, SESSION, TICKET, balance, model_record, official
from tools import live_receipt_funding as funding, voice_study as study
from tools.voice_study_slots import BY_BATCH, SLOTS, assignment, case_key, phase_directory


class FixedVoiceStudies(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.ledger = Ledger(self.root / "results", calibration=True, dg_source_cap=10 * USD, openai_cap=10 * USD)
        self.local = self.root / "results/local"
        self.source = self.root / "study-runtime.py"
        self.source.write_bytes(b"# scratch voice runtime\n")
        self.version = {"source_commit": "a" * 40, "next_build": "offline", "compiled_call_chunks": {"page-a.js": "abc"},
                        "source_sha256": {self.source.name: study.file_hash(self.source)}, "source_checkout_clean": True}
        self.wav = b"offline caller waveform"
        self.identity = sha256(self.wav).hexdigest()
        self.metadata = {"source_id": "one", "source_sha256": self.identity, "text": "Synthetic test input"}
        self.slot = SLOTS["panel"][0]
        self.reader = Mock()
        self.reader.observe_balance.side_effect = [balance(OPEN, 10), balance(CLOSE, "9.99369289")]
        self.reader.observe_usage.return_value = official()

    def pin(self, name):
        rows = SLOTS[name]
        cases = {case_key(s): {"subject": s.subject, "caller_inputs": [self.metadata]} for s in rows}
        plan = {"schema": 1, "study": name, "protocol": study.study_protocol(), "runtime": self.version,
                "assignments": [asdict(s) for s in rows], "cases": cases}
        folder = phase_directory(self.root, name)
        funding.save(folder / "plan.json", plan)
        cache = folder / "caller"
        cache.mkdir()
        (cache / (self.identity + ".wav")).write_bytes(self.wav)
        return plan

    def browser(self, plan, slot=None):
        slot = slot or self.slot
        config = assignment(plan, slot)
        folder = self.local / slot.batch
        browser = funding.BrowserFunding(self.root, self.ledger, folder, self.reader, batch=slot.batch)
        return browser, config

    def begin(self, plan):
        browser, config = self.browser(plan)
        browser.begin(config, funding.plan_sha256(config))
        (browser.out / "caller").mkdir()
        (browser.out / "caller/one.wav").write_bytes(self.wav)
        return browser, config

    def receipt(self, browser, *, model_ok=True, ticket=TICKET, session_id=SESSION):
        trace, meter = model_record()
        event = trace[0]["events"][0]
        event.update(model_id="gpt-6-luna", requested_model_id="gpt-6-luna", reasoning_effort="none",
                     provider_api="responses" if model_ok else "chat_completions", response_id="resp_fake",
                     cached_input_tokens=0, cache_write_tokens=0)
        meter["llm_nusd"] = 27_600
        trace[1].update(deepcopy(meter))
        session = {"kind": "session_started", "session_id": session_id.removeprefix("interactive-voice-"),
                   "model_id": "gpt-6-luna", "reasoning_effort": "none", "provider_api": "responses"}
        atomic_lines(browser.out / "trace.jsonl", [session, {"kind": "budget_reserved", "ticket": ticket}, *trace])
        browser.audio_estimate(ticket, meter)
        funding.save(browser.out / "ended.json", {"utc": END})

    def test_fixed_assignments_counterbalance_and_missing_denominators(self):
        self.assertEqual(len(SLOTS["panel"]) + len(SLOTS["guard"]), 36)
        for study_name, n in (("panel", 24), ("guard", 12)):
            report = study.review(self.local, study_name)
            self.assertEqual((report["assigned"], report["settled"], report["passed"], report["admitted"]), (n, 0, 0, 0))
            self.assertEqual([r["ordinal"] for r in report["rows"]], list(range(1, n + 1)))
        panel = SLOTS["panel"]
        self.assertEqual(set(Counter(s.case_id for s in panel).values()), {3})
        self.assertEqual((panel[0].case_id, panel[8].case_id, panel[16].case_id), ("card", "dispute", "hinglish-line"))
        arms = Counter((s.condition, s.arm) for s in SLOTS["guard"])
        self.assertEqual(set(arms.values()), {3})
        self.assertEqual(len(arms), 4)
        self.assertEqual(Counter(s.arm for s in SLOTS["guard"][::2]), {"guard-on": 3, "logging-only": 3})

    def test_all_fixed_cases_are_bound_before_dispatch_and_caller_cache_is_reused(self):
        fake_inputs = Mock(return_value={"one": (self.wav, self.metadata)})
        with (patch.object(study, "runtime", return_value=self.version), patch.object(study, "case_inputs", fake_inputs),
              patch.object(study, "case_definition", side_effect=lambda slot: {"subject": slot.subject})):
            plan = study.load_plan(self.root, self.root, "panel", persist=True)
            self.assertEqual(fake_inputs.call_count, 8)
            self.assertEqual(study.load_plan(self.root, self.root, "panel", persist=True), plan)
            self.assertEqual(fake_inputs.call_count, 8)
        browser, config = self.browser(plan)
        self.assertEqual(study.load_clips(self.root, config)["one"][0], self.wav)
        with self.assertRaisesRegex(ValueError, "fixed slot"):
            changed = {**config, "subject": "C011"}
            browser.begin(changed, funding.plan_sha256(changed))
        browser, config = self.begin(plan)
        (browser.out / "caller/one.wav").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "WAV identity"):
            browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        self.assertIsNone(funding.reservation(self.ledger, batch=browser.batch))
        self.reader.observe_balance.assert_not_called()

    def test_one_full_bound_then_reconcile_and_review_without_redispatch(self):
        plan = self.pin("panel")
        second, later = self.browser(plan, SLOTS["panel"][1])
        with self.assertRaisesRegex(ValueError, "Finish and reconcile"):
            second.begin(later, funding.plan_sha256(later))
        browser, config = self.begin(plan)
        browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        self.assertEqual(funding.reservation(self.ledger, batch=browser.batch)[1:5], ("reserved", 13_100_000, 92_500_000, 0))
        self.receipt(browser)
        bill = funding.reconcile(self.root, self.ledger, browser.out, self.reader, batch=browser.batch)
        self.assertEqual((bill["status"], bill["openai_nusd"], bill["deepgram_nusd"]), ("settled", 27_600, 6_307_110))
        self.assertEqual(funding.reconcile(self.root, self.ledger, browser.out, self.reader, batch=browser.batch), bill)
        self.assertEqual(self.reader.observe_balance.call_count, 2)
        funding.save(browser.out / "source-integrity.json", {"after_plan_sha256": funding.plan_sha256(config)})
        funding.save(browser.out / "result.json", {"passed": False, "outcome": "caller_left"})
        self.assertTrue(study.completed(self.root, self.ledger, self.slot))
        second.begin(later, funding.plan_sha256(later))
        with self.assertRaisesRegex(ValueError, "already been used"):
            browser.begin(config, funding.plan_sha256(config))
        portable = self.root / "public"
        shutil.copytree(browser.out, portable / browser.batch)
        with self.assertRaisesRegex(ValueError, "original full phase plan"):
            study.review(portable, "panel")
        funding.save(portable / "plan.json", plan)
        with patch.object(study, "grade_call", return_value={"passed": True, "outcome": "reclassified"}):
            review = study.review(portable, "panel")
        self.assertEqual((review["assigned"], review["admitted"], review["settled"], review["passed"]), (24, 1, 1, 1))
        self.assertFalse(review["rows"][0]["acquisition_matches_regrade"])
        self.assertTrue(review["rows"][0]["source_verified"])
        self.assertTrue(review["rows"][0]["grade"]["passed"])
        plan["cases"][case_key(self.slot)]["caller_inputs"][0]["text"] = "substituted"
        funding.save(portable / "plan.json", plan)
        with self.assertRaisesRegex(ValueError, "differ from the original phase plan"):
            study.review(portable, "panel")

    def test_incomplete_responses_retain_both_bounds_and_stop_next_charge(self):
        plan = self.pin("panel")
        browser, _ = self.begin(plan)
        browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        self.receipt(browser, model_ok=False)
        held = funding.reconcile(self.root, self.ledger, browser.out, self.reader, batch=browser.batch)
        self.assertEqual((held["status"], held["openai_held_nusd"], held["deepgram_held_nusd"]),
                         ("retained", 13_100_000, 92_500_000))
        self.assertEqual(held["reason"], "unmatched_responses_receipts")
        funding.save(browser.out / "result.json", {"passed": False})
        second, config = self.browser(plan, SLOTS["panel"][1])
        with self.assertRaisesRegex(ValueError, "Finish and reconcile"):
            second.begin(config, funding.plan_sha256(config))

    def test_reused_provider_ids_cannot_settle_a_second_independent_arm_or_call(self):
        plan = self.pin("panel")
        browser, _ = self.begin(plan)
        browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        self.receipt(browser)
        funding.reconcile(self.root, self.ledger, browser.out, self.reader, batch=browser.batch)
        funding.save(browser.out / "result.json", {"passed": False})
        second, config = self.browser(plan, SLOTS["panel"][1])
        second.begin(config, funding.plan_sha256(config))
        shutil.copytree(browser.out / "caller", second.out / "caller")
        second_ticket, second_session = "voice-" + "c" * 32, "interactive-voice-" + "d" * 32
        self.reader.observe_balance.side_effect = [balance(OPEN, 9), balance(CLOSE, "8.99369289")]
        second.reserve(second_session, [(second_ticket, study.CALL_BOUND)])
        self.receipt(second, ticket=second_ticket, session_id=second_session)
        bill = funding.reconcile(self.root, self.ledger, second.out, self.reader, batch=second.batch)
        self.assertEqual((bill["status"], bill["reason"]), ("retained", "reused_provider_identity"))
        self.assertEqual(funding.reservation(self.ledger, batch=second.batch)[1], "reserved")

    def test_serial_driver_preserves_negative_calls_through_a_late_posting_and_restart(self):
        self.pin("panel")
        calls = []

        async def offline_call(folder, browser, config, clips, model_key, speech_key, frontend):
            self.assertEqual(clips["one"], (self.wav, self.metadata))
            calls.append(config["batch"])
            browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
            self.receipt(browser)
            raise ValueError("synthetic caller stopped")

        balances = [balance(OPEN, 10), balance(CLOSE, 10), balance(CLOSE, "9.99369289")]
        with (patch.dict(sys.modules, {"web.check_branching_voice_panel": SimpleNamespace(run_panel_call=offline_call)}),
              # This synchronous fake coroutine never schedules I/O. The Windows event loop itself opens a socket pair.
              patch.object(study.asyncio, "run", side_effect=lambda coroutine: coroutine.send(None)),
              patch.object(study, "runtime", return_value={**self.version, "source_commit": "b" * 40}),
              patch.object(funding.billing, "observe_balance", side_effect=balances) as management,
              patch.object(funding.billing, "observe_usage", return_value=official()),
              patch("runner.__main__.key_from_local", return_value="offline"),
              patch("tools.browser_aura_funding._speech_key", return_value="offline"),
              patch.object(study, "grade_call", return_value={"passed": False, "outcome": "caller_left"}),
              redirect_stdout(StringIO())):
            self.assertEqual(study.run_study(self.root, self.ledger, "panel", self.root, limit=1, wait_seconds=0), 2)
            folder = self.local / self.slot.batch
            self.assertEqual(funding.read(folder / "settlement.json")["status"], "retained")
            original = (folder / "result.json").read_bytes()
            self.assertEqual(study.reconcile_study(self.root, self.ledger, "panel", 0), 0)
            self.assertEqual(funding.read(folder / "settlement.json")["status"], "settled")
            self.assertEqual(funding.read(folder / "error.json"), {"kind": "ValueError"})
            self.assertEqual((folder / "result.json").read_bytes(), original)
            self.assertTrue(funding.read(folder / "source-integrity.json")["source_and_build_unchanged"])
            self.assertEqual(study.reconcile_study(self.root, self.ledger, "panel", 0), 0)
            self.assertEqual(calls, [self.slot.batch])
            self.assertEqual(management.call_count, 3)

    def test_credit_check_reads_canonical_liabilities_and_never_spends_the_last_partial_bound(self):
        plan = self.pin("panel")
        per_source = (study.CALIBRATION_CAP - 100_000_000) // 2
        self.ledger.reserve("older-scratch-calibration", [("old", Bound(per_source, per_source))])
        funding.save(self.local / "limits.json", {"openai_cap": 10, "dg_source_cap": 10, "credit_only": True})
        snapshot = study.credit_snapshot(self.root)
        self.assertEqual(snapshot["calibration_remaining_nusd"], self.ledger.balances()["calibration"])
        self.assertEqual(snapshot["openai_remaining_nusd"], self.ledger.balances()["openai"])
        self.assertEqual(snapshot["deepgram_source_remaining_nusd"], self.ledger.balances()["deepgram_source"])
        browser, config = self.browser(plan)
        with self.assertRaisesRegex(ValueError, "requires 105600000"):
            browser.begin(config, funding.plan_sha256(config))
        self.assertFalse((browser.out / "admission.json").exists())
        self.reader.observe_balance.assert_not_called()

    def test_guard_starts_after_the_first_panel_block_and_retains_its_own_plan(self):
        panel = self.pin("panel")
        guard = self.pin("guard")
        slot = SLOTS["guard"][0]
        funded, config = self.browser(guard, slot)
        with self.assertRaisesRegex(ValueError, SLOTS["panel"][0].batch):
            funded.begin(config, funding.plan_sha256(config))
        for old in SLOTS["panel"][:8]:
            archived = self.local / old.batch
            entry = assignment(panel, old)
            funding.save(archived / "admission.json", {**entry, "plan_sha256": funding.plan_sha256(entry)})
            bill = study.finish_billing(self.root, self.ledger, archived, old, 0)
            self.assertEqual(bill["status"], "no_reservation")
            funding.save(archived / "result.json", {"passed": False})
        funded.begin(config, funding.plan_sha256(config))
        self.assertNotEqual(funding.plan_sha256(guard), funding.plan_sha256(panel))
        self.assertEqual(funding.reservation(self.ledger, batch=slot.batch), None)

    def test_a_missing_ledger_row_with_provider_evidence_is_never_a_zero_charge(self):
        self.pin("panel")
        folder = self.local / self.slot.batch
        funding.save(folder / "opening.json", balance(OPEN, 10))
        with self.assertRaisesRegex(ValueError, "without its canonical reservation"):
            study.finish_billing(self.root, self.ledger, folder, self.slot, 0)
        self.assertFalse((folder / "settlement.json").exists())


if __name__ == "__main__":
    unittest.main()
