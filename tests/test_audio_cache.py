from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from hashlib import sha256
import json
from pathlib import Path
import socket
import sqlite3
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from battery.audio.cache import FakeCallerSpeech, InvalidSpeechWav, OpenAICallerSpeech, SpeechCache, SpeechError, SpeechRequest
from battery.audio.pcm import PCM
from battery.audio.speech_text import normalize_caller_text, spoken_date, spoken_digits, spoken_inr
from runner.budget import BudgetExceeded, Ledger


class MockSpeechResponse(BytesIO):
    headers = {"x-request-id": "test-request", "openai-model": "tts-1"}


class AudioCacheTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)
        self.ledger = Ledger(self.directory / "budget")
        offline = patch.object(socket, "create_connection", side_effect=AssertionError("Network in offline test"))
        offline.start()
        self.addCleanup(offline.stop)
        self.request = SpeechRequest("Reference ending in 0041.")

    def test_normalizes_unambiguous_quantities(self):
        actual = normalize_caller_text("  OTP: 0142. On 2026-11-19 I paid INR 1,25,000.50. ठीक है। ")
        self.assertEqual(actual, "OTP: zero one four two. On nineteenth November two thousand twenty-six "
                                 "I paid one lakh twenty-five thousand rupees and fifty paise. ठीक है।")
        self.assertEqual(spoken_digits("+91 0001"), "plus nine one zero zero zero one")
        self.assertEqual(spoken_date("2024-02-29"), "twenty-ninth February two thousand twenty-four")
        self.assertEqual(spoken_inr("1.01"), "one rupee and one paisa")
        self.assertEqual(normalize_caller_text("I paid 500 today."), "I paid 500 today.")
        self.assertEqual(
            normalize_caller_text("Change my mobile to +910000008815."),
            "Change my mobile to plus nine one zero zero zero zero zero zero eight eight one five.",
        )
        self.assertEqual(
            normalize_caller_text("Set my phone to +910000008815 please."),
            "Set my phone to plus nine one zero zero zero zero zero zero eight eight one five please.",
        )
        self.assertEqual(
            normalize_caller_text("+910000008815"),
            "plus nine one zero zero zero zero zero zero eight eight one five",
        )
        with self.assertRaises(ValueError):
            spoken_date("2025-02-29")

    def test_cache_default_fake_is_deterministic_and_detects_corruption(self):
        cache = SpeechCache(self.directory / "default")
        one = cache.get_or_create(self.request)
        two = cache.get_or_create(SpeechRequest("Reference ending in zero zero four one."))
        self.assertEqual(one, two)
        self.assertEqual(one.manifest["request"]["provider"], "synthetic_fixture")
        self.assertEqual(one.pcm_at(48000).samples, one.pcm.samples * 3)
        shifted = cache.get_or_create(SpeechRequest(self.request.text, voice="nova"))
        self.assertNotEqual(one.key, shifted.key)
        (cache.root / f"{one.key}.zip").write_bytes(b"corrupted")
        with self.assertRaisesRegex(SpeechError, "integrity"):
            cache.get_or_create(self.request)

    def test_concurrent_same_line_synthesizes_once(self):
        provider = FakeCallerSpeech()
        cache = SpeechCache(self.directory / "concurrent", provider=provider)
        with patch.object(provider, "synthesize", wraps=provider.synthesize) as synth:
            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(cache.get_or_create, [self.request] * 3))
            self.assertEqual(synth.call_count, 1)
        self.assertEqual(results, [results[0]] * 3)

    def test_live_contract_through_fake_transport_and_real_ledger(self):
        local = SpeechCache(self.directory / "local").get_or_create(self.request)
        transport = Mock(side_effect=[URLError("simulated timeout"), MockSpeechResponse(local.original_wav)])
        provider = OpenAICallerSpeech(api_key="dummy-for-local-test", ledger=self.ledger, transport=transport)
        cache = SpeechCache(self.directory / "remote-contract", provider=provider)
        with self.assertRaisesRegex(SpeechError, "connection failed"):
            cache.get_or_create(self.request)
        self.assertFalse(list(cache.root.glob("*.zip")))

        result = cache.get_or_create(self.request)
        self.assertEqual(result.original_wav, local.original_wav)
        self.assertEqual(cache.get_or_create(self.request), result)
        self.assertEqual(transport.call_count, 2)
        http = transport.call_args.args[0]
        self.assertEqual(http.full_url, "https://api.openai.com/v1/audio/speech")
        self.assertEqual(http.get_method(), "POST")
        self.assertEqual(json.loads(http.data), {
            "model": "tts-1",
            "voice": "alloy",
            "input": "Reference ending in zero zero four one.",
            "speed": 1.0,
            "response_format": "wav",
        })
        self.assertEqual(result.manifest["provider_receipt"]["request_id"], "test-request")
        with closing(sqlite3.connect(self.ledger.path)) as db:
            rows = db.execute("SELECT ticket, state, tts FROM spend ORDER BY state").fetchall()
        self.assertEqual([row[1] for row in rows], ["reserved", "settled"])
        self.assertNotEqual(rows[0][0], rows[1][0])
        self.assertEqual(rows[1][0], result.manifest["provider_receipt"]["reservation_ticket"])
        self.assertEqual([row[2] for row in rows], [len(json.loads(http.data)["input"]) * 15000] * 2)

    def test_budget_failure_occurs_before_opening_transport(self):
        ledger = Ledger(self.directory / "empty-budget", caller_cap=0)
        transport = Mock(side_effect=AssertionError("Transport reached past budget gate"))
        provider = OpenAICallerSpeech(api_key="dummy-for-local-test", ledger=ledger, transport=transport)
        cache = SpeechCache(self.directory / "capped-cache", provider=provider)
        with self.assertRaises(BudgetExceeded):
            cache.get_or_create(self.request)
        transport.assert_not_called()

    def test_unknown_streaming_lengths_resolve_to_bounded_frames_and_cache_original(self):
        pcm = PCM(b"\x01\x02" * 240, 24000)
        ordinary = pcm.wav()
        # Encoder metadata with an odd-byte padded chunk before the data header.
        raw = bytearray(ordinary[:36] + b"JUNK\x03\0\0\0abc\0" + ordinary[36:])
        for unknown_riff, unknown_data in ((True, True), (False, True), (True, False)):
            struct.pack_into("<I", raw, 4, 0xffffffff if unknown_riff else len(raw) - 8)
            struct.pack_into("<I", raw, 52, 0xffffffff if unknown_data else len(pcm.data))
            self.assertEqual(PCM.from_wav(bytes(raw)), pcm)
        struct.pack_into("<I", raw, 52, 0xffffffff)
        transport = Mock(return_value=MockSpeechResponse(bytes(raw)))
        provider = OpenAICallerSpeech(api_key="fixture", ledger=self.ledger, transport=transport)
        cache = SpeechCache(self.directory / "streamed", provider)
        asset = cache.get_or_create(self.request)
        self.assertEqual(asset.pcm, pcm)
        self.assertEqual(asset.original_wav, bytes(raw))
        self.assertEqual(asset.manifest["wav_sha256"], sha256(raw).hexdigest())
        self.assertEqual(cache.get_or_create(self.request), asset)
        transport.assert_called_once()

    def test_rejects_truncation_and_exposes_only_numeric_or_allowlisted_wav_metadata(self):
        ordinary = PCM(b"\x01\x02" * 240, 24000).wav()
        raw = bytearray(ordinary)
        raw[4:8] = raw[40:44] = b"\xff" * 4
        for data, content_length in [(ordinary[:-2], None), (bytes(raw[:-1]), None),
                                     (bytes(raw[:-2]), len(raw)), (b"private-body", None)]:
            response = MockSpeechResponse(data)
            response.headers = {"Content-Type":"private-header-value"}
            if content_length:
                response.headers["Content-Length"] = str(content_length)
            service = OpenAICallerSpeech(api_key="fixture", ledger=self.ledger, transport=Mock(return_value=response))
            with self.assertRaises(InvalidSpeechWav) as caught:
                service.synthesize(self.request.identity(service))
            info = caught.exception.wav_info
            self.assertEqual(info["received_bytes"], len(data))
            self.assertEqual(info["http_media_type"], "other")
            self.assertNotIn("private", str(caught.exception))
            if content_length:
                self.assertEqual((info["data_size"], info["rate"], info["bits"]), (0xffffffff, 24000, 16))
        for offset, value in ((20, 3), (22, 0), (32, 4), (34, 12)):
            broken = bytearray(raw)
            struct.pack_into("<H", broken, offset, value)
            with self.assertRaises(ValueError):
                PCM.from_wav(bytes(broken))
