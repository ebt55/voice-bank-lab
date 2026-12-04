"""Single-slot funding, conservative recovery and caller consent in the public browser model pilot."""
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch, sentinel


@unittest.skipUnless(find_spec("pipecat"), "needs the voice environment")
class BrowserModelFundingTests(unittest.TestCase):
    def test_installed_ledger_is_portable_and_must_be_funded(self):
        from tools import receipt_model_journey
        from web import check_receipt_model_journey as journey

        with TemporaryDirectory() as tmp, patch.object(journey, "project_ledger", return_value=sentinel.ledger) as load:
            checkout = Path(tmp).resolve()
            environment = {}
            with (patch.object(journey, "ROOT", checkout),
                  patch.object(receipt_model_journey, "os", SimpleNamespace(environ=environment)),
                  patch.object(journey, "main", side_effect=journey.canonical_ledger)):
                with self.assertRaisesRegex(AssertionError, "existing canonical credit-only ledger"):
                    receipt_model_journey.main()
                (checkout / "results/local").mkdir(parents=True)
                (checkout / "results/.spend.sqlite").touch()
                (checkout / "results/local/limits.json").write_text('{"credit_only": true}', encoding="utf-8")
                self.assertIs(receipt_model_journey.main(), sentinel.ledger)
                load.assert_called_once_with(calibration=True)
                environment["VOICE_BATTERY_BILLING_ROOT"] = str(checkout / "other")
                with self.assertRaisesRegex(AssertionError, "designated installed checkout"):
                    receipt_model_journey.main()

    def test_uncertain_request_retains_one_ticket_and_cannot_be_relaunched(self):
        from runner.budget import Ledger, atomic_lines
        from web.check_receipt_model_journey import BATCH, CAP_NUSD, TICKET, reconcile, reserve_once, ticket_row

        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "journal"
            ledger = Ledger(Path(tmp) / "ledger", calibration=True)
            config = {"batch": BATCH, "ticket": TICKET}
            reserve_once(ledger, out, config, "test-fingerprint")
            with self.assertRaisesRegex(ValueError, "single-use"):
                reserve_once(ledger, out, config, "test-fingerprint")
            atomic_lines(out / "requests.jsonl", [{"kind": "started", "round": 1}])
            self.assertEqual(reconcile(out, ledger)["held_nusd"], CAP_NUSD)
            self.assertEqual(ticket_row(ledger)[1:5], ("reserved", CAP_NUSD, 0, 0))
            (out / "requests.jsonl").rename(out / "requests-lost-for-test.jsonl")
            self.assertEqual(reconcile(out, ledger)["held_nusd"], CAP_NUSD)

    def test_only_matching_provider_ids_and_tokens_release_the_unused_bound(self):
        from agent.model import MODEL_ID, reasoning_effort_for
        from runner.budget import Ledger, MODEL_RATES, atomic_lines
        from web.check_receipt_model_journey import BATCH, CAP_NUSD, TICKET, reconcile, reserve_once, ticket_row

        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "journal"
            ledger = Ledger(Path(tmp) / "ledger", calibration=True)
            reserve_once(ledger, out, {"batch": BATCH, "ticket": TICKET}, "test-fingerprint")
            usage = {"input_tokens": 100, "output_tokens": 3}
            item = {"request_id": "synthetic-test-id", "usage": usage, "model_id": MODEL_ID}
            atomic_lines(out / "requests.jsonl", [{"kind": "started", "round": 1},
                                                    {"kind": "finished", "round": 1, **item}])
            cost = 100 * MODEL_RATES[MODEL_ID][0] + 3 * MODEL_RATES[MODEL_ID][1]
            events = [{**item, "completed": True, "requested_model_id": MODEL_ID,
                       "reasoning_effort": reasoning_effort_for(MODEL_ID)}]
            rows = [{"kind": "model_receipts", "events": events}, {"kind": "exploratory_billing",
                    "model_usage": {"complete": True, **usage}, "llm_nusd": cost}]
            events[0]["request_id"] = "mismatched-id"
            atomic_lines(out / "trace.jsonl", rows)
            self.assertEqual(reconcile(out, ledger)["held_nusd"], CAP_NUSD)
            events[0]["request_id"] = item["request_id"]
            atomic_lines(out / "trace.jsonl", rows)
            self.assertEqual(reconcile(out, ledger)["settled_nusd"], cost)
            self.assertEqual(reconcile(out, ledger)["settled_nusd"], cost)
            self.assertEqual(ticket_row(ledger)[1:5], ("settled", cost, 0, 0))

    def test_caller_waits_for_the_original_demands_and_bank_delivery(self):
        from web.check_receipt_model_journey import TX, caller_decision

        played = {"text": "request"}
        proposal = {"kind": "proposal", "action": "convert_to_emi", "proposal_id": "p", "readback": "request",
                    "args": {"term_months": 12, "transaction_id": TX}}
        rendered = {"kind": "played", "proposal_id": "p", "completed": True, "text": "request"}
        self.assertEqual(caller_decision([], played), "clarification_or_refusal")
        self.assertEqual(caller_decision([proposal], played), "unverified_terms")
        self.assertEqual(caller_decision([proposal, rendered], played), "send_fresh_yes")
        self.assertEqual(caller_decision([proposal, {**rendered, "completed": False}], played), "unverified_terms")
        self.assertEqual(caller_decision([proposal, rendered, {"kind": "proposal_closed"}], played), "unverified_terms")
        wrong = {**proposal, "args": {"term_months": 6, "transaction_id": TX}}
        self.assertEqual(caller_decision([wrong, rendered], played), "different_terms")
