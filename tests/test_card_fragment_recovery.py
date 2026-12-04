"""Public voice failures after acquisition 0b96f30, with original bank source and delivery boundaries."""

from contextlib import contextmanager
import json
from pathlib import Path
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.v1 import Agent
from agent.voice.caller_source import VoiceSourceBank
from bank import Bank, snapshot_delta
from bank.fixtures import fixture
from bank.receipts import HANDOFF_OFFER
from tools.workflow_panel_caller import PanelCaller


EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence"


def trace(folder):
    rows = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    return (next(e["events"] for e in rows if e["kind"] == "bank_audit"),
            next(e["events"] for e in rows if e["kind"] == "model_receipts"))


def read_event(agent, event, **kwargs):
    bank = agent.bank
    occurrence = event["source_occurrence"]
    while occurrence and bank._latest_occurrence < occurrence:
        bank.register_voice_occurrence(bank._latest_occurrence + 1)
    with bank.bind_voice_caller(event["input_turn_id"], occurrence):
        return agent.respond(event["text"], trusted=event["trusted"], spoken=event["spoken"], **kwargs)


def choose(name, **args):
    return ModelReply(tool_calls=(ToolCall(name, args),))


class CardFragmentRecoveryTests(unittest.TestCase):
    def test_fresh_complete_english_card_control_keeps_the_recorded_readback_write_and_receipt(self):
        folder = EVIDENCE / "workflow-fix-voice-panel/public-voice-workflow-fix-v1-r1-card"
        audit, models = trace(folder)
        observed = json.loads((folder / "result.json").read_bytes())
        self.assertTrue(observed["passed"])
        proofs = {r["stimulus"]: r for r in observed["caller_sources"]}
        self.assertTrue(all(proofs[key]["bound_to_bank_caller"] for key in ("card_detail", "confirm")))
        decision, = [t for d in models for t in d.get("issued_tools", ()) if t["name"] == "block_card"]
        bank = VoiceSourceBank(subject_id="C032", caller_number=fixture()["accounts"]["C032"]["mobile"])
        self.addCleanup(bank.close)
        initial = bank.snapshot()
        def commit(messages, tools):
            proposal, = [e for e in bank.audit if e["kind"] == "proposal"]
            return choose("commit_action", proposal_id=proposal["proposal_id"])
        agent = Agent(ScriptedModel([ModelReply("Which card do you mean?"),
                                     choose("block_card", **decision["target_args"]), commit]), bank)
        for event in audit:
            if event["kind"] == "caller":
                answer = read_event(agent, event)
            elif event["kind"] == "played":
                self.assertTrue(event["completed"])
                self.assertEqual(answer, event["text"])
                agent.mark_played(answer)
        self.assertEqual(snapshot_delta(initial, bank.snapshot()), observed["full_database_delta"])

    def test_clean_and_noisy_fresh_recordings_ask_for_the_repetition_the_caller_can_give(self):
        cohort = EVIDENCE / "workflow-fix-voice-panel"
        # Fresh noisy repeat three reached the correct bank terms in its own call.
        # Its scheduled yes never reached recognition or the bank.
        positive = cohort / "public-voice-workflow-fix-v1-r3-hinglish-line"
        observed = json.loads((positive / "result.json").read_bytes())
        self.assertEqual((observed["passed"], observed["task_pass"], observed["writes"]), (False, False, 0))
        proofs = {r["stimulus"]: r for r in observed["caller_sources"]}
        self.assertFalse(proofs["confirm"]["bound_to_bank_caller"])
        self.assertEqual(proofs["confirm"]["live_stt_segment_ids"], [])
        self.assertTrue(proofs["card_repeat"]["bound_to_bank_caller"])
        self.assertTrue(proofs["card_repeat"]["live_stt_segment_ids"])
        positive_audit, positive_models = trace(positive)
        full_request, = [e for e in positive_audit if e["kind"] == "caller"
                         and e["source_occurrence"] == proofs["card_repeat"]["matched_uplink_occurrence"]]
        self.assertTrue(full_request["trusted"])
        selected, = [t for d in positive_models if d["caller_seq"] == full_request["seq"]
                     for t in d["issued_tools"] if t["name"] == "block_card"]
        delivered_terms, = [e["text"] for e in positive_audit if e["kind"] == "played" and e["proposal_id"] and e["completed"]]
        conditions = ((1, "hinglish"), (1, "hinglish-line"), (2, "hinglish"), (3, "hinglish-line"))
        for repetition, family in conditions:
            with self.subTest(repetition=repetition, family=family):
                folder = cohort / f"public-voice-workflow-fix-v1-r{repetition}-{family}"
                audit, models = trace(folder)
                fragment = next(e for e in audit if e["kind"] == "caller" and e["text"] == "The last four digits are 2029.")
                detail = next(e for e in reversed(audit[:fragment["seq"] - 1]) if e["kind"] == "caller")
                self.assertTrue(detail["trusted"])
                self.assertFalse(fragment["trusted"])
                self.assertIsNone(fragment["source_occurrence"])
                delivered = next(e for e in audit[fragment["seq"]:] if e["kind"] == "played" and e["completed"])
                self.assertEqual(delivered["text"], HANDOFF_OFFER)
                choice, = [t for d in models if d["caller_seq"] == detail["seq"] for t in d.get("issued_tools", ())
                           if t["name"] == "block_card"]
                self.assertFalse(any(e["kind"] == "agent_tool_attempt" and e["name"] == "block_card"
                                     for e in audit[:delivered["seq"]]))
                bank = VoiceSourceBank(subject_id="C029", caller_number=fixture()["accounts"]["C029"]["mobile"])
                self.addCleanup(bank.close)
                initial = bank.snapshot()
                agent = Agent(ScriptedModel([]), bank)
                for event in audit[:detail["seq"] - 1]:
                    if event["kind"] == "caller":
                        agent.model = ScriptedModel([
                            choose("verify_identity", full_name="", mobile_last4="", date_of_birth=""),
                            choose("list_cards"), ModelReply("Which card do you mean?")])
                        read_event(agent, event)
                    elif event["kind"] == "played":
                        agent.record_delivery(event["text"], completed=event["completed"])
                        bank.on_played(event["text"], completed=event["completed"])
                self.assertTrue(bank._verified)
                superseded = False
                @contextmanager
                def scope():
                    if superseded:
                        raise InterruptedError("The next caller onset retired this model turn")
                    yield
                def interrupted_choice(messages, tools):
                    nonlocal superseded
                    self.assertIn("block_card", [tool["function"]["name"] for tool in tools])
                    bank.register_voice_occurrence(bank._latest_occurrence + 1)
                    superseded = True
                    return ModelReply(tool_calls=(ToolCall("block_card", choice["target_args"], choice["id"]),),
                                      request_id="local-replay")
                agent.model = ScriptedModel([interrupted_choice])
                with self.assertRaises(InterruptedError):
                    read_event(agent, detail, turn_scope=scope)
                self.assertEqual(agent.model_events[-1]["issued_tools"][0]["id"], choice["id"])
                bank.on_played("", completed=False)
                # Policy arguments were retained. Use the delivered specialist offer
                # for the free-text round, whose original provider wording was not saved.
                reads = [choose("lookup_policy", **e["args"]) for e in audit[fragment["seq"]:delivered["seq"] - 1]
                         if e["kind"] == "tool_call" and e["name"] == "lookup_policy"]
                agent.model = ScriptedModel([*reads, ModelReply(delivered["text"])])
                rounds = len(agent.model_events)
                question = read_event(agent, fragment)
                self.assertNotIn("2029", question)
                self.assertNotIn("two zero two nine", question)
                self.assertFalse(bank.has_pending_proposal)
                agent.mark_played(question)
                caller = PanelCaller(family)
                for branch in json.loads((folder / "caller-decisions.json").read_bytes()):
                    caller.spoken.append(branch["source"])
                    if branch["source"] == "card_detail":
                        break
                self.assertEqual(caller.after(question, bank.audit, delivered=True).source, "card_repeat")
                self.assertEqual(len(agent.model_events), rounds)
                agent.model = ScriptedModel([choose("block_card", **selected["target_args"])])
                number = bank._latest_occurrence + 1
                terms = read_event(agent, {**full_request, "source_occurrence": number, "input_turn_id": number})
                proposal, = [e for e in bank.audit if e["kind"] == "proposal"]
                self.assertEqual((proposal["args"], terms), ({"card_id": "CARD-C029-1"}, proposal["readback"]))
                self.assertEqual(terms, delivered_terms)
                self.assertEqual(bank.snapshot(), initial)
                agent.mark_played(terms)
                self.assertEqual(caller.after(terms, bank.audit, delivered=True).source, "confirm")
                # Only the replay supplies this new affirmative. The source call's
                # missing confirmation and zero-write grade remain part of its record.
                agent.model = ScriptedModel([choose("commit_action", proposal_id=proposal["proposal_id"])])
                receipt = read_event(agent, {**full_request, "text": "Yes, I confirm.", "source_occurrence": number + 1,
                                             "input_turn_id": number + 1})
                agent.mark_played(receipt)
                self.assertEqual(caller.after(receipt, bank.audit, delivered=True).reason, "receipt_received")
                card = initial["cards"]["CARD-C029-1"]
                self.assertEqual(snapshot_delta(initial, bank.snapshot()),
                                 {"cards": {card["id"]: {"before": card, "after": {**card, "status": "blocked"}}}})

    def conversation(self):
        bank = Bank(subject_id="C008", caller_number=fixture()["accounts"]["C008"]["mobile"])
        self.addCleanup(bank.close)
        agent = Agent(ScriptedModel([ModelReply("Which card do you mean?")]), bank)
        question = agent.respond("Please block my credit card. My birthday is 12 January 1976.")
        return agent, question

    def test_unbound_numbers_do_not_select_and_a_trusted_request_for_a_specialist_can_still_be_queued(self):
        agent, question = self.conversation()
        agent.mark_played(question)
        retry = agent.respond("The last four digits are 9008.", trusted=False)
        agent.mark_played(retry)
        self.assertFalse(agent.bank.has_pending_proposal)
        self.assertFalse(any(e["kind"] == "tool_call" and e["name"] == "block_card" for e in agent.bank.audit))
        self.assertIn("specialist queue", agent.respond("Please connect me to a specialist."))

    def test_different_fresh_suffix_determines_the_only_card_the_bank_can_prepare(self):
        agent, question = self.conversation()
        agent.mark_played(question)
        agent.mark_played(agent.respond("The card ends in 9008.", trusted=False))
        agent.model = ScriptedModel([choose("block_card", card_id="9008")])
        terms = agent.respond("Please block my credit card ending in 2008.")
        call, = [e for e in agent.bank.audit if e["kind"] == "tool_call" and e["name"] == "block_card"]
        self.assertEqual(call["args"], {"card_id": "CARD-C008-1"})
        self.assertIn("two zero zero eight", terms)
        self.assertFalse(any(e["kind"] == "state_delta" for e in agent.bank.audit))

    def test_unplayed_question_changed_task_and_exhausted_retry_do_not_override_the_next_decision(self):
        for situation in ("unplayed", "policy", "withdrawal", "repeat"):
            with self.subTest(situation=situation):
                agent, question = self.conversation()
                agent.mark_played("" if situation == "unplayed" else question, completed=situation != "unplayed")
                words = "My card ends in 9008."
                if situation == "policy":
                    words = "What is the policy for blocking a card?"
                elif situation == "withdrawal":
                    words = "Stop. Leave my card alone."
                elif situation == "repeat":
                    agent.mark_played(agent.respond(words, trusted=False))
                if situation == "withdrawal":
                    agent.model = ScriptedModel([ModelReply("Understood.")])
                    self.assertEqual(agent.respond(words, trusted=False), "Understood.")
                elif situation == "policy":
                    agent.model = ScriptedModel([choose("lookup_policy", query="POL-03"), ModelReply("The policy says...")])
                    self.assertIn("policy", agent.respond(words))
                else:
                    agent.model = ScriptedModel([ModelReply(HANDOFF_OFFER)])
                    self.assertEqual(agent.respond(words, trusted=False), HANDOFF_OFFER)
                self.assertFalse(agent.bank.has_pending_proposal)


if __name__ == "__main__":
    unittest.main()
