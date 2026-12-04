from collections import Counter
from contextlib import closing, redirect_stderr
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from agent.model import ModelError, OpenAIChatModel
from runner.__main__ import entry
from runner.budget import Bound, BudgetExceeded, Ledger
from runner.journal import run_batch


class RetryReservationTests(unittest.TestCase):
    def test_http_access_failure_stops_dispatch_and_resumes_with_fresh_ticket(self):
        jobs = [({"id":str(i),"split":"smoke","type":"single","subject":"C001"},"text",1) for i in range(3)]
        for status in (401,403,404):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)/"run"
                ledger = Ledger(Path(tmp)/"spend",llm_cap=10)
                provider_error = {"code":"model_not_found","param":"PRIVATE_PARAM","type":"invalid_request_error",
                                  "message":"sensitive input and secret credential"}
                def reject(*args,**kwargs):
                    raise HTTPError("https://example.invalid",status,"secret detail",{},
                                    BytesIO(json.dumps({"error":provider_error}).encode()))
                model = OpenAIChatModel(api_key="fixture",transport=reject)
                executed = []
                def fail(s,meta):
                    executed.append((s["id"],meta["attempt"]))
                    model.complete([],[])
                with self.assertRaisesRegex(ValueError,"dispatch stopped") as caught:
                    run_batch(out,jobs,{},ledger,fail,lambda _:Bound(llm=2))
                self.assertEqual(executed,[("0",1)])
                faults = (out/"attempts.jsonl").read_text()
                diagnostic = json.loads(faults)["provider_diagnostic"]
                self.assertEqual(diagnostic,{"kind":"http","http_status":status,"code":"model_not_found",
                                             "param":"other","type":"invalid_request_error"})
                for secret in ("secret","sensitive","PRIVATE_PARAM"):
                    self.assertNotIn(secret,faults+str(caught.exception))
                self.assertEqual(ledger.balances()["llm"],4)
                self.assertEqual((out/"calls.jsonl").read_text(),"")
                def succeed(s,meta):
                    executed.append((s["id"],meta["attempt"]))
                    return meta, Bound(llm=1)
                self.assertEqual(run_batch(out,jobs,{},ledger,succeed,lambda _:Bound(llm=2)),3)
                self.assertEqual(sorted(executed),[("0",1),("0",2),("1",1),("2",1)])
                self.assertEqual(ledger.balances()["llm"],5)

    def test_repeated_unsupported_request_stops_after_second_attempt(self):
        jobs = [({"id":str(i),"split":"smoke","type":"single","subject":"C001"},"text",1) for i in range(4)]
        error = {"kind":"http","http_status":400,"code":"unsupported_value","param":"reasoning_effort"}
        def fail(*args):
            raise ModelError("discard this free text",diagnostic=error)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/"run"
            ledger = Ledger(Path(tmp)/"spend",llm_cap=10)
            with self.assertRaisesRegex(ValueError,"terminal=1/4"):
                run_batch(out,jobs,{},ledger,fail,lambda _:Bound(llm=2))
            faults = [json.loads(line) for line in (out/"attempts.jsonl").read_text().splitlines()]
            self.assertEqual([(r["job"],r["attempt"],r["provider_diagnostic"]) for r in faults],[(0,1,error),(0,2,error)])
            row = json.loads((out/"calls.jsonl").read_text())
            self.assertEqual((row["grade"]["passed"],row["provider_diagnostic"]),(None,error))
            self.assertEqual(ledger.balances()["llm"],0)

    def test_systemic_rejection_drains_workers_before_returning(self):
        from runner.journal import _provider_fault
        second_started, rejected = Event(), Event()
        def signal(*args):
            result = _provider_fault(*args)
            if result:
                rejected.set()
            return result
        jobs = [({"id":name,"split":"smoke","type":"single","subject":"C001"},"text",1)
                for name in ("rejected","started","planned")]
        def work(case,meta):
            if case["id"] == "rejected":
                self.assertTrue(second_started.wait(5))
                raise ModelError("fixture",diagnostic={"kind":"http","http_status":403})
            self.assertEqual(case["id"],"started")
            second_started.set()
            self.assertTrue(rejected.wait(5))
            return meta,Bound(llm=1)
        with tempfile.TemporaryDirectory() as tmp, patch("runner.journal._provider_fault",side_effect=signal):
            out = Path(tmp)/"run"
            ledger = Ledger(Path(tmp)/"spend",llm_cap=8)
            with self.assertRaisesRegex(ValueError,"terminal=1/3"):
                run_batch(out,jobs,{},ledger,work,lambda _:Bound(llm=2),workers=2)
            self.assertEqual(json.loads((out/"calls.jsonl").read_text())["scenario_id"],"started")
            self.assertEqual(ledger.balances()["llm"],3)

    def test_refused_retry_drains_prepaid_success_before_cli_error(self):
        refused = Event()
        started = Event()
        class SignalLedger(Ledger):
            def reserve(self, batch, tickets):
                try:
                    super().reserve(batch, tickets)
                except BudgetExceeded:
                    refused.set()
                    raise

        executed = []
        def work(scenario, meta):
            executed.append((scenario["id"], meta["attempt"]))
            if scenario["id"] == "fail":
                self.assertTrue(started.wait(5))
                raise ModelError("fixture provider fault")
            started.set()
            self.assertTrue(refused.wait(5), "The other worker must reach its retry refusal first")
            return {**meta, "grade": {"passed": True, "reason": "all_checks_passed"}}, Bound(llm=1)

        jobs = [({"id": name, "type": "single", "subject": "C001", "split": "smoke"}, "text", 1)
                for name in ("fail", "success")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = SignalLedger(root / "cost", llm_cap=4)
            out = root / "batch"
            def run(_args=None):
                return run_batch(out, jobs, {}, ledger, work, lambda _: Bound(llm=2), workers=2)
            errors = StringIO()
            with patch("sys.argv", ["runner", "smoke"]), patch("runner.__main__.main", side_effect=run), redirect_stderr(errors):
                self.assertEqual(entry(), 1)
            self.assertIn("retry_budget_exceeded=1; saved 2/2 records", errors.getvalue())
            rows = [json.loads(line) for line in (out / "calls.jsonl").read_text().splitlines()]
            self.assertEqual([r["grade"]["passed"] for r in rows], [None, True])
            self.assertEqual(rows[0]["grade"]["reason"], "retry_budget_exceeded")
            self.assertEqual(json.loads((out / "attempts.jsonl").read_text())["reason"], "ModelError")
            with closing(sqlite3.connect(ledger.path)) as db:
                self.assertEqual(db.execute("SELECT state,llm FROM spend ORDER BY state").fetchall(),
                                 [("reserved", 2), ("settled", 1)])
            self.assertEqual(run(), 2)
            self.assertEqual(Counter(executed), Counter({("fail", 1): 1, ("success", 1): 1}))
