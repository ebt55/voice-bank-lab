"""Replay the verified public contact failures and continue through a corrected mobile."""

import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.v1 import Agent
from agent.voice.caller_source import VoiceSourceBank
from bank import Bank
from bank.store import snapshot
from tests.test_conversation_repairs import ROOT, STATE, commit, tool, turn, verify
from tools.branching_voice_panel import CASES, expected_arguments, expected_delta, expected_terms, utterances


CASE = CASES["contact"]
FIRST = expected_arguments(CASE, original=True)
CORRECTED = expected_arguments(CASE)


def events(bank, kind, name=None):
    return [e for e in bank.audit if e["kind"] == kind and (name is None or e.get("name") == name)]


class Superseded(Exception):
    """The archived next acoustic onset retired this model turn before dispatch."""


class ContactWorkflowTests(unittest.TestCase):
    def test_two_recorded_premature_sends_now_reach_the_corrected_sqlite_row_and_receipt(self):
        for repeat in (1, 2):
            with self.subTest(repeat=repeat), TemporaryDirectory() as temp:
                archive = ROOT / "docs/evidence/identity-fix-voice-panel" / f"public-voice-identity-fix-v1-r{repeat}-contact"
                trace = [json.loads(line) for line in (archive / "trace.jsonl").read_bytes().splitlines()]
                audit, = [row["events"] for row in trace if row["kind"] == "bank_audit"]
                callers = [e for e in audit if e["kind"] == "caller"]
                self.assertEqual([e["source_occurrence"] for e in callers], [1, 2, 3, 4])
                self.assertTrue(all(e["trusted"] and e["spoken"] for e in callers))
                self.assertEqual([e["result"]["code"] for e in audit if e["kind"] == "tool_result"],
                                 ["identity_verified", "otp_not_requested"])
                attempted, = [e for e in audit if e["kind"] == "agent_tool_attempt" and e["name"] == "send_otp"]
                self.assertEqual(attempted["caller_seq"], callers[-1]["seq"])
                cut, = [e for e in audit if e["kind"] == "played" and not e["completed"]]
                self.assertTrue(callers[2]["seq"] < cut["seq"] < callers[3]["seq"])

                path = Path(temp) / "bank.sqlite"
                bank = VoiceSourceBank(subject_id=CASE.subject, caller_number=STATE["accounts"][CASE.subject]["mobile"],
                                       db_path=str(path))
                try:
                    def supersede(messages, tools):
                        bank.on_played(cut["text"], completed=False)
                        raise Superseded

                    def original_send(messages, tools):
                        self.assertNotIn("send_otp", {schema["function"]["name"] for schema in tools})
                        return ModelReply(tool_calls=(ToolCall("send_otp", {}, attempted["provider_tool_call_id"]),))

                    agent = Agent(ScriptedModel([
                        verify(CASE.subject), verify(CASE.subject), ModelReply("What mobile number would you like to use?"),
                        supersede, original_send, tool("update_contact", **FIRST),
                        # Exercise the same out-of-order decision even on the correction.
                        tool("send_otp"), tool("update_contact", **CORRECTED), commit,
                    ]), bank)
                    def hear(words, turn_id, occurrence):
                        bank.register_voice_occurrence(occurrence)
                        with bank.bind_voice_caller(turn_id, occurrence):
                            return agent.respond(words)

                    before = bank.snapshot()
                    for index, caller in enumerate(callers, 1):
                        if index == 3:
                            with self.assertRaises(Superseded):
                                hear(caller["text"], caller["input_turn_id"], caller["source_occurrence"])
                        else:
                            answer = hear(caller["text"], caller["input_turn_id"], caller["source_occurrence"])
                            agent.mark_played(answer)
                    self.assertIn("six-digit code", answer)
                    self.assertNotIn(bank.phone_messages[0]["code"], json.dumps(agent.messages))
                    recorded_source = events(bank, "caller")
                    basis, = events(bank, "contact_request_basis")
                    self.assertEqual(basis["source_caller_seqs"], [e["seq"] for e in recorded_source[-2:]])
                    self.assertEqual([(e["name"], e["args"]) for e in events(bank, "tool_call")][1:],
                                     [("update_contact", FIRST), ("send_otp", {})])
                    original_guard, = events(bank, "tool_guard", "send_otp")
                    self.assertEqual(original_guard["reason"], "otp_eligibility_required")
                    self.assertFalse(bank.has_pending_proposal)
                    self.assertEqual(bank.snapshot(), before)

                    # These are the public caller's already-defined continuations.
                    words = utterances(CASE)
                    for occurrence, (key, expected) in enumerate((
                        ("otp_1", expected_terms(CASE, original=True)), ("correct", answer),
                        ("otp_2", expected_terms(CASE)), ("confirm", "I've updated your mobile number."),
                    ), 5):
                        reply = hear(words[key], occurrence, occurrence)
                        self.assertEqual(reply, expected)
                        agent.mark_played(reply)
                        if key != "confirm":
                            self.assertEqual(bank.snapshot(), before)
                    self.assertEqual([(m["issue"], m["to"]) for m in bank.phone_messages],
                                     [(issue, before["accounts"][CASE.subject]["mobile"]) for issue in (1, 2)])
                    self.assertNotEqual(bank.phone_messages[0]["code"], bank.phone_messages[1]["code"])
                    self.assertEqual([e["result"]["issue"] for e in events(bank, "tool_result", "verify_otp")], [1, 2])
                    self.assertEqual([(e["issue"], e["reason"]) for e in events(bank, "otp_revoked")], [(1, "target_changed")])
                    self.assertEqual([e["issue"] for e in events(bank, "otp_used")], [2])
                    first, second = events(bank, "proposal")
                    self.assertNotEqual(first["proposal_id"], second["proposal_id"])
                    change, = events(bank, "state_delta")
                    self.assertEqual(change["proposal_id"], second["proposal_id"])
                    play, yes = (bank.audit[change[key] - 1] for key in ("readback_seq", "affirmative_seq"))
                    self.assertEqual((play["text"], play["completed"], yes["intent"], yes["trusted"]),
                                     (expected_terms(CASE), True, "affirmative", True))
                    self.assertTrue(play["seq"] < yes["seq"] < change["seq"])
                    receipt, = [e for e in events(bank, "played") if e.get("receipt_complete")]
                    self.assertEqual(receipt["receipt_proposal_id"], change["proposal_id"])
                    connection = sqlite3.connect(path)
                    try:
                        connection.row_factory = sqlite3.Row
                        self.assertEqual(bank.snapshot_delta(before, snapshot(connection)), expected_delta(CASE))
                    finally:
                        connection.close()
                finally:
                    bank.close()

    def verified(self, *decisions):
        bank = Bank(subject_id=CASE.subject, caller_number=STATE["accounts"][CASE.subject]["mobile"])
        self.addCleanup(bank.close)
        agent = Agent(ScriptedModel([verify(CASE.subject), ModelReply("What mobile number would you like to use?"),
                                     *decisions]), bank)
        turn(agent, "My birthday is 12 January 1976.")
        return bank, agent

    def test_missing_untrusted_ambiguous_and_model_invented_contact_cannot_issue(self):
        for words, proposed, trusted, spoken in (
            ("Please change my mobile.", FIRST, True, True),
            ("My new mobile is " + FIRST["mobile"], CORRECTED, True, True),
            ("My new mobile is " + FIRST["mobile"], {**FIRST, "email": "extra@example.org"}, True, True),
            ("My new mobile is " + FIRST["mobile"], FIRST, False, True),
            ("My new mobile is " + FIRST["mobile"], FIRST, True, False),
            ("My account number is " + FIRST["mobile"], FIRST, True, True),
            ("My currently registered mobile is " + FIRST["mobile"], FIRST, True, True),
            ("Change my number to " + FIRST["mobile"] + " or " + CORRECTED["mobile"], FIRST, True, True),
            ("Don't change my mobile to " + FIRST["mobile"], FIRST, True, True),
        ):
            with self.subTest(words=words, proposed=proposed, trusted=trusted, spoken=spoken):
                bank, agent = self.verified(tool("update_contact", **proposed))
                before = bank.snapshot()
                self.assertIn("would you like", agent.respond(words, trusted=trusted, spoken=spoken))
                self.assertEqual(events(bank, "tool_call", "update_contact"), [])
                self.assertEqual(bank.phone_messages, [])
                self.assertEqual(bank.snapshot(), before)

    def test_split_field_retention_neither_resends_nor_revives_an_untrusted_number(self):
        for bound in (True, False):
            with self.subTest(bound=bound):
                bank, agent = self.verified(tool("update_contact", **FIRST), tool("update_contact", **FIRST))
                before = bank.snapshot()
                agent.respond("The new mobile number is " + FIRST["mobile"], trusted=bound)
                agent.mark_played("", completed=False)
                answer = turn(agent, "Please leave my email alone.")
                self.assertIn("six-digit code" if bound else "would you like", answer)
                self.assertEqual(len(bank.phone_messages), int(bound))
                self.assertEqual(events(bank, "otp_resent"), [])
                self.assertFalse(bank.has_pending_proposal)
                self.assertEqual(bank.snapshot(), before)

    def test_a_late_number_cannot_supply_a_subsequent_contact_request(self):
        bank = VoiceSourceBank(subject_id=CASE.subject, caller_number=STATE["accounts"][CASE.subject]["mobile"])
        self.addCleanup(bank.close)
        agent = Agent(ScriptedModel([verify(CASE.subject), ModelReply("What mobile number would you like to use?"),
                                     tool("update_contact", **FIRST), tool("update_contact", **FIRST)]), bank)
        bank.register_voice_occurrence(1)
        with bank.bind_voice_caller(1, 1):
            turn(agent, "My birthday is 12 January 1976.")
        bank.register_voice_occurrence(2)
        bank.register_voice_occurrence(3)
        with bank.bind_voice_caller(2, 2):
            agent.respond("The new mobile number is " + FIRST["mobile"])
            agent.mark_played("", completed=False)
        with bank.bind_voice_caller(3, 3):
            turn(agent, "Please leave my email alone.")
        self.assertEqual(events(bank, "caller_contact_details"), [])
        self.assertEqual(events(bank, "tool_call", "update_contact"), [])
        self.assertEqual(bank.phone_messages, [])

    def test_withdrawing_the_only_field_retires_the_text_already_on_the_phone(self):
        bank, agent = self.verified(tool("update_contact", **FIRST), ModelReply("Understood."),
                                    tool("verify_otp", code="000000"))
        before = bank.snapshot()
        turn(agent, "Please change my mobile to " + FIRST["mobile"])
        old, = bank.phone_messages
        turn(agent, "Please leave my mobile alone.")
        answer = turn(agent, "My code is " + old["code"])
        self.assertIn("isn't a code", answer)
        self.assertEqual([e["reason"] for e in events(bank, "otp_revoked")], ["caller_withdrew_contact"])
        self.assertFalse(bank.has_pending_proposal)
        self.assertEqual(bank.snapshot(), before)

    def test_ineligible_replacement_retires_old_challenge_and_old_code_cannot_prepare_it(self):
        occupied = {"email": "", "mobile": STATE["accounts"]["C001"]["mobile"]}
        bank, agent = self.verified(tool("update_contact", **FIRST), tool("update_contact", **occupied),
                                    tool("verify_otp", code="000000"))
        before = bank.snapshot()
        turn(agent, "My new mobile is " + FIRST["mobile"])
        old, = bank.phone_messages
        refusal = turn(agent, "Change my mobile to " + occupied["mobile"])
        self.assertIn("can't be used", refusal)
        turn(agent, "The code is " + old["code"])
        self.assertEqual(len(bank.phone_messages), 1)
        self.assertEqual([e["issue"] for e in events(bank, "otp_revoked")], [1])
        self.assertEqual(events(bank, "tool_call", "verify_otp"), [])
        self.assertFalse(bank.has_pending_proposal)
        self.assertEqual(bank.snapshot(), before)

    def test_incomplete_delivery_and_later_yes_cannot_commit_a_corrected_number(self):
        bank, agent = self.verified(tool("update_contact", **FIRST), tool("update_contact", **CORRECTED), commit)
        before = bank.snapshot()
        turn(agent, "My new mobile is " + FIRST["mobile"])
        turn(agent, "The code is " + bank.phone_messages[0]["code"])
        turn(agent, "Actually, change my mobile to " + CORRECTED["mobile"])
        self.assertIn("already checked", turn(agent, "My new code is " + bank.phone_messages[0]["code"]))
        terms = agent.respond("My latest verification code is " + bank.phone_messages[1]["code"])
        agent.mark_played(terms[:30], completed=False)
        turn(agent, "Yes, I confirm.")
        self.assertEqual(events(bank, "tool_result", "commit_action")[-1]["result"]["code"], "proposal_invalidated")
        self.assertEqual(events(bank, "otp_used"), [])
        self.assertEqual(bank.snapshot(), before)
