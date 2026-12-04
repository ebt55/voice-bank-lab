import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from runner import deepgram_billing as billing
from runner.trial_stages import classify_stages


class BillingObservations(unittest.TestCase):
    def test_archived_rotation_and_posted_bill_cover_every_attempt(self):
        path = Path(__file__).resolve().parents[1]/"docs/evidence/natural-callers"
        data=json.loads((path/"repaired-pilot-billing.json").read_text())
        meta=json.loads((path/"acoustic-recheck-summary.json").read_text())
        archive=path/"acoustic-recheck-journal.zip"
        self.assertEqual(sha256(archive.read_bytes()).hexdigest(),meta["archive_sha256"])
        with ZipFile(archive) as files:
            rows=[json.loads(r) for r in files.read("calls.jsonl").splitlines()]
            calls=[r for r in rows if r.get("condition")=="clean"]
            old,=[p for p in files.namelist() if p.startswith("infrastructure-replay/") and p.endswith("/calls.jsonl")]
            first=json.loads(files.read(old))
            retry,=[r for r in calls if r["call_id"]==first["call_id"]]
            self.assertEqual((first["attempt"],retry["attempt"]), (1,2))
            self.assertTrue(first["grade"]["passed"] and retry["grade"]["passed"])
            self.assertEqual(len(calls),13)
            attempts=[*calls,first]
        charges=[r["speech_billing"] for r in attempts]
        actual=data["usage"]
        self.assertEqual(sorted(r["submitted_tts_characters"] for r in charges), actual["tts_connection_characters"])
        samples=sorted(n for r in charges for n in r["samples_per_connection"])
        observed=sorted(map(Decimal,actual["stt_connection_seconds"]))
        self.assertEqual(len(samples),len(observed))
        self.assertTrue(all(value<=Decimal(sample)/16000+Decimal(".001") for value,sample in zip(observed,samples)))
        debit=Decimal(data["opening"]["total_usd"])-Decimal(data["closing"]["total_usd"])
        self.assertLess(abs(debit-Decimal(actual["provider_cost_usd"])), Decimal(".01"))
        self.assertEqual(debit*10**9,data["settlement"]["console_drop_nusd"])
        self.assertEqual(data["settlement"]["status"],"posted")

    def test_balance_normalizes_units_and_keeps_original_precision(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            reply = {"balances":[{"units":"usd", "amount":"123.45678901234"}, {"units":"USD", "amount":0},
                                 {"units":"minutes", "amount":6}]}
            with patch.object(billing, "_reader", return_value=("project", lambda _: reply)):
                value = billing.observe_balance(root)
            self.assertEqual(value["api_total_usd"], "123.45678901234")
            self.assertEqual(value["total_usd"], "123.456789012")
            saved, = (root/"results/local/billing-observations").glob("*.json")
            self.assertEqual(json.loads(saved.read_text()), value)
            with patch.object(billing, "_reader", return_value=("project", lambda _: {"balances":[{"units":"minutes","amount":2}]})):
                with self.assertRaises(billing.BillingError):
                    billing.observe_balance(root)
            self.assertEqual(len(list(saved.parent.glob("*.json"))), 2)

    def test_request_pages_use_half_open_time_and_actual_processing(self):
        start, end = "2026-11-20T10:00:00.25+00:00", "2026-11-20T11:00:00+00:00"
        inside = "2026-11-20T10:02:00+00:00"
        def row(rid, endpoint, stamp, cost, **extra):
            return {"request_id":rid, "created":stamp, "project_uuid":"project", "path":"/v1/"+endpoint,
                    "response":{"completed":end, "details":{"usd":cost, **extra}}}
        speak = row("third","speak",inside,".005")
        speak["response"]["tts_details"] = {"speech_segments":[{"characters":84},{"characters":20}]}
        pages = [[row("out","listen","2026-11-20T10:00:00Z","3",total_audio=5),
                  row("second","listen",inside,".004",total_audio="2.4")],
                 [speak,row("end","speak",end,".06")],[]]
        def read(endpoint, params):
            return {"page":params["page"], "limit":2, "requests":pages[params["page"]]}
        with TemporaryDirectory() as directory, patch.object(billing,"_reader",return_value=("project",read)):
            result = billing.observe_usage(Path(directory),start,end)
        self.assertEqual((result["requests"],result["actual_processed_seconds"],result["stt_seconds"],
                          result["tts_characters"],result["provider_cost_usd"]), (2,"2.4",3,104,"0.009"))
        self.assertEqual(result["status"],"complete")

    def test_missing_provider_units_are_unavailable(self):
        start, end = map(billing._time, ("2026-11-20T10:00:00Z","2026-11-20T11:00:00Z"))
        row = {"request_id":"x","created":start.isoformat(),"project_uuid":"p","path":"/v1/speak","response":{}}
        value = billing._summarize([row],"p",start,end)
        self.assertEqual(value["status"],"pending")
        self.assertIsNone(value["tts_characters"])
        self.assertIsNone(value["provider_cost_usd"])
        with self.assertRaises(billing.BillingError):
            billing._summarize([row,row],"p",start,end)


class VerificationAttribution(unittest.TestCase):
    def test_archived_name_chain_and_competing_date_fault(self):
        folder = Path(__file__).resolve().parents[1]/"docs/evidence/natural-callers"
        records = [json.loads(x) for x in (folder/"acoustic-calls.jsonl").read_text(encoding="utf-8").splitlines()]
        for i in (7,10):
            with self.subTest(slot=i):
                self.assertTrue(classify_stages(records[i])["stt_name_verification_failure"])
        with self.subTest(reason="both name and DOB differ"):
            self.assertFalse(classify_stages(records[12])["stt_name_verification_failure"])
        source = records[7]
        for e in source["audit"]:
            if e.get("kind") == "tool_call" and e.get("name") == "verify_identity":
                e["args"]["full_name"] = "A different string"
        self.assertFalse(classify_stages(source)["stt_name_verification_failure"])
