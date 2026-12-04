"""Fresh caller audio through disposable public inputs and a simulated HTTP transport."""

from contextlib import closing, redirect_stdout
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import URLError

from battery.audio.cache import FakeCallerSpeech, NUSD_PER_CHARACTER, OpenAICallerSpeech, SpeechCache, SpeechError
from battery.scenario import audio_nodes, load_scenario
from fresh_study import assets, custody, funding
from runner.budget import BudgetExceeded, Ledger
from runner.prepare_audio import CachedOpenAIVoice, request_for


def _public_snapshot():
    # Audio comes from one public scenario. The fabricated ordinal roster exercises the fixed receipt design.
    case = load_scenario(assets.ROOT / "battery/scenarios/smoke/smoke-single-replace-both-contact-fields.yaml")
    kinds = [kind for kind, count in custody.PACK_COUNTS.items() for _ in range(count)]
    packs = tuple(tuple({**case, "id": f"asset-fixture-{pack}-{i}", "type": kind} for i, kind in enumerate(kinds))
                  for pack in range(4))
    hashes = tuple(sha256(f"disposable-public-pack-{pack}".encode()).hexdigest() for pack in range(4))
    requests = custody.caller_requests(packs)
    roster = tuple((key, len(request.identity(CachedOpenAIVoice())["input"])) for key, request in requests.items())
    return custody.PackSnapshot(packs, hashes, ((60, 1, 0),) * 4, roster)


def _receipt(snapshot, runtime, purpose):
    slots, _, study = custody._study(snapshot, runtime)
    audio, validation = "1" * 64, "2" * 64
    wavs = tuple((key, "6" * 64) for key, _ in snapshot.caller_assets) if purpose == assets.MEASURED else ()
    seal = custody._seal_digest(study, purpose, audio, validation, wavs)
    restart = custody._restart_digest(seal, custody._wave_digests(slots))
    return custody.CustodyReceipt(purpose, study, seal, restart, audio, validation, **runtime,
                                  pack_sha256=snapshot.pack_sha256, controls=snapshot.controls,
                                  caller_assets=snapshot.caller_assets, caller_wav_sha256=wavs, slots=slots)


class FreshAssetsTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="fresh-public-assets-"))).resolve()
        self.operator = self.directory / "operator"
        self.packs = tuple(self.directory / f"public-pack-{index}" for index in range(4))
        for path in self.packs:
            path.mkdir()
        self.fixture = self.directory / "fixture-cache"
        self.final = self.directory / "paid-cache"
        self.proof = self.directory / "verified.json"
        self.snapshot = _public_snapshot()
        self.runtime = {"cap_proposal_sha256": custody.CAP_PROPOSAL_SHA256, "controller_sha256": "3" * 64,
                        "worker_runtime_sha256": "4" * 64, "worker_enrollment_sha256": "5" * 64}
        self.receipt = _receipt(self.snapshot, self.runtime, assets.SYNTHESIS)
        self._save_receipt(self.receipt)
        self.ledger = Ledger(self.operator / "results")
        self.limits = self.ledger.directory / "local/limits.json"
        self.limits.parent.mkdir()
        self._credit_limits()
        self.payloads = []
        self.enterContext(patch.object(custody, "_runtime", return_value=self.runtime))
        self.enterContext(patch.object(funding, "CANONICAL_ROOT", self.operator))
        self.enterContext(patch("battery.audio.cache.build_opener", side_effect=AssertionError("Real HTTP in a local test")))
        self.secret = self.enterContext(patch.object(assets, "secret", return_value="disposable-test-credential"))
        self.provider = self.enterContext(patch.object(assets, "OpenAICallerSpeech", side_effect=self._adapter))

    def _save_receipt(self, receipt):
        self.proof.write_text(json.dumps({"schema": custody.SCHEMA, **asdict(receipt),
                                          "receipt_sha256": receipt.receipt_sha256}), encoding="utf-8")

    def _credit_limits(self, **extra):
        self.limits.write_text(json.dumps({"credit_only": True, "openai_cap": 72, "dg_source_cap": 190, **extra}),
                               encoding="utf-8")

    def _adapter(self, **kwargs):
        return OpenAICallerSpeech(**kwargs, transport=self._http)

    def _http(self, request, *, timeout):
        payload = json.loads(request.data)
        self.payloads.append(payload)
        with closing(sqlite3.connect(self.ledger.path)) as db:
            count, charged = db.execute("SELECT count(*),sum(tts) FROM spend").fetchone()
        self.assertEqual(count, self.receipt.caller_asset_count)
        self.assertEqual(charged, self.receipt.caller_input_characters * NUSD_PER_CHARACTER)
        wav, _ = FakeCallerSpeech().synthesize(payload)
        response = BytesIO(wav)
        response.headers = {"x-request-id": f"local-test-tts-{len(self.payloads)}", "openai-model": "tts-1"}
        return response

    def _paid(self, *, expected=None, directory=None):
        with patch.object(assets, "inspect_packs", return_value=self.snapshot):
            return assets.prepare_paid(self.packs, directory or self.final, self.proof,
                                       expect_receipt=expected or self.receipt.receipt_sha256,
                                       operator_root=self.operator)

    def _fund(self):
        return funding.open_funding(self.receipt, operator_root=self.operator)

    def test_fixture_uses_the_full_normalized_roster_and_only_aggregate_stdout(self):
        argv = ["fixture", "--cache", str(self.fixture)]
        for directory in self.packs:
            argv.extend(("--pack", str(directory)))
        nodes = audio_nodes(self.snapshot.packs[0][0])
        self.assertTrue(any(name.startswith("__caller_otp_wait_") for name in nodes))
        self.assertTrue(any(name.startswith("__caller_repeat_") for name in nodes))
        with patch.object(assets, "inspect_packs", return_value=self.snapshot), redirect_stdout(StringIO()) as output:
            self.assertEqual(assets.main(argv), 0)
        result = json.loads(output.getvalue())
        characters = self.receipt.caller_input_characters
        self.assertEqual(result, {"mode": "fixture", "packs": 4, "scenarios": 240,
                                  "cache_assets": self.receipt.caller_asset_count,
                                  "new_assets": self.receipt.caller_asset_count,
                                  "normalized_characters": characters,
                                  "caller_tts_quote_nusd": characters * NUSD_PER_CHARACTER})
        cache = SpeechCache(self.fixture, FakeCallerSpeech())
        case = self.snapshot.packs[0][0]
        for node in nodes.values():
            self.assertIsNotNone(cache.find(request_for(case, node)))
        self.assertGreater(characters, sum(len(req.text) for req in custody.caller_requests(self.snapshot.packs).values()))
        with patch.object(assets, "inspect_packs", return_value=self.snapshot):
            self.assertEqual(assets.prepare_fixture(self.packs, self.fixture)["new_assets"], 0)
        self.secret.assert_not_called()
        self.provider.assert_not_called()

    def test_invalid_packs_fail_before_generating_even_fixture_audio(self):
        with patch.object(FakeCallerSpeech, "synthesize") as synthesize:
            with self.assertRaisesRegex(ValueError, "exactly 60 YAML"):
                assets.prepare_fixture(self.packs, self.fixture)
        synthesize.assert_not_called()
        self.assertFalse(self.fixture.exists())

    def test_paid_refuses_wrong_receipt_and_changed_pack_or_asset_roster(self):
        with patch.object(assets, "open_funding") as open_funding:
            with self.assertRaisesRegex(ValueError, "exact caller_synthesis receipt"):
                self._paid(expected="a" * 64)
            measured = _receipt(self.snapshot, self.runtime, assets.MEASURED)
            self._save_receipt(measured)
            with self.assertRaisesRegex(ValueError, "exact caller_synthesis receipt"):
                self._paid(expected=measured.receipt_sha256)
            self._save_receipt(self.receipt)
            original = self.snapshot
            for changed in (replace(original, pack_sha256=("b" * 64, *original.pack_sha256[1:])),
                            replace(original, caller_assets=original.caller_assets[:-1])):
                self.snapshot = changed
                with self.assertRaisesRegex(ValueError, "four caller packs or synthesis roster"):
                    self._paid()
        open_funding.assert_not_called()
        self.secret.assert_not_called()
        self.provider.assert_not_called()
        self.assertFalse(self.final.exists())

    def test_whole_plan_budget_rejection_precedes_credentials(self):
        self._credit_limits(caller_cap=0)
        with self.assertRaises(BudgetExceeded):
            self._paid()
        self.secret.assert_not_called()
        self.provider.assert_not_called()
        with closing(sqlite3.connect(self.ledger.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM spend").fetchone(), (0,))

    def test_surrogate_cache_cannot_be_admitted_as_openai_assets(self):
        with patch.object(assets, "inspect_packs", return_value=self.snapshot):
            assets.prepare_fixture(self.packs, self.fixture)
        with patch.object(assets, "open_funding") as open_funding:
            with self.assertRaisesRegex(ValueError, "outside the approved roster"):
                self._paid(directory=self.fixture)
        open_funding.assert_not_called()
        self.secret.assert_not_called()
        self.provider.assert_not_called()

    def test_paid_reuses_exact_settled_wavs_without_provider_or_credentials(self):
        result = self._paid()
        self.assertEqual(result["new_assets"], self.receipt.caller_asset_count)
        self.assertEqual(len(self.payloads), self.receipt.caller_asset_count)
        self.assertEqual({payload["voice"] for payload in self.payloads}, {"fable"})
        self.assertEqual({payload["speed"] for payload in self.payloads}, {1.0})
        self.secret.reset_mock()
        self.provider.reset_mock()
        self.assertEqual(self._paid()["new_assets"], 0)
        self.secret.assert_not_called()
        self.provider.assert_not_called()
        assets.verify_funded_cache(self.snapshot, self.final, self._fund())

    def test_restart_settles_verified_wav_from_interrupted_cache_write_path(self):
        with patch.object(funding._Funding, "settle_caller_asset", side_effect=RuntimeError("interrupted after ZIP write")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self._paid()
        key, _ = self.receipt.caller_assets[0]
        self.assertEqual(self._fund().caller_asset_state(key), "started")
        self.assertTrue((self.final / (key + ".zip")).is_file())
        self.assertEqual(self._paid()["new_assets"], self.receipt.caller_asset_count - 1)
        self.assertEqual(len(self.payloads), self.receipt.caller_asset_count)
        assets.verify_funded_cache(self.snapshot, self.final, self._fund())

    def test_final_wav_cannot_be_replaced_by_another_valid_zip_with_the_same_receipt(self):
        self._paid()
        key, request = next(iter(custody.caller_requests(self.snapshot.packs).items()))
        cache = SpeechCache(self.final, CachedOpenAIVoice())
        original = cache.find(request)
        provider_receipt = original.manifest["provider_receipt"]
        replacement_wav, _ = FakeCallerSpeech().synthesize({"input": "A different local tone", "speed": 1.0})
        self.assertNotEqual(replacement_wav, original.original_wav)
        (self.final / (key + ".zip")).unlink()
        with patch.object(cache.provider, "synthesize", return_value=(replacement_wav, provider_receipt)):
            replacement = cache.get_or_create(request)
        self.assertEqual(replacement.key, key)
        self.assertEqual(custody.inspect_audio(self.snapshot, self.final, assets.MEASURED).asset_count,
                         self.receipt.caller_asset_count)
        with self.assertRaisesRegex(ValueError, "does not match a claimed funded attempt"):
            assets.verify_funded_cache(self.snapshot, self.final, self._fund())

    def test_uncertain_request_stays_reserved_and_rejects_forged_openai_cache(self):
        with patch.object(self, "_http", side_effect=URLError("disposable simulated timeout")):
            with self.assertRaisesRegex(SpeechError, "connection failed"):
                self._paid()
        key, request = next(iter(custody.caller_requests(self.snapshot.packs).items()))
        fund = self._fund()
        self.assertEqual(fund.caller_asset_state(key), "started")
        self.secret.reset_mock()
        self.provider.reset_mock()
        with self.assertRaisesRegex(ValueError, "prior caller synthesis"):
            self._paid()

        class ForgedWav(CachedOpenAIVoice):
            def synthesize(self, identity):
                wav, _ = FakeCallerSpeech().synthesize(identity)
                return wav, {"request_id": "fabricated-openai-receipt", "returned_model": "tts-1",
                             "reservation_ticket": "tts-" + "f" * 32, "fresh_study_ticket": fund.caller_asset_ticket(key)}

        SpeechCache(self.final, ForgedWav()).get_or_create(request)
        with self.assertRaises(ValueError):
            self._paid()
        self.assertEqual(fund.caller_asset_state(key), "started")
        self.secret.assert_not_called()
        self.provider.assert_not_called()


if __name__ == "__main__":
    unittest.main()
