"""Fake complete empty sockets and a separately posted connection charge in an isolated ledger."""

from copy import deepcopy
from hashlib import sha256
import json
import shutil
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

from runner.budget import atomic_lines
from tests import test_voice_study as fixtures
from tests.test_live_receipt_probe import CLOSE, SESSION, TICKET, balance, official
from tools import live_receipt_funding as funding, voice_study as study, voice_study_accounting_v2 as empty
from tools.voice_study_slots import SLOTS


class EmptySocketPosting(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.FixedVoiceStudies()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.plan = f.pin("panel")
        browser, config = f.begin(self.plan)
        self.folder, self.slot = browser.out, f.slot
        browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        f.receipt(browser)
        trace = [json.loads(line) for line in (self.folder / "trace.jsonl").read_bytes().splitlines()]
        silence = funding.read(self.folder / "meter.json")
        silence.update(termination="caller_hangup", llm_nusd=0, model_usage={"input_tokens": 0, "output_tokens": 0, "complete": True})
        units = silence["speech_billing"]
        units.update(samples_per_connection=[0], rounded_seconds=0, submitted_tts_characters=0, regular_nusd=0, buffered_nusd=0,
                     dob_recovery_submissions=[])
        units["request_meters"]["stt"][0]["samples"] = units["request_meters"]["tts"][0]["characters"] = 0
        trace[2]["events"] = []
        trace[-1].update(deepcopy(silence))
        trace.extend([{"kind": "stopped", "session_id": SESSION.removeprefix("interactive-voice-"), "reason": "caller_hangup"},
                      {"kind": "bank_audit", "events": []}, {"kind": "exploratory_db_diff", "changes": {}},
                      {"kind": "usage", "reserved_input_samples": 0, "reserved_tts_characters": 0}])
        atomic_lines(self.folder / "trace.jsonl", trace)
        funding.save(self.folder / "meter.json", silence)
        funding.save(self.folder / "speech.json", {"matches": [], "live_stt_segments": []})
        media = np.zeros((4096, 2), dtype=np.int16)
        media[32:120, 0] = 4000
        sf.write(self.folder / "audio.flac", media, 48000, subtype="PCM_16")
        funding.save(self.folder / "browser.json", {"channels": ["caller browser input", "remote after production render gain"],
            "sample_rate": 48000, "first_frame": 0, "end_frame": 4096, "capture_gaps": [], "render_onsets": [],
            "inputs": [{"source_id": "one", "source_sha256": f.identity, "start_frame": 32, "end_frame": 120}]})
        usage = official()
        listener = next(r for r in usage["request_meters"] if r["endpoint"] == "listen")
        listener.update(processed_seconds="0.0", provider_cost_usd="0.00024")
        usage.update(requests=1, requests_by_endpoint={"listen": 1}, request_meters=[listener], stt_seconds=0,
                     actual_processed_seconds="0.0", tts_characters=0, stt_connection_seconds=["0.0"], tts_connection_characters=[],
                     provider_cost_usd="0.00024", request_set_sha256=sha256(listener["fingerprint"].encode()).hexdigest())
        f.reader.observe_usage.return_value = usage
        f.reader.observe_balance.side_effect = [balance(CLOSE, "9.99975834")]
        held = funding.reconcile(f.root, f.ledger, self.folder, f.reader, batch=self.slot.batch)
        self.assertTrue(empty.candidate(held))
        funding.save(self.folder / "result.json", {"passed": False})
        funding.save(self.folder / "source-integrity.json", {"after_plan_sha256": funding.plan_sha256(config)})

    def test_automatic_effective_bill_uses_actual_positive_debit_and_preserves_original(self):
        f, folder, slot = self.f, self.folder, self.slot
        fixed = (folder / "settlement.json").read_bytes()
        with empty.combined_adapter():
            bill = study.finish_billing(f.root, f.ledger, folder, slot, 0)
            self.assertTrue(study.completed(f.root, f.ledger, slot))
            study.check_predecessors(f.root, f.ledger, SLOTS["panel"][1])
        self.assertEqual((bill["openai_nusd"], bill["deepgram_nusd"], bill["provider_processed_seconds"]), (0, 241_660, "0.0"))
        self.assertEqual((bill["request_total_nusd"], bill["posting_difference_nusd"], bill["tolerance_nusd"]), (240_000, 1_660, 5_011))
        self.assertFalse(bill["posted_speak_request"])
        self.assertEqual((folder / "settlement.json").read_bytes(), fixed)
        archive = f.root / "public"
        shutil.copytree(folder, archive / slot.batch)
        funding.save(archive / "plan.json", self.plan)
        with patch.object(study, "grade_call", return_value={"passed": False}):
            report = empty.review(archive, "panel")
        self.assertEqual((report["settled"], report["passed"], report["rows"][0]["settlement_basis"]), (1, 0, empty.RULE))

    def test_recovery_releases_funds_once_even_after_export_fails(self):
        f, slot, folder = self.f, self.slot, self.folder
        with patch.object(f.ledger, "export", side_effect=RuntimeError("synthetic crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                empty.apply_locked(f.root, f.ledger, slot)
        self.assertFalse((folder / empty.SUPPLEMENT).exists())
        self.assertEqual(funding.reservation(f.ledger, batch=slot.batch)[1:5], ("settled", 0, 241_660, 0))
        with empty.combined_adapter():
            self.assertEqual(study.finish_billing(f.root, f.ledger, folder, slot, 0)["deepgram_nusd"], 241_660)
            self.assertTrue(study.completed(f.root, f.ledger, slot))

    def test_other_request_or_undocumented_units_or_remote_sound_do_not_settle(self):
        folder, slot = self.folder, self.slot
        usage_file = folder / "001-usage.json"
        prior = funding.read(usage_file)
        for key, val in (("fingerprint", "c" * 64), ("processed_seconds", "0.001"), ("endpoint", "speak")):
            wrong = deepcopy(prior)
            wrong["request_meters"][0][key] = val
            funding.save(usage_file, wrong)
            with self.subTest(key=key), self.assertRaises(ValueError):
                empty.proof(folder, slot.batch)
        funding.save(usage_file, prior)
        right, rate = sf.read(folder / "audio.flac", dtype="int16")
        right[50, 1] = 2500
        sf.write(folder / "audio.flac", right, rate, subtype="PCM_16")
        with self.assertRaisesRegex(ValueError, "remote browser channel"):
            empty.proof(folder, slot.batch)
        self.assertEqual(funding.reservation(self.f.ledger, batch=slot.batch)[1], "reserved")


if __name__ == "__main__":
    unittest.main()
