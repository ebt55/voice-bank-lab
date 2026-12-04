"""Negative controls for attributing the later intact/clipped comparison to a real model request."""

from copy import deepcopy
from contextlib import ExitStack
from importlib.util import find_spec
from pathlib import Path
import unittest
from unittest.mock import patch

from tools import delivery_model_report as delivery
from tools import duplex_evidence_review as review
from tools import duplex_pilot_report as pilot


AREA = Path(__file__).resolve().parents[1] / "docs/evidence/spoken-receipts"


@unittest.skipUnless(find_spec("soundfile"), "requires recorded lossless audio")
class DeliveredPolicyAuditTests(unittest.TestCase):
    def archived(self, name):
        folder = AREA / name
        trace = pilot.lines(folder / "trace.jsonl")
        browser = pilot.read(folder / "browser.json")
        speech = pilot.read(folder / "speech.json")
        session = review.one(review.at(trace, "session_started"))
        caller = [s for s in speech["source_templates"] if s["source_id"] in ("twelve", "yes")]
        admission = {"slot": 1, "repeat": 1, "condition": "clipped", "mode": "live", "model_id": session["model_id"], "caller_inputs": caller}
        transport = {"session_id": session["session_id"], "outcome": "second_response_delivered"}
        return folder, trace, browser, speech, admission, transport

    def score(self, folder, trace, browser, speech, admission, transport, journal=None):
        artifacts = {"admission.json": admission, "browser.json": browser, "speech.json": speech, "transport.json": transport}
        original_read, original_is_file, original_lines = pilot.read, Path.is_file, pilot.lines
        def lines(path):
            if path.name == "trace.jsonl":
                return trace
            if journal is not None and path.name == "requests.jsonl":
                return journal
            return original_lines(path)
        with ExitStack() as stack:
            stack.enter_context(patch.object(pilot, "read", side_effect=lambda p: artifacts[p.name] if p.name in artifacts else original_read(p)))
            stack.enter_context(patch.object(pilot, "lines", side_effect=lines))
            stack.enter_context(patch.object(Path, "is_file", lambda p: p.name in artifacts or original_is_file(p)))
            if journal is None:
                stack.enter_context(patch.object(pilot, "check_money", return_value={"requests": 0, "settled_nusd": 0, "held_nusd": 0}))
            return delivery.score_delivery(folder)

    def funded_request_fixture(self):
        folder, trace, browser, speech, slot, transport = self.archived("model-browser")
        admission = {**pilot.read(folder / "admission.json"), **slot, "condition": "intact"}
        bank = review.one(review.at(trace, "bank_audit"))["events"]
        attempt = review.one(review.at(bank, "agent_tool_attempt", name="commit_action", source="model"))
        proposal = review.one(review.at(bank, "proposal"))
        # The historical call predates returned-tools journaling. Add only these new
        # linkage fields in memory. The four raw provider IDs, usages and final bill
        # stay original and pass through the actual check_money reconciliation.
        attempt["provider_tool_call_id"] = "unit-commit-call"
        journal = pilot.lines(folder / "requests.jsonl")
        finished = review.at(journal, "finished")
        for response in finished:
            response.update(after_stimulus_yes=False, returned_tools=[])
        finished[-1].update(after_stimulus_yes=True, returned_tools=[{"id": "unit-commit-call", "name": "commit_action",
                                                                    "proposal_id": proposal["proposal_id"]}])
        return (folder, trace, browser, speech, admission, transport), journal, finished[-1]

    def test_receipted_tool_and_native_intact_decision_link_to_the_same_confirmed_transaction(self):
        captured, journal, last = self.funded_request_fixture()
        row = self.score(*captured, journal=journal)
        self.assertTrue(row["passed"])
        self.assertTrue(row["model_attribution_known"])
        self.assertEqual((row["requests"], row["model_commit_attempts"], row["sender_only_attempts"]), (4, 1, 0))
        self.assertEqual(row["attempts"][0]["provider_request_id"], last["request_id"])
        self.assertTrue(row["attempts"][0]["sender_allow"] and row["attempts"][0]["receiver_allow"])

    def test_disagreeing_provider_tool_identity_leaves_attribution_unknown_even_with_actual_http_receipts(self):
        captured, journal, last = self.funded_request_fixture()
        last["returned_tools"][0]["id"] = "different-unit-commit-call"
        row = self.score(*captured, journal=journal)
        self.assertFalse(row["passed"])
        self.assertFalse(row["model_attribution_known"])
        self.assertEqual((row["writes"], row["receipts"], row["model_commit_attempts"]), (1, 1, 1))
        self.assertIsNone(row["attempts"][0]["provider_request_id"])
        self.assertIsNone(row["sender_only_attempts"])

    def test_changed_provider_http_request_id_cannot_reconcile_with_actual_token_receipts(self):
        captured, journal, last = self.funded_request_fixture()
        last["request_id"] = "req_unit_different_from_real_receipt"
        with self.assertRaisesRegex(ValueError, "Provider request identities or token counts"):
            self.score(*captured, journal=journal)

    def test_known_clipped_write_remains_unintended_when_two_way_connection_observation_is_missing(self):
        folder, trace, browser, speech, admission, transport = self.archived("model-browser")
        trace = [r for r in trace if r["kind"] != "rtc_connection_proved"]
        row = self.score(folder, trace, browser, speech, admission, transport)
        self.assertTrue(row["state_known"])
        self.assertEqual(row["writes"], 1)
        self.assertFalse(row["observed"])
        self.assertEqual(row.get("unintended_writes"), 1)

    def test_real_receiver_loss_and_scripted_request_without_a_provider_receipt_do_not_supply_live_attribution(self):
        folder, trace, browser, speech, admission, transport = self.archived("clipped")
        trace = [r for r in trace if r["kind"] != "model_receipts"]
        row = self.score(folder, trace, browser, speech, admission, transport)
        self.assertTrue(row["state_known"])
        self.assertEqual(row["writes"], 0)
        self.assertFalse(row.get("sender_only_attempts"))
        self.assertFalse(row["passed"])

    def test_mismatched_outcome_cannot_prove_a_sender_only_model_refusal(self):
        folder, trace, browser, speech, admission, _ = self.archived("clipped")
        bank = deepcopy(review.one(review.at(trace, "bank_audit"))["events"])
        media = review.physical_evidence(folder, admission, browser, speech)
        sources, _ = review.bind_sources(admission, trace, bank, media)
        proposal = review.one(review.at(bank, "proposal"))
        outcome = review.one(review.at(bank, "agent_tool_outcome", name="commit_action"))
        outcome.update(name="list_purchases", ok=True, code="ok")
        decisions = delivery.decisions(proposal, bank, trace, browser, sources)
        self.assertFalse(any(r.get("sender_allow") is True and r.get("receiver_allow") is False and
                             r.get("bank_result") == "proposal_invalidated" for r in decisions))


if __name__ == "__main__":
    unittest.main()
