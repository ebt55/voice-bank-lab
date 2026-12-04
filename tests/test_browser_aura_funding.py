from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from runner.budget import Ledger
from runner.speech_lease import project_lock
from tools import browser_aura_funding as f


def balance(second,amount):
    return {"utc":f"2026-11-20T00:00:{second:02d}+00:00","project_fingerprint":"test-project",
            "precision_usd":"0.01","total_usd":amount}


START=balance(0,"10")
END=balance(4,"9.997")
KEY=sha256(b"local-test-req").hexdigest()
END_UTC=balance(2,"0")["utc"]
METER={"characters":100,"uncertain":False,"connected_once":True,"stt_seconds":0,"end_utc":END_UTC,
       "tts":[{"fingerprint":KEY,"characters":100}]}


def usage(start=START["utc"],end=END_UTC):
    return {"project_fingerprint":"test-project","start_utc":start,"end_utc":end,"status":"complete",
            "requests":1,"requests_by_endpoint":{"speak":1},"unexpected_endpoints":0,"missing_fields":{},
            "provider_cost_usd":"0.003","stt_seconds":0,"actual_processed_seconds":"0","tts_characters":100,
            "request_set_sha256":sha256(KEY.encode()).hexdigest(),
            "request_meters":[{"fingerprint":KEY,"endpoint":"speak","characters":100,"provider_cost_usd":"0.003"}]}


@contextmanager
def environment():
    with TemporaryDirectory() as tmp:
        root=Path(tmp)
        ledger=Ledger(root/"results",calibration=True)
        with patch.object(f,"_context",return_value=(root,ledger)),patch.object(f,"_speech_key",return_value="offline"):
            yield root,ledger


@contextmanager
def synthetic_provider(tts):
    """Exercise the real funding and ledger code without importing speech SDKs."""
    services = Mock(return_value=(None, tts))
    provider = SimpleNamespace(deepgram_services=services, _request_fingerprint=Mock(return_value=KEY))
    with patch.dict(sys.modules, {"agent.voice.providers": provider}):
        yield services


class AuraFundingTests(unittest.TestCase):
    def test_compare_requires_exact_request_project_and_posted_debit(self):
        self.assertEqual(f.BOUND.deepgram,19_200_000)
        self.assertEqual(f._compare(START,METER,END,usage())["settled_nusd"],3_000_000)
        for update in ({"project_fingerprint":"other"},{"start_utc":END_UTC},{"status":"pending"},{"tts_characters":99},
                       {"request_set_sha256":"wrong"},{"stt_seconds":1},{"requests_by_endpoint":{"listen":1}},
                       {"request_meters":[]},{"provider_cost_usd":"0.004"}):
            with self.subTest(update=update):
                self.assertEqual(f._compare(START,METER,END,{**usage(),**update})["status"],"retained")
        for updated in ({**METER,"uncertain":True},{**METER,"characters":513},{**METER,"tts":[]},
                        {**METER,"tts":[{"fingerprint":None,"characters":100}]}):
            self.assertEqual(f._compare(START,updated,END,usage())["status"],"retained")
        self.assertEqual(f._compare(START,METER,balance(4,"10"),usage())["reason"],"posted_debit_pending")

    def test_exclusive_through_cleanup_and_management_only_recovery(self):
        with environment() as (root,ledger):
            socket=Mock()
            socket.response.headers={"dg-request-id":"local-test-req"}
            tts=Mock(characters_per_connection={socket:100},submitted_characters=100,uncertain=False,connected_once=True)
            reads=[START,balance(3,"10"),END]
            tail={**usage(END_UTC,END["utc"]),"status":"pending","requests":0,"request_meters":[],
                  "requests_by_endpoint":{},"tts_characters":0,"provider_cost_usd":"0",
                  "request_set_sha256":sha256(b"").hexdigest()}
            with patch.object(f.billing,"observe_balance",side_effect=reads), \
                 patch.object(f.billing,"observe_usage",side_effect=[usage(),usage(),tail]), \
                 patch.object(f.billing,"_now",return_value=END_UTC), \
                 synthetic_provider(tts) as providers:
                out=root/"check"
                session=f.open_session(out)
                self.assertEqual(f._ticket(ledger,session.plan),("reserved",19_200_000))
                with self.assertRaises(ValueError),project_lock(ledger):
                    pass
                self.assertIs(session.tts_factory(),tts)
                providers.assert_called_once_with("offline",f.CAPS,capture_source_evidence=True)
                self.assertEqual(session.close()["status"],"retained")
                self.assertEqual(f._ticket(ledger,session.plan),("reserved",19_200_000))
                self.assertEqual(f._read(out/"funding","meter.json"),METER)
                self.assertTrue(f.recover(out)["charges_settled"])
                self.assertEqual(f._ticket(ledger,session.plan),("settled",3_000_000))
                self.assertEqual(f.recover(out)["settled_nusd"],3_000_000)
                providers.assert_called_once()

    def test_offered_but_unmetered_adapter_retains_and_unoffered_failure_clears(self):
        with environment() as (root,ledger):
            with patch.object(f.billing,"observe_balance",side_effect=ValueError("offline")):
                with self.assertRaises(ValueError):
                    f.open_session(root/"failed")
            with project_lock(ledger,exclusive=True):
                self.assertEqual(f._ticket(ledger,f._read(root/"failed/funding","plan.json")),("settled",0))
            with patch.object(f.billing,"observe_balance",side_effect=[START,END]),patch.object(f.billing,"observe_usage",return_value=usage()), \
                 synthetic_provider(Mock(submitted_characters=0,uncertain=False,connected_once=False,
                                         characters_per_connection={})):
                session=f.open_session(root/"fresh")
                session.tts_factory()
                self.assertEqual(session.close()["status"],"retained")
                self.assertEqual(f._ticket(ledger,session.plan),("reserved",19_200_000))
