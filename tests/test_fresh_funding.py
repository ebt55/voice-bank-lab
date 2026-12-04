from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from battery.audio.cache import FakeCallerSpeech, SpeechAsset, SpeechRequest, _json_bytes
from battery.audio.pcm import PCM
from fresh_study import custody, funding
from runner.budget import Bound, BudgetExceeded, Ledger, SPEECH_METER, SPEECH_TARIFF, prepaid_ticket, speech_cost_nusd
from runner.prepare_audio import CachedOpenAIVoice


def receipt_for(asset_key, chars, *, wav=None):
    kinds = [kind for kind, count in custody.PACK_COUNTS.items() for _ in range(count)]
    slots = tuple(custody.FreshSlot(i, *position, kinds[position[2] - 1])
                  for i, position in enumerate(custody.SCHEDULE, 1))
    material = {"pack_sha256": tuple(str(i) * 64 for i in range(1, 5)), "controls": ((60, 1, 0),) * 4,
                "caller_assets": ((asset_key, chars),), "slots": custody._slot_rows(slots),
                "cap_proposal_sha256": custody.CAP_PROPOSAL_SHA256, "controller_sha256": "a" * 64,
                "worker_runtime_sha256": "b" * 64, "worker_enrollment_sha256": "c" * 64}
    study = custody._study_digest(material)
    purpose, wavs = ("caller_synthesis", ()) if wav is None else ("conversations", ((asset_key, wav),))
    audio, validation = "d" * 64, "e" * 64
    seal = custody._seal_digest(study, purpose, audio, validation, wavs)
    restart = custody._restart_digest(seal, custody._wave_digests(slots))
    return custody.CustodyReceipt(purpose, study, seal, restart, audio, validation,
                                  caller_wav_sha256=wavs, **{**material, "slots": slots})


def balance(amount="100", timestamp="2026-12-04T00:00:00+00:00"):
    return {"total_usd": str(amount), "balance_resolution_usd": "0.00000001", "utc": timestamp,
            "project_fingerprint": "disposable-project"}


def terminal_record(grant, kind, *, verified=True):
    event = {"request_id": f"model-{grant.slot}", "response_id": f"resp_{grant.slot}", "model_id": "gpt-6-luna",
             "provider_api": "responses", "cached_input_tokens": 0, "cache_write_tokens": 0, "completed": True,
             "usage": {"input_tokens": 100, "output_tokens": 25}}
    stt, tts = f"{2 * grant.slot:064x}", f"{2 * grant.slot + 1:064x}"
    meter = {**SPEECH_TARIFF, "meter": SPEECH_METER, "complete": verified, "samples_per_connection": [16000],
             "rounded_seconds": 1, "submitted_tts_characters": 20, "regular_nusd": speech_cost_nusd(1, 20),
             "buffered_nusd": speech_cost_nusd(1, 20, margin=True), "request_meters": {
                 "stt": [{"fingerprint": stt, "samples": 16000}], "tts": [{"fingerprint": tts, "characters": 20}]}}
    return {**grant.metadata, "type": kind, "transport": "direct_pcm", "origin": "synthetic", "termination": "completed",
            "grade": {"passed": False}, "model_events": [{**event, "requested_model_id": "gpt-6-luna", "reasoning_effort": "none"}],
            "provider_receipts": [event], "model_usage": {**event["usage"], "complete": True}, "llm_nusd": 22_500,
            "speech_billing": meter}


class FreshFundingTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="fresh-funding-fixture-"))).resolve()
        self.ledger = Ledger(self.root / "results")
        self.limits = self.root / "results/local/limits.json"
        self.limits.parent.mkdir()
        self.limits.write_text(json.dumps({"credit_only": True, "openai_cap": 72, "dg_source_cap": 190}), encoding="utf-8")
        self.enterContext(patch.object(funding, "CANONICAL_ROOT", self.root))
        self.opening = self.enterContext(patch.object(funding.billing, "observe_balance", return_value=balance()))
        self.usage = self.enterContext(patch.object(funding.billing, "observe_usage", side_effect=AssertionError("Fixture only")))
        self.request = SpeechRequest("Public disposable audio fixture.").identity(CachedOpenAIVoice())
        self.key = sha256(_json_bytes(self.request)).hexdigest()
        self.wav = FakeCallerSpeech().synthesize(self.request)[0]
        self.wav_digest = sha256(self.wav).hexdigest()
        self.synthesis = receipt_for(self.key, len(self.request["input"]))
        self.final = receipt_for(self.key, len(self.request["input"]), wav=self.wav_digest)

    def _asset(self, grant):
        provider = {"request_id": "disposable-request", "reservation_ticket": "disposable-native-ticket",
                    "returned_model": "tts-1", "fresh_study_ticket": grant.ticket}
        return SpeechAsset(self.key, self.wav, PCM.from_wav(self.wav), {"key": self.key, "request": self.request,
                           "wav_sha256": self.wav_digest, "provider_receipt": provider})

    def _pay_caller(self):
        gate = funding.open_funding(self.synthesis)
        gate.reserve_caller_assets()
        with gate.claim_caller_asset(self.key) as grant:
            asset = self._asset(grant)
            gate.record_caller_wav(grant, self.wav_digest, asset.manifest["provider_receipt"])
        funding.open_funding(self.synthesis).settle_caller_asset(asset)
        return funding.open_funding(self.final)

    def test_caller_gate_requires_both_proofs_and_exact_paid_asset(self):
        before = self.ledger.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "custody receipt"):
            funding.open_funding(True)
        with self.assertRaisesRegex(ValueError, "Custody receipt bindings"):
            funding.open_funding(replace(self.synthesis, restart_sha256="4" * 64))
        with self.assertRaisesRegex(ValueError, "original funding ledger"):
            funding.open_funding(self.final)
        gate = funding.open_funding(self.synthesis)
        self.assertEqual(self.ledger.path.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "final-audio restart"):
            gate.reserve_wave(1)
        gate.reserve_caller_assets()
        gate.reserve_caller_assets()
        with gate.claim_caller_asset(self.key) as grant:
            asset = self._asset(grant)
            with self.assertRaisesRegex(ValueError, "claimed funded attempt"):
                gate.verify_caller_asset(asset)
            gate.record_caller_wav(grant, self.wav_digest, asset.manifest["provider_receipt"])
            with self.assertRaisesRegex(ValueError, "already started"):
                with funding.open_funding(self.synthesis).claim_caller_asset(self.key):
                    self.fail("A started synthesis ticket cannot reach the provider twice")
        altered = replace(asset, manifest={**asset.manifest, "provider_receipt": {
            **asset.manifest["provider_receipt"], "reservation_ticket": "different-native-ticket"}})
        with self.assertRaisesRegex(ValueError, "claimed funded attempt"):
            gate.verify_caller_asset(altered)
        gate.settle_caller_asset(asset)
        gate.settle_caller_asset(asset)
        self.assertEqual(gate.caller_asset_state(self.key), "settled")
        different_audio = receipt_for(self.key, len(self.request["input"]), wav="9" * 64)
        with self.assertRaisesRegex(ValueError, "final custody WAVs"):
            funding.open_funding(different_audio).reserve_wave(1)
        self.opening.assert_not_called()

    def test_full_wave_is_atomic_under_combined_credit_and_concurrent_restarts(self):
        gate = self._pay_caller()
        self.ledger.reserve("fresh-study-20261204-v1-existing-hold", [("local-held-exposure", Bound(deepgram=58_000_000_000))])
        with self.assertRaisesRegex(BudgetExceeded, "combined allowance"):
            gate.reserve_wave(1)
        self.opening.assert_not_called()
        with closing(self.ledger._db()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fresh_funding_wave").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM spend").fetchone(), (2,))
        # Test-only canonical evidence releases the simulated prior exposure after settlement.
        self.ledger.settle("local-held-exposure", Bound())
        limits = self.limits.read_bytes()
        self.limits.write_text(json.dumps({**json.loads(limits), "llm_cap": 0}), encoding="utf-8")
        with self.assertRaisesRegex(BudgetExceeded, "llm cap"):
            gate.reserve_wave(1)
        self.opening.assert_not_called()
        self.limits.write_bytes(limits)
        self.opening.return_value = balance("0.01")
        with self.assertRaisesRegex(BudgetExceeded, "official available speech credit"):
            gate.reserve_wave(1)
        with closing(self.ledger._db()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM spend").fetchone(), (2,))
        self.ledger.reserve("historical-unreconciled-audio", [("outside-hold", Bound(deepgram=120_000_000_000))])
        self.opening.return_value = balance()
        with self.assertRaisesRegex(BudgetExceeded, "outstanding holds"):
            gate.reserve_wave(1)
        self.ledger.settle("outside-hold", Bound())
        self.opening.reset_mock()
        self.opening.return_value = balance()

        def attempt():
            try:
                return funding.open_funding(self.final).reserve_wave(1)
            except ValueError as exc:
                self.assertIn("billing observation", str(exc))
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            reservations = list(pool.map(lambda _: attempt(), range(2)))
        wave = gate.reserve_wave(1)
        self.assertEqual(wave.count, 148)
        self.assertIn(wave, reservations)
        self.opening.assert_called_once()
        with closing(self.ledger._db()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fresh_funding_attempt WHERE batch LIKE '%-wave-01'").fetchone(), (148,))
        self.assertEqual(gate.call_status(wave, 1), "reserved")
        self.assertGreater(gate.slot_billing(1)["deepgram_held"], 0)
        self.assertEqual(sum(gate.slot_billing(149).values()), 0)

    def test_actual_infrastructure_only_and_no_replay_of_ambiguous_claim(self):
        gate = self._pay_caller()
        wave = gate.reserve_wave(1)
        with self.assertRaises(ConnectionError):
            with gate.claim_call(wave, 1) as first:
                self.assertEqual(prepaid_ticket(first.metadata), first.ticket)
                raise ConnectionError("local simulated link loss")
        resumed = funding.open_funding(self.final)
        self.assertEqual(resumed.call_status(wave, 1), "infrastructure")
        failed = {**first.metadata, "termination": "infrastructure", "grade": {"passed": None}}
        self.assertFalse(resumed.verify_saved_call(wave, 1, 1, failed))
        resumed.record_saved_call(wave, 1, 1, failed)
        self.assertTrue(resumed.verify_saved_call(wave, 1, 1, failed))
        replacement = {**failed, "speech_billing": {"complete": True}}
        self.assertFalse(resumed.verify_saved_call(wave, 1, 1, replacement))
        with self.assertRaisesRegex(ValueError, "witnessed provider failure"):
            resumed.record_saved_call(wave, 1, 1, replacement)
        resumed.reserve_retry(wave, 1)
        resumed.reserve_retry(wave, 1)
        self.assertEqual(resumed.slot_billing(1)["openai_held"], 2 * first.bound.llm)
        self.assertEqual(resumed.call_status(wave, 1, 2), "reserved")
        with resumed.claim_call(wave, 2) as interrupted:
            pass  # Process disappears after claiming, with no terminal record.
        self.assertEqual(funding.open_funding(self.final).call_status(wave, 2), "started")
        with self.assertRaisesRegex(ValueError, "already started"):
            with resumed.claim_call(wave, 2):
                self.fail("An ambiguous started attempt must not dispatch again")
        with self.assertRaisesRegex(ValueError, "transient provider failure"):
            resumed.reserve_retry(wave, 2)
        stub = {**interrupted.metadata, "termination": "infrastructure", "grade": {"passed": None}}
        with self.assertRaisesRegex(ValueError, "witnessed provider failure"):
            resumed.record_saved_call(wave, 2, 1, stub)
        with resumed.claim_call(wave, 3) as grant:
            row = terminal_record(grant, self.final.slots[2].type)
        resumed.record_saved_call(wave, 3, 1, row)
        self.assertTrue(resumed.verify_saved_call(wave, 3, 1, row))
        self.assertFalse(resumed.verify_saved_call(wave, 3, 1, {**row, "grade": {"passed": True}}))
        with self.assertRaisesRegex(ValueError, "transient provider failure"):
            resumed.reserve_retry(wave, 3)
        with resumed.claim_call(wave, 4) as grant:
            terminal = {**terminal_record(grant, self.final.slots[3].type),
                        "termination": "infrastructure", "grade": {"passed": None}}
            resumed.record_call(grant, terminal)
        resumed.record_saved_call(wave, 4, 1, terminal)
        self.assertEqual(resumed.call_status(wave, 4), "recorded")
        with self.assertRaisesRegex(ValueError, "transient provider failure"):
            resumed.reserve_retry(wave, 4)

    def test_mismatched_socket_retains_full_wave_and_exact_settlement_replays(self):
        gate = self._pay_caller()
        # A single quartet covers the same reconciliation path without 148 disposable receipts.
        with patch.object(funding, "_DESIGN_WAVES", (funding._DESIGN_WAVES[0][:4],)):
            self.assertEqual(gate.wave_status(funding.WaveAdmission(1, 1, 4)), "unreserved")
            with self.assertRaisesRegex(ValueError, "enrolled design"):
                gate.wave_status(funding.WaveAdmission(1, 2, 4))
            wave = gate.reserve_wave(1)
            self.assertEqual(gate.wave_status(wave), "open")
            meter_ids = []
            for ordinal in range(1, 5):
                with gate.claim_call(wave, ordinal) as grant:
                    row = terminal_record(grant, self.final.slots[ordinal - 1].type)
                    gate.record_call(grant, row)
                meter_ids.extend(item["fingerprint"] for meters in row["speech_billing"]["request_meters"].values() for item in meters)
            with patch.object(funding, "_now", return_value="2026-12-04T00:00:10+00:00"):
                gate.finish_wave(wave)
            self.assertEqual(gate.wave_status(wave), "ready")
            posted = speech_cost_nusd(1, 20) * 4
            self.opening.return_value = balance(100 - Decimal(posted) / 10**9, "2026-12-04T00:00:20+00:00")
            self.usage.side_effect = None
            units = {"status": "complete", "project_fingerprint": "disposable-project", "start_utc": "2026-12-04T00:00:00+00:00",
                     "end_utc": "2026-12-04T00:00:10+00:00", "requests": 8, "requests_by_endpoint": {"listen": 4, "speak": 4},
                     "stt_seconds": 4, "actual_processed_seconds": "4", "tts_characters": 80, "stt_connection_seconds": ["1"] * 4,
                     "tts_connection_characters": [20] * 4, "provider_cost_usd": str(Decimal(posted) / 10**9)}
            self.usage.return_value = {**units, "request_meters": [{"fingerprint": item} for item in [*meter_ids[:-1], "a" * 64]]}
            before = gate.slot_billing(1)
            self.assertEqual(gate.settle_wave(wave)["status"], "retained")
            self.assertEqual(gate.wave_status(wave), "ready")
            self.assertEqual(gate.slot_billing(1), before)
            self.usage.return_value = {**units, "request_meters": [{"fingerprint": item} for item in meter_ids]}
            confirmed = gate.settle_wave(wave)
            self.assertEqual(confirmed, {"status": "posted", "speech_nusd": posted, "model_nusd": 90_000})
            self.assertEqual(funding.open_funding(self.final).settle_wave(wave), confirmed)
            self.assertEqual(gate.wave_status(wave), "posted")
            self.assertEqual(self.opening.call_count, 3)
            self.assertEqual(self.usage.call_count, 2)
            self.assertEqual(gate.slot_billing(1), {"openai_held": 0, "deepgram_held": 0, "openai_settled": 22_500,
                                                    "deepgram_settled": posted // 4})
            with closing(self.ledger._db()) as db:
                db.execute("UPDATE spend SET reserved_llm=0 WHERE batch LIKE '%-wave-01'")
            with self.assertRaisesRegex(ValueError, "exact whole-wave reservation"):
                gate.wave_status(wave)
