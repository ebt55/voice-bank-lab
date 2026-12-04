from contextlib import closing
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(find_spec("pipecat"), "Needs the pinned voice environment")
class CardSuffixRecognitionTests(unittest.TestCase):
    def setUp(self):
        from battery.audio.pcm import PCM
        from runner.budget import Bound, Ledger
        from tools import card_suffix_recognition

        self.probe = card_suffix_recognition
        pause = patch.object(self.probe, "sleep")
        pause.start()
        self.addCleanup(pause.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "recognition"
        # The first, pre-fix attempt stopped with just this empty directory.
        (self.output / "canonical-readback").mkdir(parents=True)
        self.ledger = Ledger(self.root / "results", calibration=True)
        self.case = ("canonical-readback", "fixture-source", PCM(bytes(32000), 16000), Bound(deepgram=200000))
        self.opening = dict(utc="2026-11-26T18:00:00+00:00", total_usd="1", project_fingerprint="local")
        self.closing = dict(self.opening, total_usd="0.9999", utc="2026-11-26T18:00:03+00:00")
        self.end = "2026-11-26T18:00:02+00:00"
        rid = sha256(b"fixture-request").hexdigest()
        self.usage = dict(status="complete", request_set_sha256=sha256(rid.encode()).hexdigest(),
                          tts_characters=0, requests_by_endpoint={"listen": 1}, start_utc=self.opening["utc"],
                          end_utc=self.end, stt_connection_seconds=["1"], project_fingerprint="local",
                          provider_cost_usd="0.0001")

    def run_case(self):
        self.probe.run_case(self.root, self.ledger, None, self.output, self.case)

    def charges(self):
        with closing(sqlite3.connect(self.ledger.path)) as db:
            return db.execute("select state,dg from spend order by rowid").fetchall()

    def test_native_lock_order_empty_directory_resume_and_no_repeat(self):
        from runner.speech_lease import project_lock

        def recognized(client, data):
            self.assertEqual(self.charges(), [("reserved", 200000)])
            with self.assertRaises(ValueError), project_lock(self.ledger):
                pass
            return {"words": [{"word": "fixture"}], "transcript": "fixture", "duration": 1,
                    "provider_audio_sha256": sha256(data).hexdigest(), "stt_request_ids": ["fixture-request"]}

        with patch.object(self.probe, "recognize", side_effect=recognized) as dispatch, \
             patch.object(self.probe.management, "_now", return_value=self.end), \
             patch.object(self.probe.management, "observe_balance", side_effect=[self.opening, self.closing]), \
             patch.object(self.probe.management, "observe_usage", return_value=self.usage):
            self.run_case()
            self.run_case()
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(self.charges(), [("settled", 100000)])

    def test_known_unused_preflight_released_uncertain_dispatch_retained(self):
        with patch.object(self.probe.management, "observe_balance", side_effect=ValueError("preflight")):
            with self.assertRaisesRegex(ValueError, "preflight"):
                self.run_case()
        self.assertEqual(self.charges(), [("settled", 0)])
        dispatch = Mock(side_effect=OSError("lost receipt"))
        with patch.object(self.probe, "recognize", dispatch), \
             patch.object(self.probe.management, "observe_balance", side_effect=[self.opening, self.closing]), \
             patch.object(self.probe.management, "observe_usage", return_value=self.usage):
            with self.assertRaisesRegex(OSError, "lost receipt"):
                self.run_case()
            with self.assertRaisesRegex(ValueError, "already have been sent"):
                self.run_case()
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(self.charges(), [("settled", 0), ("reserved", 200000)])

    def test_anchored_recovery_refuses_other_traffic_and_never_resends(self):
        funding = self.root / "funding"
        funding.mkdir()
        (funding/"billing.json").write_text(json.dumps(dict(status="matched",charges_settled=True,observation="001")))
        anchor = dict(self.opening, utc="2026-11-26T17:59:50+00:00")
        (funding/"001-closing.json").write_text(json.dumps(anchor))
        recovered = dict(self.usage, requests=1, missing_fields={}, start_utc=anchor["utc"], end_utc=self.closing["utc"],
                         request_meters=[dict(endpoint="listen",fingerprint=sha256(b"fixture-request").hexdigest(),
                                              processed_seconds="1", provider_cost_usd="0.0001")])
        result = {"words":[{"word":"fixture"}],"transcript":"fixture","duration":1,
                  "provider_audio_sha256":sha256(self.case[2].wav()).hexdigest(),"stt_request_ids":["fixture-request"]}
        with patch.object(self.probe, "recognize", return_value=result) as posted, \
             patch.object(self.probe, "close_probe", side_effect=ValueError("first window pending")), \
             patch.object(self.probe.management,"observe_balance",side_effect=[self.opening]+[self.closing]*3), \
             patch.object(self.probe.management,"observe_usage",side_effect=[self.usage,dict(recovered,requests=2),recovered]):
            with self.assertRaisesRegex(ValueError,"first window pending"):
                self.run_case()
            with self.assertRaisesRegex(ValueError,"No unique"):
                self.run_case()
            self.assertEqual(self.charges(), [("reserved",200000)])
            self.run_case()
            self.run_case()
        self.assertEqual(posted.call_count,1)
        self.assertEqual(self.charges(), [("settled",100000)])
