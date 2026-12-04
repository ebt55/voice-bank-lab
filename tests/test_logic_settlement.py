"""Exercise settlement joins and consent evidence with disposable fake journals."""

from contextlib import closing
from copy import deepcopy
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from agent import Agent, ModelReply, ScriptedModel
from agent.model import MODEL_ID, reasoning_effort_for
from battery.scenario import load_scenario
from runner.budget import Bound, Ledger, MODEL_RATES
from runner.calls import TracedBank, regrade, simulation_bank_options, text_call
from runner.journal import run_batch
from tests import test_g1_logic as examples
from tools import g1_logic, logic_settlement
from tools.logic_challenges import challenge_cases


SMOKE = Path(__file__).resolve().parents[1] / "battery/scenarios/smoke/smoke-single-blocked-card-recovered.yaml"
USAGE = {"input_tokens": 11, "output_tokens": 7}
COST = sum(tokens * rate for tokens, rate in zip(USAGE.values(), MODEL_RATES[MODEL_ID], strict=True))


class LogicSettlementTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.ledger = Ledger(self.root / "ledger", calibration=True)
        self.case = load_scenario(SMOKE)
        self.challenge = next(case for case in challenge_cases() if case["id"] == "logic-duplicate-yes")

    def make_journal(self, suite, cases, *, request="test-provider-request", receipt="test-provider-receipt",
                     mode="complete", stop_requested=None):
        path = self.root / suite
        origin = "fake" if suite == "offline" else "synthetic"
        config = {"purpose": "prefreeze_logic_diagnostic", "suite": suite, "origin": origin,
                  "model_id": MODEL_ID, "readback_decision": {"code_spoken": True}}

        def worker(scenario, meta):
            if mode == "retry" and meta["attempt"] == 1:
                raise RuntimeError("Disposable transport fault")
            row, _ = text_call(scenario, meta, "fake")
            if suite == "offline":
                return row, Bound()
            usage = {**USAGE, "complete": True}
            event = {"request_id": request, "receipt_id": receipt, "usage": USAGE, "model_id": MODEL_ID,
                     "requested_model_id": MODEL_ID, "reasoning_effort": reasoning_effort_for(MODEL_ID),
                     "completed": True}
            row.update(model_id=MODEL_ID, model_usage=usage, model_events=[event], llm_nusd=COST)
            if mode == "partial":
                row["termination"] = "desync"
                row["grade"] = regrade(row)
            return row, Bound(llm=COST)

        run_batch(path, [(case, "text", 1) for case in cases], config, self.ledger, worker,
                  lambda _: Bound(llm=0 if suite == "offline" else COST * 2), stop_requested=stop_requested)
        return path

    def test_receipts_retries_and_offline_denominators(self):
        path = self.make_journal("smoke", [self.case], mode="retry")
        offline = self.make_journal("offline", [self.case])
        raw_paths = [self.ledger.path, path / ".run.sqlite", path / "calls.jsonl"]
        input_bytes = [item.read_bytes() for item in raw_paths]
        report = logic_settlement.audit([path / "calls.jsonl", offline], self.ledger.path)
        self.assertEqual([item.read_bytes() for item in raw_paths], input_bytes)
        counts = report["suites"]["smoke"]["totals"]
        self.assertEqual((counts["covered"], counts["passed"], counts["writes"], counts["reconciled_llm_nusd"]), (1, 1, 1, COST))
        self.assertEqual((counts["prior_or_unrecorded_ledger_attempts"], counts["unsettled_ledger_attempts"]), (1, 1))
        self.assertFalse(report["all_planned_paid_covered"])
        self.assertEqual(report["suites"]["offline"]["totals"]["offline"], 1)
        self.assertEqual(report["suites"]["offline"]["totals"]["paid_receipts_matched"], 0)
        paid = report["attempts"][0]
        self.assertFalse(paid["checks"])
        self.assertTrue(all(paid["mutations"][0][key] for key in ("consent", "current_scope", "expected_target")))

    def test_duplicate_ids_invalidate_both_paid_runs(self):
        smoke = self.make_journal("smoke", [self.case])
        challenge = self.make_journal("challenges", [self.challenge])
        report = logic_settlement.audit([smoke, challenge], self.ledger.path)
        self.assertEqual(report["duplicate_provider_ids"], {"request_id": 1, "receipt_id": 1})
        for attempt in report["attempts"]:
            self.assertFalse(attempt["paid_receipts_matched"])
            self.assertFalse(attempt["covered"])
            self.assertEqual(dict(attempt["checks"]), {"duplicate_request_id": 1, "duplicate_receipt_id": 1})

    def test_partial_and_missing_rows_reduce_coverage(self):
        partial = self.make_journal("smoke", [self.case], mode="partial")
        missing = self.make_journal("challenges", [self.challenge], stop_requested=lambda: True)
        report = logic_settlement.audit([partial, missing], self.ledger.path)
        smoke, challenges = (report["suites"][suite]["totals"] for suite in ("smoke", "challenges"))
        self.assertEqual((smoke["partial"], smoke["paid_receipts_matched"], smoke["covered"]), (1, 1, 0))
        self.assertEqual((challenges["planned"], challenges["missing"], challenges["covered"]), (1, 1, 0))

    def test_current_settlement_mismatch_and_speech_charge_are_detected(self):
        path = self.make_journal("smoke", [self.case])
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("UPDATE spend SET llm=llm+1,dg=1")
        result = logic_settlement.audit([path], self.ledger.path)["attempts"][0]
        self.assertEqual(result["checks"], {"unreconciled_attempt": 1, "nonzero_speech_ledger": 1})
        self.assertFalse(result["paid_receipts_matched"])

    def test_wrong_consent_and_otp_use_are_identified_in_trace(self):
        row, _ = text_call(self.case, {"readback_decision": {"code_spoken": True}}, "fake")
        row = deepcopy(row)
        write, = [event for event in row["audit"] if event["kind"] == "state_delta"]
        row["audit"][write["readback_seq"] - 1]["text"] += " Thanks."
        use, = [event for event in row["audit"] if event["kind"] == "otp_used"]
        use["issue"] += 1
        _, checks, trail = logic_settlement.trace_checks(row, self.case, self.case["expected"])
        self.assertFalse(trail[0]["consent"])
        self.assertTrue(trail[0]["current_scope"] and trail[0]["expected_target"])
        self.assertEqual(checks["otp_authorization"], 1)

    def test_g1_cards_have_two_authorized_expected_mutations_despite_empty_diff(self):
        case = next(item for item in g1_logic.scenarios() if item["case"] == "cards")
        block, unblock = examples.actions_for("cards")
        model = ScriptedModel([*examples.identity("cards"), ModelReply("Which debit card?"), block, examples.commit,
                               ModelReply("The card is blocked."), *examples.with_code(unblock)])
        with closing(TracedBank(**simulation_bank_options(case))) as bank:
            row = g1_logic.replay(case, Agent(model, bank, code_spoken_readback=True), bank)
        self.assertEqual(row["db_diff"], {})
        _, checks, writes = logic_settlement.trace_checks(row, case, g1_logic.expectation("cards"))
        self.assertFalse(checks)
        self.assertEqual([write["action"] for write in writes], ["block_card", "unblock_card"])
        self.assertTrue(all(write["expected_target"] for write in writes))


if __name__ == "__main__":
    unittest.main()
