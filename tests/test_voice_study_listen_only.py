"""Read-only replay, denial and recoverable settlement of a listen-only mock call."""

from copy import deepcopy
from hashlib import sha256
import json
import shutil
import sqlite3
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

from bank import Bank
from runner.budget import atomic_lines, speech_cost_nusd
from tests import test_voice_study as fixtures, test_voice_study_empty_socket as empty_tests
from tests.test_live_receipt_probe import CLOSE, END, SESSION, TICKET, balance, official, submissions
from tools import live_receipt_funding as funding, voice_study as study, voice_study_accounting_v3 as account
from tools.voice_study_slots import SLOTS


class ListenOnlySettlement(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.FixedVoiceStudies()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.plan = f.pin("panel")
        browser, config = f.begin(self.plan)
        self.folder, self.slot = browser.out, f.slot
        browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        rate, samples = 16000, 15664
        units = submissions()
        units.update(samples_per_connection=[samples], submitted_tts_characters=0, rounded_seconds=1,
                     regular_nusd=speech_cost_nusd(1, 0), buffered_nusd=speech_cost_nusd(1, 0, margin=True), dob_recovery_submissions=[])
        units["request_meters"]["stt"][0]["samples"] = samples
        units["request_meters"]["tts"][0]["characters"] = 0
        meter = {"termination": "caller_hangup", "llm_nusd": 0, "speech_billing": units,
                 "model_usage": {"input_tokens": 0, "output_tokens": 0, "complete": True}}
        session = SESSION.removeprefix("interactive-voice-")
        atomic_lines(self.folder / "trace.jsonl", [
            {"kind": "session_started", "session_id": session, "model_id": "gpt-6-luna", "provider_api": "responses", "reasoning_effort": "none"},
            {"kind": "budget_reserved", "ticket": TICKET}, {"kind": "stopped", "reason": "caller_hangup", "session_id": session},
            {"kind": "exploratory_db_diff", "changes": {}}, {"kind": "exploratory_billing", **meter},
            {"kind": "bank_audit", "events": []}, {"kind": "usage", "reserved_input_samples": 26864, "input_sample_rate": rate,
             "reserved_tts_characters": 0}, {"kind": "model_receipts", "events": []}])
        browser.audio_estimate(TICKET, meter)
        funding.save(self.folder / "ended.json", {"utc": END})
        Bank(db_path=str(self.folder / "bank.sqlite")).close()
        uplink = np.zeros(samples, dtype=np.int16)
        uplink[32:128] = 1
        sf.write(self.folder / "uplink.flac", uplink, rate, subtype="PCM_16")
        receiver = np.zeros((4096, 2), dtype=np.int16)
        sf.write(self.folder / "audio.flac", receiver, 48000, subtype="PCM_16")
        funding.save(self.folder / "browser.json", {"sample_rate": 48000, "first_frame": 16, "end_frame": 4112,
                     "observed_pcm_sha256": sha256(receiver.astype("<i2").tobytes()).hexdigest(),
                     "channels": ["caller browser input", "remote after production render gain"], "render_onsets": [], "capture_gaps": [],
                     "inputs": [{"source_id": "one", "source_sha256": f.identity, "start_frame": 4300, "end_frame": 14300}]})
        usage = official()
        listen, = [r for r in usage["request_meters"] if r["endpoint"] == "listen"]
        listen.update(processed_seconds="0.979", provider_cost_usd="0.0001")
        usage.update(requests=1, requests_by_endpoint={"listen": 1}, request_meters=[listen], stt_seconds=1, actual_processed_seconds="0.979",
                     provider_cost_usd="0.0001", tts_connection_characters=[], tts_characters=0, stt_connection_seconds=["0.979"],
                     request_set_sha256=sha256(listen["fingerprint"].encode()).hexdigest())
        f.reader.observe_usage.return_value = usage
        f.reader.observe_balance.side_effect = [balance(CLOSE, "9.99990279")]
        self.held = funding.reconcile(f.root, f.ledger, self.folder, f.reader, batch=self.slot.batch)
        self.assertTrue(account.candidate(self.folder, self.held))
        funding.save(self.folder / "result.json", {"passed": False})
        funding.save(self.folder / "source-integrity.json", {"after_plan_sha256": funding.plan_sha256(config)})

    def prove(self):
        return account.proof(self.folder, self.slot.batch)

    def assert_full_hold(self):
        self.assertEqual(funding.reservation(self.f.ledger, batch=self.slot.batch)[1:5],
                         ("reserved", study.CALL_BOUND.llm, study.CALL_BOUND.deepgram, 0))

    def test_offline_proof_exact_debit_and_negative_grade_survive_portable_review(self):
        folder, f = self.folder, self.f
        original = (folder / "settlement.json").read_bytes()
        dry = self.prove()
        self.assertEqual((dry["decoded_uplink_samples"], dry["submitted_uplink_samples"], dry["pipeline_reserved_input_samples"]),
                         (15664, 15664, 26864))
        self.assertEqual((dry["provider_processed_seconds"], dry["tts_characters"], dry["openai_nusd"], dry["deepgram_nusd"]),
                         ("0.979", 0, 0, 97210))
        self.assertEqual((dry["request_total_nusd"], dry["posting_difference_nusd"], dry["tolerance_nusd"]), (100000, -2790, 5011))
        self.assertEqual((dry["scheduled_caller_buffers"], dry["caller_buffers_within_recording"]), (1, 0))
        self.assert_full_hold()
        with self.assertRaises(ValueError):
            account.previous.proof(folder, self.slot.batch)
        with account.combined_adapter():
            bill = study.finish_billing(f.root, f.ledger, folder, self.slot, 0)
            self.assertTrue(study.completed(f.root, f.ledger, self.slot))
            study.check_predecessors(f.root, f.ledger, SLOTS["panel"][1])
        self.assertEqual(bill, account.effective_bill(folder))
        self.assertEqual((folder / account.INITIAL).read_bytes(), original)
        self.assertEqual((folder / "settlement.json").read_bytes(), original)
        archived = f.root / "public"
        shutil.copytree(folder, archived / self.slot.batch)
        funding.save(archived / "plan.json", self.plan)
        with patch.object(study, "grade_call", return_value={"passed": False}):
            report = account.review(archived, "panel")
        self.assertEqual((report["settled"], report["passed"], report["rows"][0]["settlement_basis"]), (1, 0, account.RULE))

    def test_after_ledger_commit_an_export_failure_cannot_double_settle_or_change_the_rule(self):
        f, folder, slot = self.f, self.folder, self.slot
        with patch.object(f.ledger, "export", side_effect=RuntimeError("scratch export interruption")), self.assertRaises(RuntimeError):
            account.apply_locked(f.root, f.ledger, slot)
        self.assertTrue((folder / account.DECISION).is_file())
        self.assertFalse((folder / account.SUPPLEMENT).exists())
        self.assertEqual(funding.reservation(f.ledger, batch=slot.batch)[1:5], ("settled", 0, 97210, 0))
        with account.combined_adapter():
            self.assertEqual(study.finish_billing(f.root, f.ledger, folder, slot, 0)["deepgram_nusd"], 97210)
        (folder / account.SOURCE).write_bytes(b"changed supplement")
        with self.assertRaisesRegex(ValueError, "archived listen-only rule"):
            account.effective_bill(folder)

    def test_foreign_duration_cost_precision_and_observation_window_never_settle(self):
        path = self.folder / "001-usage.json"
        good = funding.read(path)
        for key, changed in (("fingerprint", "c" * 64), ("processed_seconds", "0.978"), ("endpoint", "speak"),
                             ("provider_cost_usd", "0.00100"), ("created", "2026-11-27T23:00:00Z")):
            bad = deepcopy(good)
            bad["request_meters"][0][key] = changed
            if key == "provider_cost_usd":
                bad["provider_cost_usd"] = changed
            funding.save(path, bad)
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.prove()
        for key, changed in (("provider_cost_resolution_usd", "0.01"), ("tts_characters", 1),
                             ("start_utc", END), ("actual_processed_seconds", "0.5")):
            funding.save(path, {**good, key: changed})
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.prove()
        funding.save(path, good)
        funding.save(self.folder / "002-usage.json", good)
        shutil.copyfile(self.folder / "001-closing.json", self.folder / "002-closing.json")
        foreign = deepcopy(good)
        foreign["request_meters"][0]["fingerprint"] = "f" * 64
        funding.save(path, foreign)
        with self.assertRaisesRegex(ValueError, "Foreign activity"):
            account.apply_locked(self.f.root, self.f.ledger, self.slot)
        self.assert_full_hold()

    def test_wav_sqlite_trace_and_initial_hold_corruption_are_detected(self):
        folder = self.folder
        for file, mutate in (
            ("uplink.flac", lambda p: sf.write(p, np.zeros(15344, dtype=np.int16), 16000, subtype="PCM_16")),
            ("audio.flac", lambda p: sf.write(p, np.ones((4096, 2), dtype=np.int16), 48000, subtype="PCM_16")),
            ("trace.jsonl", lambda p: atomic_lines(p, [*(json.loads(line) for line in p.read_bytes().splitlines()),
                                                       {"kind": "assistant_played", "turn_id": 1}])),
            ("meter.json", lambda p: funding.save(p, {**funding.read(p), "llm_nusd": 100})),
        ):
            path = folder / file
            raw = path.read_bytes()
            mutate(path)
            with self.subTest(file=file), self.assertRaises(ValueError):
                self.prove()
            path.write_bytes(raw)
        funding.save(folder / account.previous.INITIAL, {**self.held, "posted_project_delta_nusd": 7780})
        with self.assertRaisesRegex(ValueError, "Preserved initial hold"):
            self.prove()
        funding.save(folder / account.previous.INITIAL, self.held)
        db = sqlite3.connect(folder / "bank.sqlite")
        try:
            db.execute("UPDATE accounts SET available_balance_paise=0 WHERE id='C001'")
            db.commit()
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError, "bank state"):
            account.apply_locked(self.f.root, self.f.ledger, self.slot)
        self.assert_full_hold()

    def test_earlier_empty_socket_uses_its_unchanged_zero_input_rule(self):
        zero = empty_tests.EmptySocketPosting()
        zero.setUp()
        self.addCleanup(zero.doCleanups)
        with account.combined_adapter():
            old = study.finish_billing(zero.f.root, zero.f.ledger, zero.folder, zero.slot, 0)
            self.assertEqual(old["rule"], account.previous.RULE)
            self.assertEqual(account.effective_bill(zero.folder), old)
            self.assertFalse((zero.folder / account.SUPPLEMENT).exists())
