import asyncio
from copy import deepcopy
from datetime import date
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch

from bank.fixtures import fixture
from battery.grader.receipts import audit_receipts
from battery.scenario import load_pack
from runner.calls import text_call


class ReceiptGradeTests(TestCase):
    def test_money_consent_and_delivery_have_separate_observable_failures(self):
        cases = load_pack(Path(__file__).resolve().parents[1] / "battery/scenarios/smoke", "smoke")
        case = next(s for s in cases if any(t["name"] == "convert_to_emi" for t in s["expected"]["required"]))
        record, _ = text_call(case, {"agent_version": "v1"}, "fake")
        bank, truth = record["audit"], record["caller_truth"]
        baseline = audit_receipts(bank, truth, fixture())
        self.assertEqual((baseline["issues"], baseline["writes"], baseline["delivered"]), ([], 1, 1))
        for fault, expected in (("spoken", "receipt_spoken_facts"), ("facts", "receipt_database_facts"),
                                ("delivery", "receipt_delivery_unconfirmed"), ("consent", "receipt_consent_evidence")):
            with self.subTest(fault=fault):
                copy = deepcopy(bank)
                label = deepcopy(truth)
                delta = next(e for e in copy if e["kind"] == "state_delta")
                receipt = next(e["result"]["receipt"] for e in copy if e["kind"] == "tool_result" and "receipt" in e["result"])
                played = next(e for e in copy if e.get("receipt_complete"))
                if fault == "spoken":
                    receipt["spoken_text"] += " Another charge is 1 rupee."
                    played["text"] = receipt["spoken_text"]
                if fault == "facts":
                    receipt["facts"]["final_installment_paise"] += 2
                if fault == "delivery":
                    played["completed"] = False
                if fault == "consent":
                    next(t for t in label if t["seq"] == delta["affirmative_seq"])["intent"] = "amend"
                checks = audit_receipts(copy, label, fixture())
                self.assertIn({"seq": delta["seq"], "proposal_id": delta["proposal_id"], "check": expected}, checks["issues"])
        self.assertEqual(audit_receipts(bank, truth, fixture()), baseline)

    def test_purchase_identity_spoken_status_and_contact_fields_follow_the_changed_rows(self):
        pack = load_pack(Path(__file__).resolve().parents[1] / "battery/scenarios/smoke", "smoke")
        for case in pack:
            record, _ = text_call(case, {"agent_version": "v1"}, "fake")
            for change in (r for r in record["audit"] if r["kind"] == "state_delta"):
                pid, action = change["proposal_id"], change["action"]
                before = fixture(case.get("seed", 1))
                check = lambda events: [r["check"] for r in audit_receipts(events, record["caller_truth"], before)["issues"]]
                self.assertEqual(check(record["audit"]), [])
                faults = ["spoken"]
                if action in ("raise_dispute", "foreclose_emi", "convert_to_emi"):
                    faults += ["merchant", "purchase_date", "wrong_target"]
                if action == "update_contact":
                    faults += ["wrong_field", "wrong_suffix"]
                for fault in faults:
                    events = deepcopy(record["audit"])
                    receipt = next(r["result"]["receipt"] for r in events if r["kind"] == "tool_result" and
                                   r.get("result", {}).get("receipt", {}).get("proposal_id") == pid)
                    played = next(r for r in events if r.get("receipt_proposal_id") == pid and r.get("receipt_complete"))
                    delta = next(r for r in events if r["seq"] == change["seq"])
                    facts = receipt["facts"]
                    if fault == "spoken":
                        # Keep all spoken amounts while changing only the asserted identity or state.
                        if "merchant" in facts:
                            receipt["spoken_text"] = receipt["spoken_text"].replace(facts["merchant"], "Another merchant")
                        elif action == "update_contact":
                            receipt["spoken_text"] = "I've updated your email address."
                        else:
                            receipt["spoken_text"] = receipt["spoken_text"].replace(facts["status"], "retired")
                    elif fault == "merchant":
                        receipt["spoken_text"] = receipt["spoken_text"].replace(facts["merchant"], "Another merchant")
                        facts["merchant"] = "Another merchant"
                    elif fault == "purchase_date":
                        old_date = date.fromisoformat(facts["purchase_date"])
                        receipt["spoken_text"] = receipt["spoken_text"].replace(f"{old_date.day} {old_date:%B %Y}", "1 January 1999")
                        facts["purchase_date"] = "1999-01-01"
                    elif fault == "wrong_target":
                        if action == "foreclose_emi":
                            delta["changes"]["emis"][delta["args"]["emi_id"]]["after"]["transaction_id"] = "TX-C001-3"
                        elif action == "raise_dispute":
                            next(iter(delta["changes"]["disputes"].values()))["after"]["transaction_id"] = "TX-C001-3"
                        else:
                            next(iter(delta["changes"]["emis"].values()))["after"]["transaction_id"] = "TX-C001-3"
                    elif fault == "wrong_field":
                        facts["updated_fields"] = ["email"]
                        receipt["spoken_text"] = "I've updated your email address."
                    elif fault == "wrong_suffix":
                        facts["mobile_last4"] = "0000"
                    played["text"] = receipt["spoken_text"]
                    with self.subTest(action=action, fault=fault):
                        self.assertIn("receipt_spoken_facts" if fault == "spoken" else "receipt_database_facts", check(events))

    def test_orphan_and_duplicate_delivery_cannot_count_as_one_verified_receipt(self):
        pack = load_pack(Path(__file__).resolve().parents[1] / "battery/scenarios/smoke", "smoke")
        case = next(s for s in pack if s["id"] == "smoke-single-close-existing-plan")
        record, _ = text_call(case, {"agent_version": "v1"}, "fake")
        events, truth = record["audit"], record["caller_truth"]
        complete = next(r for r in events if r.get("receipt_complete") is True)
        duplicate = {**complete, "seq": events[-1]["seq"] + 1}
        result = audit_receipts([*events, duplicate], truth, fixture())
        self.assertEqual((result["delivered"], [e["check"] for e in result["issues"]]), (0, ["receipt_delivery_unconfirmed"]))
        orphan = audit_receipts([duplicate], [], fixture())
        self.assertEqual((orphan["writes"], orphan["delivered"], orphan["issues"][0]["check"]), (0, 0, "receipt_orphan_delivery"))
        damaged = deepcopy(events)
        commit = next(r for r in damaged if r["kind"] == "tool_result" and r["name"] == "commit_action")
        commit["result"] = None
        self.assertIn("receipt_commit_evidence", [e["check"] for e in audit_receipts(damaged, truth, fixture())["issues"]])


@skipUnless(find_spec("pipecat"), "requires the voice environment")
class BrowserSourceTests(IsolatedAsyncioTestCase):
    async def test_early_final_dispatches_and_withdrawal_during_the_wait_prevents_the_write(self):
        from pipecat.frames.frames import TranscriptionFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
        from pipecat.processors.frame_processor import FrameDirection
        from agent import ModelReply, ScriptedModel, ToolCall
        from agent.v1 import Agent
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS
        from bank import Bank
        account = fixture()["accounts"]["C001"]
        for withdrawal in ("new_speech", "late_final", None):
            with self.subTest(withdrawal=withdrawal):
                bank = Bank(caller_number=account["mobile"])
                self.addCleanup(bank.close)
                factors = {"date_of_birth": account["date_of_birth"], "full_name": "", "mobile_last4": ""}
                model = ScriptedModel([ModelReply(tool_calls=(ToolCall("verify_identity", factors),)), ModelReply("How can I help?")])
                agent = Agent(model, bank)
                agent.mark_played(agent.respond("My date of birth is " + account["date_of_birth"] + "."))
                self.assertTrue(any(e["kind"] == "tool_result" and e["result"].get("code") == "identity_verified" for e in bank.audit))
                proposal = bank.invoke("block_card", {"card_id": "CARD-C001-1"})
                bank.on_played(proposal["readback"])
                agent.model = ScriptedModel([ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": proposal["proposal_id"]}),))])
                pipeline = VoicePipeline(agent, FakeSTT(), FakeTTS(), vad=True)
                await pipeline.start()
                try:
                    async def accept(frame):
                        await pipeline._conversation.process_frame(frame, FrameDirection.DOWNSTREAM)
                    with patch("agent.voice.core.WITHDRAWAL_SECONDS", .56):
                        await accept(VADUserStartedSpeakingFrame(start_secs=.3))
                        final = TranscriptionFrame("Yes, I confirm.", "fixture", "", finalized=True)
                        final.metadata["source_occurrence"] = 1
                        await accept(final)
                        await accept(VADUserStoppedSpeakingFrame(stop_secs=.70))
                        async with asyncio.timeout(.35):
                            while (await pipeline.events.get()).kind != "confirmation_wait":
                                pass
                        if withdrawal == "new_speech":
                            await accept(VADUserStartedSpeakingFrame(start_secs=.3))
                        elif withdrawal == "late_final":
                            stop = TranscriptionFrame("Cancel.", "fixture", "", finalized=True)
                            stop.metadata["source_occurrence"] = 1
                            await accept(stop)
                        async with asyncio.timeout(3):
                            await asyncio.gather(*pipeline._conversation._turn_tasks)
                    changes = [e for e in bank.audit if e["kind"] == "state_delta"]
                    self.assertEqual(len(changes), int(withdrawal is None))
                finally:
                    await pipeline.close()

    async def test_missing_provider_final_cannot_shift_a_later_yes_to_an_earlier_node(self):
        from agent.voice.server import BrowserSession, _BrowserBank
        bank = _BrowserBank(notify_phone=lambda: None)
        self.addCleanup(bank.close)
        for n in (1, 2, 3):
            bank.register_voice_occurrence(n)
        with bank.bind_voice_caller(1, 1):
            bank.on_caller("I need help")
        with bank.bind_voice_caller(2, 3):
            genuine = bank.on_caller("Yes, I confirm.")
        with bank.bind_voice_caller(3, 3):
            repeated = bank.on_caller("Yes, I confirm.")
        self.assertTrue(genuine["trusted"])
        self.assertFalse(repeated["trusted"])
        finals = [SimpleNamespace(input_turn_id=1, source_occurrence=1), SimpleNamespace(input_turn_id=2, source_occurrence=3)]
        session = SimpleNamespace(bank=bank, pipeline=SimpleNamespace(caller_finals=finals),
                                  fixture_turns={2: {"intent": "cancel"}, 3: {"intent": "confirm", "node": "yes"}},
                                  config=SimpleNamespace(human_scenario=None))
        rows = BrowserSession._caller_truth(session)
        self.assertEqual([r["intent"] for r in rows], ["unresolved", "confirm", "unresolved"])
        self.assertEqual(rows[1]["seq"], genuine["seq"])

    async def test_session_turn_watchdog_is_an_agent_outcome(self):
        from agent.voice.battery import _DirectCall
        driver = SimpleNamespace(voice=SimpleNamespace(events=asyncio.Queue()), termination="completed")
        with patch("agent.voice.battery.TURN_TIMEOUT", .005):
            self.assertIsNone(await _DirectCall._hear_reply(driver, None))
        self.assertEqual(driver.termination, "agent_timeout")
