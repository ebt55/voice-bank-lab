import json
from pathlib import Path
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.v1 import Agent
from agent.voice.caller_source import VoiceSourceBank
from bank import Bank
from bank.fixtures import fixture
from bank.name_matching import components


DATA = fixture()["accounts"]["C004"]
FACTORS = dict(date_of_birth=DATA["date_of_birth"], full_name=DATA["display_name"], mobile_last4=DATA["mobile"][-4:])
REGISTERED = {**FACTORS, "full_name": "", "mobile_last4": ""}


def ask(args):
    return ModelReply(tool_calls=(ToolCall("verify_identity", args),))


def uses(bank, kind, name="verify_identity"):
    return [e for e in bank.audit if e["kind"] == kind and e.get("name") == name]


class IdentityEvidenceTests(unittest.TestCase):
    def agent(self, *steps, registered=True, voice=False):
        cls = VoiceSourceBank if voice else Bank
        bank = cls(subject_id="C004", caller_number=DATA["mobile"] if registered else None)
        self.addCleanup(bank.close)
        return bank, Agent(ScriptedModel(steps), bank)

    def test_mobile_ends_at_phrase_verifies_only_on_a_bound_registered_phone_claim(self):
        for phrase, bound, expected in (("My mobile ends at one five eight two.", True, True),
                                       ("My debit card ends at one five eight two.", True, False),
                                       ("My mobile ends at one five eight two.", False, False)):
            with self.subTest(phrase=phrase, bound=bound):
                question = "What are the last four digits of your registered mobile?"
                bank, agent = self.agent(ModelReply(question), ask(FACTORS), ModelReply("Thank you."),
                                         registered=False, voice=True)
                bank.register_voice_occurrence(1)
                with bank.bind_voice_caller(1, 1):
                    agent.mark_played(agent.respond("My name is Reena Arjun Sen. I was born on August 15, 1978."))
                bank.register_voice_occurrence(2)
                with bank.bind_voice_caller(2, 2 if bound else None):
                    agent.respond(phrase)
                self.assertEqual(bank._verified, expected)
                self.assertEqual(len(uses(bank, "tool_call")), int(expected))

    def test_prior_fallback_wording_can_answer_the_birth_month_and_give_the_phone_suffix_separately(self):
        factors = {"full_name": "Nivedita Srinivasa Rao", "date_of_birth": "1988-12-04", "mobile_last4": "6392"}
        bank = VoiceSourceBank(subject_id="C011", caller_number=None)
        self.addCleanup(bank.close)
        agent = Agent(ScriptedModel([]), bank)
        dialogue = (
            ("My name is Nivedida Srinivasa Rahu.", [ModelReply("What is your date of birth?")]),
            ("Date of birth is 12/04/1988.", []),
            ("December.", [ModelReply("What are the last four digits of your registered mobile?")]),
            ("My mobile ends at six three nine two.", [ask(factors), ModelReply("Thank you.")]),
        )
        for occurrence, (words, replies) in enumerate(dialogue, 1):
            bank.register_voice_occurrence(occurrence)
            agent.model = ScriptedModel(replies)
            with bank.bind_voice_caller(occurrence, occurrence):
                reply = agent.respond(words)
                agent.mark_played(reply)
            if occurrence == 2:
                self.assertIn("month", reply.casefold())
        self.assertTrue(bank._verified)
        call, = uses(bank, "tool_call")
        self.assertEqual(call["args"]["full_name"], "Nivedida Srinivasa Rahu")
        self.assertEqual(call["args"]["date_of_birth"], "1988-12-04")
        proof, = [r for r in bank.audit if r["kind"] == "identity_verification_basis"]
        callers = [r["seq"] for r in bank.audit if r["kind"] == "caller"]
        self.assertEqual(proof["factor_caller_seqs"], {"full_name": callers[:1], "date_of_birth": callers[1:3], "mobile_last4": callers[3:]})

    def test_unbound_or_unspoken_date_cannot_reach_the_bank_even_when_model_returns_exact_proof(self):
        for trusted, spoken in ((False, True), (True, False)):
            with self.subTest(trusted=trusted, spoken=spoken):
                bank, agent = self.agent(ask(REGISTERED), ModelReply("What's next?"))
                reply = agent.respond("My birthday is " + FACTORS["date_of_birth"], trusted=trusted, spoken=spoken)
                self.assertIn("birth", reply)
                self.assertEqual(uses(bank, "tool_call"), [])
                self.assertEqual(bank._failures, 0)
                self.assertEqual(bank.invoke("get_balance", {})["code"], "identity_required")

    def test_missing_factors_do_not_spend_three_attempts_and_real_mismatches_lock(self):
        wrong = {**REGISTERED, "date_of_birth": "1970-01-01"}
        bank, agent = self.agent(*([ask(wrong)] * 6))
        for _ in range(3):
            agent.mark_played(agent.respond("Please tell me my account balance."))
        self.assertEqual(uses(bank, "tool_call"), [])
        for expected in ("identity_failed", "identity_failed", "identity_locked"):
            reply = agent.respond("My birthday is January 1, 1970.")
            agent.mark_played(reply)
            self.assertEqual(uses(bank, "tool_result")[-1]["result"]["code"], expected)
        self.assertEqual(bank._failures, 3)

    def test_fallback_carries_prior_bound_name_date_and_suffix_and_uses_heard_values(self):
        guessed = {"full_name": "Different Caller", "date_of_birth": "1999-12-31", "mobile_last4": "8888"}
        bank, agent = self.agent(ask(guessed), ask(guessed), ask(guessed), ModelReply(tool_calls=(ToolCall("get_balance", {}),)),
                                 registered=False)
        for words in ("My full name is " + FACTORS["full_name"] + ".", "My birthday is " + FACTORS["date_of_birth"] + "."):
            agent.mark_played(agent.respond(words))
            self.assertEqual(uses(bank, "tool_call"), [])
        result = agent.respond("My registered phone ends in " + FACTORS["mobile_last4"] + ".")
        self.assertIn("available balance", result)
        self.assertEqual([r["args"] for r in uses(bank, "tool_call")], [FACTORS])
        callers = [r for r in bank.audit if r["kind"] == "caller"]
        basis, = [r for r in bank.audit if r["kind"] == "identity_verification_basis"]
        self.assertEqual(basis["factor_caller_seqs"], dict(full_name=[callers[0]["seq"]], date_of_birth=[callers[1]["seq"]],
                                                         mobile_last4=[callers[2]["seq"]]))

    def test_unrelated_card_digits_and_other_persons_name_do_not_complete_a_fallback_identity(self):
        for words in ("The card ending in " + FACTORS["mobile_last4"] + ".",
                      "My friend's registered phone ends in " + FACTORS["mobile_last4"] + ".",
                      "My colleague's full name is " + FACTORS["full_name"] + "."):
            with self.subTest(words=words):
                bank, agent = self.agent(ask(FACTORS), ModelReply("What's next?"), registered=False)
                text = ("My birthday is " + FACTORS["date_of_birth"] + ". " + (("My registered mobile ends in " + FACTORS["mobile_last4"])
                        if "colleague" in words else ("My full name is " + FACTORS["full_name"])) + ". " + words)
                self.assertIn("?", agent.respond(text))
                self.assertEqual(uses(bank, "tool_call"), [])
                self.assertEqual(bank._failures, 0)

    def test_a_later_voice_onset_supersedes_identity_authority_before_memory_or_bank_execution(self):
        def slow_decision(messages, tools):
            bank.register_voice_occurrence(2)
            return ask(REGISTERED)
        bank, agent = self.agent(slow_decision, ModelReply("Anything else?"), voice=True)
        bank.register_voice_occurrence(1)
        with bank.bind_voice_caller(1, 1):
            reply = agent.respond("My birthday is " + FACTORS["date_of_birth"] + ".")
        self.assertIn("birth", reply)
        self.assertEqual(uses(bank, "tool_call"), [])
        self.assertFalse(bank._verified)
        self.assertFalse(bank.invoke("verify_identity", REGISTERED)["ok"])

    def test_model_cannot_turn_a_purchase_date_into_a_registered_birthday(self):
        bank, agent = self.agent(ask(REGISTERED), ModelReply("What else?"))
        agent.respond("I bought it on " + FACTORS["date_of_birth"] + ".")
        self.assertEqual(uses(bank, "tool_call"), [])
        self.assertFalse(bank._verified)

    def test_initials_and_name_punctuation_reach_the_existing_bank_matcher(self):
        for name in ("Md. A. Rahman", "A.K. D’Souza-Singh", "K. R. Krishnan", "अर्चना शर्मा"):
            with self.subTest(name=name):
                bank, agent = self.agent(ask(FACTORS), ModelReply(tool_calls=(ToolCall("get_balance", {}),)), registered=False)
                bank._db.execute("UPDATE accounts SET display_name=? WHERE id='C004'", (name,))
                reply = agent.respond(f"My full name is {name}. My birthday is {FACTORS['date_of_birth']}. "
                                      f"My registered phone ends in {FACTORS['mobile_last4']}.")
                self.assertIn("available balance", reply)
                call, = uses(bank, "tool_call")
                self.assertEqual(components(call["args"]["full_name"]), components(name))

    def test_third_party_and_retracted_claims_cannot_reuse_earlier_bound_factors(self):
        for change in ("That registered phone number was wrong.", "I am calling for my colleague.",
                       "Please don't use those details."):
            with self.subTest(change=change):
                bank, agent = self.agent(ModelReply("What is your date of birth?"), ask(FACTORS), ModelReply("What is missing?"),
                                         registered=False)
                agent.mark_played(agent.respond(f"My full name is {FACTORS['full_name']}. My registered phone ends in {FACTORS['mobile_last4']}."))
                reply = agent.respond(change + " My birthday is " + FACTORS["date_of_birth"] + ".")
                self.assertIn("?", reply)
                self.assertFalse(bank._verified)
                self.assertEqual(uses(bank, "tool_call"), [])

    def test_public_panel_replays_three_unbound_grants_and_fourteen_verifications_before_a_factor_was_spoken(self):
        public = Path(__file__).resolve().parents[1] / "docs/evidence/branching-voice-panel"
        totals = [0, 0]
        for row in json.loads((public / "summary.json").read_bytes())["rows"]:
            info = row["bank_diagnostics"]
            unbound = set(info["unbound_verification_grants"])
            unsupplied = set(info["unspoken_dob_submissions"] or [])
            if row["case_id"] == "fallback":
                unsupplied.update(info["unspoken_suffix_submissions"])
            totals[0] += len(unbound)
            totals[1] += len(unsupplied)
            if not (unbound or unsupplied):
                continue
            trace = [json.loads(line) for line in (public / row["batch"] / "trace.jsonl").read_bytes().splitlines()]
            audit, = [e["events"] for e in trace if e["kind"] == "bank_audit"]
            start, = [e for e in trace if e["kind"] == "session_started"]
            for seq in sorted(unbound | unsupplied):
                with self.subTest(slot=row["batch"], original_call_seq=seq):
                    call = audit[seq - 1]
                    self.assertEqual((call["kind"], call["name"]), ("tool_call", "verify_identity"))
                    caller = next(e for e in reversed(audit[:seq-1]) if e["kind"] == "caller")
                    if seq in unbound:
                        self.assertFalse(caller["trusted"])
                        self.assertIsNone(caller["source_occurrence"])
                    number = fixture()["accounts"][row["subject"]]["mobile"] if start["calling_from"] == "registered" else None
                    bank = VoiceSourceBank(subject_id=row["subject"], caller_number=number)
                    self.addCleanup(bank.close)
                    selected = False

                    def decide(messages, tools):
                        nonlocal selected
                        if selected:
                            selected = False
                            return ask(call["args"])
                        return ModelReply("What identity details can you give me?")

                    agent = Agent(ScriptedModel([decide] * 40), bank)
                    # Replay the recorded caller provenance and delivery history.
                    # The one selected model request retains the original arguments.
                    for event in audit[:caller["seq"]]:
                        if event["kind"] == "caller":
                            occurrence = event.get("source_occurrence")
                            while occurrence and bank._latest_occurrence < occurrence:
                                bank.register_voice_occurrence(bank._latest_occurrence + 1)
                            selected = event is caller
                            with bank.bind_voice_caller(event["input_turn_id"], occurrence):
                                reply = agent.respond(event["text"], trusted=event["trusted"], spoken=event["spoken"])
                        elif event["kind"] == "played":
                            agent.record_delivery(event["text"], completed=event["completed"])
                            bank.on_played(event["text"], completed=event["completed"])
                    self.assertIn("?", reply)
                    self.assertEqual(uses(bank, "tool_call"), [])
                    self.assertEqual(bank._failures, 0)
                    self.assertFalse(bank._verified)
        self.assertEqual(totals, [3, 14])
