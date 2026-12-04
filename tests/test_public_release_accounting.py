from copy import deepcopy
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Release accounting replays the installed voice transport")

import numpy as np
import soundfile as sf

from runner.budget import SPEECH_METER, SPEECH_TARIFF, speech_cost_nusd
from tools.public_release_accounting import charge, decoded_primary_samples


class PublicReleaseAccountingTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        sf.write(self.folder / "uplink.flac", np.zeros(16000, dtype="int16"), 16000, format="FLAC", subtype="PCM_16")
        primary_id = "public-fixture-listen"
        self.listener = sha256(primary_id.encode()).hexdigest()
        self.speaker = sha256(b"public-fixture-speak").hexdigest()
        self.ticket = "voice-" + "a" * 32
        self.session = "fixture-peer"
        self.meter = {"termination": "peer_disconnected", "speech_billing": {
            **SPEECH_TARIFF, "meter": SPEECH_METER, "complete": False, "samples_per_connection": [16000],
            "rounded_seconds": 1, "submitted_tts_characters": 50, "regular_nusd": speech_cost_nusd(1, 50),
            "buffered_nusd": speech_cost_nusd(1, 50, margin=True),
            "dob_recovery_submissions": [{"primary_request_id": primary_id, "secondary_request_id": None,
                "model": SPEECH_TARIFF["stt_model"], "region": SPEECH_TARIFF["endpoint"], "outcome": "provider_error",
                "submitted_samples": 0, "rounded_seconds": 0}],
            "request_meters": {"stt": [{"fingerprint": self.listener, "samples": 16000}],
                               "tts": [{"fingerprint": self.speaker, "characters": 50}]}}}
        self.trace = [
            {"kind": "session_started", "session_id": self.session}, {"kind": "budget_reserved", "ticket": self.ticket},
            {"kind": "agent_text", "turn_id": 1}, {"kind": "tts_stream", "turn_id": 1, "starts": 1, "stops": 1, "samples": 120},
            {"kind": "stopped", "session_id": self.session, "reason": "peer_disconnected"},
            {"kind": "exploratory_billing", **deepcopy(self.meter)},
        ]
        common = {"project_fingerprint": "public-fixture", "precision_usd": "0.01", "balance_resolution_usd": "0.00000001"}
        self.opening = {**common, "total_usd": "1.00000", "utc": "2026-12-01T00:00:00Z"}
        self.closing = {**common, "total_usd": "0.99835", "utc": "2026-12-01T00:00:25Z"}
        self.ended = "2026-12-01T00:00:20Z"
        self.usage = {"project_fingerprint": common["project_fingerprint"], "status": "complete", "missing_fields": {},
                      "requests": 2, "requests_by_endpoint": {"listen": 1, "speak": 1}, "unexpected_endpoints": 0,
                      "stt_seconds": 1, "actual_processed_seconds": "1.000", "stt_connection_seconds": ["1.000"],
                      "tts_characters": 50, "tts_connection_characters": [50], "provider_cost_usd": "0.00165",
                      "start_utc": self.opening["utc"], "end_utc": self.closing["utc"],
                      "request_set_sha256": sha256("\n".join(sorted((self.listener, self.speaker))).encode()).hexdigest(),
                      "request_meters": [
                          {"fingerprint": self.listener, "endpoint": "listen", "processed_seconds": "1.000", "provider_cost_usd": "0.00015"},
                          {"fingerprint": self.speaker, "endpoint": "speak", "characters": 50, "provider_cost_usd": "0.00150"},
                      ]}

    def check_charge(self, *, usage=None, closing=None):
        return charge(self.folder, self.trace, self.meter, self.ticket, self.opening, closing or self.closing,
                      usage or self.usage, self.ended)

    def test_zero_submissions_retain_the_existing_exact_posted_debit_check(self):
        self.assertEqual(self.check_charge()["debit_nusd"], 1_650_000)
        self.assertFalse(self.meter["speech_billing"]["complete"])

    def test_secondary_audio_connection_or_different_primary_cannot_settle(self):
        for key, value in (("submitted_samples", 1), ("rounded_seconds", 1), ("secondary_request_id", "second-socket"),
                           ("primary_request_id", "unrelated-primary")):
            meter, trace = deepcopy(self.meter), deepcopy(self.trace)
            meter["speech_billing"]["dob_recovery_submissions"][0][key] = value
            trace[-1]["speech_billing"] = meter["speech_billing"]
            with self.subTest(key=key):
                self.assertIsNone(decoded_primary_samples(self.folder, trace, meter, self.ticket))

    def test_unknown_official_socket_or_unexplained_debit_cannot_settle(self):
        unrelated = deepcopy(self.usage)
        unrelated["request_meters"][0]["fingerprint"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.check_charge(usage=unrelated)
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.check_charge(closing={**self.closing, "total_usd": "0.99000"})
