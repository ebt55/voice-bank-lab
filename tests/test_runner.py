import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from battery.schema import DEV_MIX, FormatError, validate
from runner.budget import Bound, BudgetExceeded, Ledger, ceiling, dollars
from runner.journal import run_batch
from runner.plan import matrix, panel, parity_cases
from tests.scenario_fixtures import card_case

BASE = Path(__file__).resolve().parents[1]


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.here = Path(self.temp.name)
        self.ledger = Ledger(self.here / "spend")

    def test_fixture_confirms_the_latest_of_two_bank_spoken_proposals(self):
        from battery.scenario import load_scenario
        from runner.calls import text_call

        case = load_scenario(BASE / "battery/scenarios/dev/dev-multi-contact-then-dispute.yaml")
        for spoken in (False, True):
            with self.subTest(code_spoken=spoken):
                row, _ = text_call(case, {"readback_decision": {"code_spoken": spoken}}, "fake")
                self.assertTrue(row["grade"]["passed"])
                proposals = [e["proposal_id"] for e in row["audit"] if e["kind"] == "proposal"]
                writes = [e for e in row["audit"] if e["kind"] == "state_delta"]
                self.assertEqual([e["action"] for e in writes], ["update_contact", "raise_dispute"])
                self.assertEqual([e["proposal_id"] for e in writes], proposals)
                self.assertEqual(len(set(proposals)), 2)

    def test_full_batch_rejected_atomically_and_global_caps_survive_restart(self):
        ledger = Ledger(self.here / "spend", llm_cap=dollars("0.004"))
        with self.assertRaises(BudgetExceeded):
            ledger.reserve("job", [("a", ceiling()), ("b", ceiling())])
        ledger.reserve("one", [("a", ceiling())])
        with self.assertRaises(BudgetExceeded):
            ledger.reserve("two", [("b", ceiling())])
        ledger.settle("a", Bound(llm=1))
        ledger.reserve("two", [("b", ceiling())])
        with self.assertRaises(ValueError):
            ledger.reserve("two", [("a", Bound())])
        with self.assertRaises(BudgetExceeded):
            Ledger(self.here / "spend").reserve("extra", [("x", Bound(deepgram=dollars(151)))])
        with self.assertRaises(BudgetExceeded):
            Ledger(self.here / "spend").reserve("extra", [("x", Bound(llm=dollars(61)))])

    def test_combined_source_balance_and_conservative_failed_receipt(self):
        ledger = Ledger(self.here / "spend", openai_cap=10000)
        ledger.reserve("one", [("x", Bound(llm=5000, caller_tts=4000))])
        ledger.settle("x", None)
        with self.assertRaises(BudgetExceeded):
            ledger.reserve("two", [("y", Bound(caller_tts=1001))])

    def test_clean_checkout_carries_the_last_known_liability(self):
        folder = self.here / "checkout"
        folder.mkdir()
        (folder / "spend.jsonl").write_text(json.dumps({"batch": "older", "llm_nusd": 9000,
            "deepgram_nusd": 0, "caller_tts_nusd": 500}) + "\n", encoding="utf-8")
        ledger = Ledger(folder, openai_cap=10000)
        with self.assertRaises(BudgetExceeded):
            ledger.reserve("new", [("new-one", Bound(caller_tts=501))])

    def test_killed_process_resumes_without_duplicate_jsonl_or_releasing_lost_spend(self):
        dest = self.here / "run"
        script = (
            "import os,sys\nfrom pathlib import Path\nfrom runner.journal import run_batch\n"
            "from runner.budget import Ledger,Bound\n"
            "out=Path(sys.argv[1]); ledger=Ledger(out.parent/'spend')\n"
            "jobs=[({'id':str(i),'type':'single','subject':'C001','split':'smoke'},'text',1) for i in range(4)]\n"
            "def work(s, meta):\n"
            " if sys.argv[2]=='kill' and s['id']=='1': os._exit(29)\n"
            " return {**meta,'schema':1,'grade':{'passed':True}},Bound(llm=2)\n"
            "run_batch(out,jobs,{'agent_version':'example'},ledger,work,lambda c: Bound(llm=10))\n"
        )
        def run(mode):
            return subprocess.run([sys.executable, "-c", script, str(dest), mode], cwd=BASE, capture_output=True)
        killed = run("kill")
        self.assertEqual(killed.returncode, 29, killed.stderr)
        self.assertEqual(len((dest / "calls.jsonl").read_text().splitlines()), 1)
        for _ in range(2):
            finished = run("resume")
            self.assertEqual(finished.returncode, 0, finished.stderr)
        records = [json.loads(s) for s in (dest / "calls.jsonl").read_text().splitlines()]
        self.assertEqual(len({r["call_id"] for r in records}), 4)
        self.assertEqual(len(records), 4)
        self.assertEqual([r["attempt"] for r in records], [1, 2, 1, 1])
        spend = [json.loads(s) for s in (self.here/"spend/spend.jsonl").read_text().splitlines()]
        self.assertEqual(sum(s["llm_nusd"] for s in spend), 18)
        self.assertEqual(len((dest / "attempts.jsonl").read_text().splitlines()), 1)

    def test_uncertain_provider_never_scores_as_an_agent_failure(self):
        job = ({"id":"fixture","subject":"C001","split":"smoke","type":"single"}, "text", 1)
        def fails(*_):
            raise TimeoutError("injected")
        dest = self.here / "quarantine"
        run_batch(dest, [job], {"agent_version":"example"}, self.ledger, fails, lambda _: Bound(llm=3))
        row = json.loads((dest/"calls.jsonl").read_text())
        self.assertIsNone(row["grade"]["passed"])
        self.assertEqual(row["termination"], "infrastructure")
        self.assertEqual(row["attempt"], 2)
        self.assertEqual(json.loads((self.here/"spend/spend.jsonl").read_text())["llm_nusd"], 6)

    def test_schema_and_reachable_fallback(self):
        example = validate(card_case())
        for mutation in ("unknown", "bad_edge", "wrong_intent", "extra_node", "argument"):
            data = copy.deepcopy(example)
            opening = data["nodes"][data["start"]]
            if mutation == "unknown":
                data["suprise"] = 1
            if mutation == "bad_edge":
                opening["next"] = "absent"
            if mutation == "wrong_intent":
                opening["intent"] = "unknown"
            if mutation == "extra_node":
                data["nodes"]["unreachable"] = {"say":"end","intent":"other"}
            if mutation == "argument":
                opening["control"] = [{"name":"block_card","args":{"account":"x"}}]
            with self.subTest(mutation=mutation), self.assertRaises(FormatError):
                validate(data)

    def test_panel_and_matrix_are_stable(self):
        pack = [{"id":f"dev-test-{category}-{i:03d}", "type":category, "split":"dev"}
                for category,size in DEV_MIX.items() for i in range(size)]
        self.assertEqual(panel(pack, 14), panel(list(reversed(pack)), 14))
        self.assertEqual(len(matrix(pack, "text")), 420)
        self.assertEqual(len(matrix(pack, "audio")), 924)
        self.assertEqual(len(matrix(pack, "serial")), 40)
        self.assertEqual(len(matrix(pack, "sentinel")), 6)
        self.assertEqual(len(parity_cases(pack)), 10)
        self.assertLessEqual(parity_cases(pack), {s["id"] for s, c, r in matrix(pack, "serial")})
