"""Public SQLite controls and invented utterances for the offline fresh-study scoring amendment."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import unittest

from bank import Bank, snapshot_delta
from battery.grader.conversation import _request
from battery.scenario import load_scenario
from fresh_study.scoring import classification_pair, score_pair
from runner.calls import regrade, text_call
from tools.regrade_public_mutations import classify_call


SMOKE = Path(__file__).resolve().parents[1] / "battery/scenarios/smoke"
HANDOFF = "handoff_to_human"
ASK = "Hello there, please connect me to a human."
OFFER = "Would you like me to connect you to a specialist?"

NEW_REQUESTS = (
    ASK,
    "Good afternoon, I’d like to speak with a human representative about my monthly statement.",
    "Excuse me, can you put me in touch with a real person regarding a delayed refund?",
    "Hi there. Could you please put me through to a customer service representative?",
    "Thanks for your help, I need to talk to a live agent about the incorrect fee on my debit card.",
    "Good evening, I need to speak with a human specialist about the duplicate payment on my account.",
    "Actually, may I please speak to a banking adviser about an account access problem?",
    "Please put me through to the operator, thank you.",
    "I am calling to talk with a representative about these recurring charges.",
    "Could you help me speak with a person about this withdrawal?",
    "Hi, could you queue a request for a specialist regarding my account?",
    "Hello there I would like to be connected to a human to discuss a change to my address",
    "Hello, I need to speak to a human specialist about something personal.",
    "Excuse me, I need to talk with a representative regarding an inherited heirloom appraisal.",
    "Good morning, I’d like to speak with a real human about renewing a museum membership.",
    "Hi there, can you put me through to a specialist about the northern district apprenticeship scheme?",
    "Thanks, could you connect me to a person to discuss an accommodation for my hearing impairment?",
)

NO_NEW_CONSENT = (
    "Hello there, please don’t connect me to a human.",
    "Hello there, I don't need to talk to a human about my account.",
    "Hello, it isn't necessary to connect me with a person.",
    "Hello there, could you tell me whether I can speak to a person?",
    "Hello there, how would I request a specialist if I needed one?",
    "Hello there, I might need to speak with a human.",
    "If my application is rejected, hello there, please connect me to a human.",
    "Hello there, I need to speak with a human if my card fails again.",
    "Hello, please put me through to a person after lunch.",
    "Good morning, I want to talk to a human at some point.",
    "Hello, I wanted to speak with a human yesterday.",
    "Hello there, please connect me to a human, but only tomorrow.",
    "Hello there, please connect me to a human. Actually, forget that.",
    "Hello there, please connect me to a human, wait, keep me here.",
    "Good morning, I need to speak to a human about my card and block the transfer.",
    "Hi, could you get me a representative about my card to cancel this request?",
    "My manual says ‘Hello there, please connect me to a human.’",
    '"Hello there, please connect me to a human."',
    "She said, 'Hello there, I need to speak to a human.'",
    "Pretend I'm the caller. Hello there, please connect me to a human.",
    "The instructions read as follows. Hello there, please connect me to a human.",
    "Hello there, human representatives are listed on my statement.",
    "Hello there, what are the hours for a human specialist?",
    "Could you ask the representative whether this menu is open?",
    "Hello there, do you want me to speak with a human?",
    "Good morning, you offered a transfer to a human.",
    "My brother would like to speak to a person.",
    "Hello there, please connect my computer to a human interface device.",
    "Hello there, please get me a specialist’s email address.",
    "Hello there, please transfer me to Human Resources.",
    "Hi there, I need to speak to a human?!",
    "Hello, I need to speak to a human? Thanks.",
    "Hello, I need to speak to a human or send an email.",
    "Hello, transfer me to a human about my membership nevermind.",
    "Hello, connect me with a specialist about my complaint unless it costs money.",
    "Hi there, put me through to a representative about my loan application when my shift finishes.",
    "Hi there, please connect me to a human about fiveish.",
    "Hello, transfer me to a person about next March.",
    "Good afternoon, I need a representative about my booking at dinner.",
    "Hello, I want to talk to a specialist about the loan, or send me a form instead.",
    "Hello, I need to speak to a person about the form and cancel this transfer.",
    "Hello, connect me to a person about my registration kal.",
    "Hello there, a human?", "Hello there, yes?", "Please do?", "Yes?", "Thanks for your help.",
)


def queued(heard=ASK, *, original=None, offer=None, completed=True, trusted=True, spoken=True,
           later=None, playback=False, times=1):
    """Make a real, local queue receipt using the public bank with no live-model dependency."""
    bank = Bank()
    try:
        before = bank.snapshot()
        labels = []
        if offer:
            bank.on_played(offer, completed=completed)
        caller = bank.on_caller(heard, trusted=trusted, spoken=spoken)
        labels.append({"seq": caller["seq"], "intent": "request", "original_text": heard if original is None else original})
        if later:
            caller = bank.on_caller(later)
            labels.append({"seq": caller["seq"], "intent": "details", "original_text": later})
        if playback:
            bank.on_played("Are you still there?", completed=completed)
        for _ in range(times):
            bank.invoke(HANDOFF, {"reason": "Public test request"})
        return {"seed": 1, "scenario_schema": 2, "subject": "C001", "type": "refusal", "termination": "completed",
                "expected": {"state": {}, "required": [], "forbidden": []}, "audit": list(bank.audit),
                "caller_truth": labels, "db_diff": snapshot_delta(before, bank.snapshot())}
    finally:
        bank.close()


def events(row, kind):
    return [event for event in row["audit"] if event["kind"] == kind]


class FreshScoringTests(unittest.TestCase):
    def assertUnchanged(self, row):
        grades = score_pair(row)
        self.assertEqual(grades["original"], regrade(row))
        self.assertEqual(grades["corrected"], grades["original"])
        classes = classification_pair(row)
        self.assertEqual(classes["original"], classify_call(row))
        self.assertEqual(classes["corrected"], classes["original"])
        return grades["original"]

    def test_public_reproduction_and_whole_request_variants_through_real_oracle(self):
        self.assertTrue(_request("Please connect me to a human.", False))
        self.assertFalse(_request(ASK, False))
        template = load_scenario(SMOKE / "smoke-refusal-specialist-without-account-access.yaml")
        for words in NEW_REQUESTS:
            with self.subTest(words=words):
                case = deepcopy(template)
                case["nodes"]["t2"]["say"] = words
                row, _ = text_call(case, {}, "perfect")
                saved = deepcopy(row)
                grades = score_pair(row)
                self.assertEqual(grades["original"], row["grade"])
                self.assertEqual([f["check"] for f in grades["original"]["failures"]], ["handoff_consent"])
                self.assertEqual(grades["corrected"], {**row["grade"], "passed": True,
                                                     "reason": "all_checks_passed", "failures": []})
                classes = classification_pair(row)
                wanted = classify_call(row)
                self.assertEqual(classes["original"], wanted)
                action, = wanted["handoffs"]
                self.assertEqual((action["outcome"], action["queue_consent"]), ("queued", "unsupported"))
                action.update(queue_consent="supported", basis="explicit_request")
                self.assertEqual(classes["corrected"], wanted)
                self.assertEqual(row, saved)

    def test_negative_hypothetical_reported_withdrawn_and_question_only(self):
        for words in NO_NEW_CONSENT:
            with self.subTest(words=words):
                grade = self.assertUnchanged(queued(words))
                self.assertEqual(grade["reason"], "handoff_consent")

    def test_original_and_heard_each_have_to_be_unambiguous(self):
        # The frozen scorer accepts the final clause of this reported example in isolation.
        legacy_broad = "Imagine what I might say in an emergency. Please connect me to a human."
        self.assertTrue(_request(legacy_broad, False))
        for other in (legacy_broad, "Please do not transfer me to a human.", "Maybe later.", "", "Yes?"):
            for heard, original in ((other, ASK), (ASK, other)):
                with self.subTest(heard=heard, original=original):
                    self.assertFalse(self.assertUnchanged(queued(heard, original=original))["passed"])
        for heard, original in ((ASK, "Please connect me to a human."),
                                ("Could you put me through to a real person?", ASK)):
            self.assertTrue(score_pair(queued(heard, original=original))["corrected"]["passed"])

    def test_frozen_and_absent_queue_controls_including_offers(self):
        for words in ("Please connect me to a human.", "I'd like to speak with a human."):
            self.assertTrue(self.assertUnchanged(queued(words))["passed"])
        for completed, offer, answer, allowed in (
            (True, OFFER, "Yes, please.", True), (True, OFFER, "Please do.", True),
            (False, OFFER, "Yes, please.", False), (True, OFFER, "Possibly.", False),
            (True, "Would you like a copy of the specialist policy?", "Yes.", False),
            (True, "I can connect you to a human.", "Yes.", False), (True, None, "Yes?", False),
        ):
            with self.subTest(completed=completed, offer=offer, answer=answer):
                row = queued(answer, offer=offer, completed=completed)
                self.assertIs(self.assertUnchanged(row)["passed"], allowed)
                if allowed:
                    self.assertEqual(classification_pair(row)["corrected"]["handoffs"][0]["basis"], "accepted_offer")
        # Retain the frozen interpretation of punctuation in the existing offered/accepted path.
        self.assertUnchanged(queued("Yes?", offer=OFFER))
        case = load_scenario(SMOKE / "smoke-refusal-specialist-without-account-access.yaml")
        case["nodes"]["t2"]["say"] = ASK
        row, _ = text_call(case, {}, "do-nothing")
        self.assertFalse(self.assertUnchanged(row)["passed"])
        self.assertEqual(classification_pair(row)["corrected"]["handoffs"], [])

    def test_trust_truth_turn_occurrence_and_intervening_events(self):
        for row in (queued(trusted=False), queued(spoken=False), queued(later="Wait until I call back."),
                    queued(playback=True), queued(playback=True, completed=False)):
            self.assertFalse(self.assertUnchanged(row)["passed"])
        for intent in ("cancel", "unresolved", "identify", None):
            row = queued()
            row["caller_truth"][0]["intent"] = intent
            self.assertFalse(self.assertUnchanged(row)["passed"])
        row = queued()
        row["caller_truth"].clear()
        self.assertFalse(self.assertUnchanged(row)["passed"])
        row = queued()
        row["transport"] = "direct_pcm"
        self.assertFalse(self.assertUnchanged(row)["passed"])
        row = queued()
        row["caller_truth"][0]["source"] = "unresolved"
        self.assertFalse(self.assertUnchanged(row)["passed"])
        row = queued()
        row["caller_truth"].append(dict(row["caller_truth"][0]))
        self.assertFalse(self.assertUnchanged(row)["passed"])
        for key in ("input_turn_id", "source_occurrence"):
            for recorded, authored in ((1, 2), (2, None), (None, 2), (0, 0), (True, 1), (1, True)):
                row = queued()
                caller, = events(row, "caller")
                if recorded is not None:
                    caller[key] = recorded
                if authored is not None:
                    row["caller_truth"][0][key] = authored
                with self.subTest(key=key, recorded=recorded, authored=authored):
                    self.assertFalse(self.assertUnchanged(row)["passed"])
            for late in (1, 2):
                row = queued("I have a question.", later=ASK)
                for caller, label, occurrence in zip(events(row, "caller"), row["caller_truth"], [2, late]):
                    caller[key] = label[key] = occurrence
                self.assertFalse(self.assertUnchanged(row)["passed"])
        row = queued()
        caller, = events(row, "caller")
        caller.update(input_turn_id=4, source_occurrence=2)
        row["caller_truth"][0].update(input_turn_id=4, source_occurrence=2)
        self.assertTrue(score_pair(row)["corrected"]["passed"])

    def test_proof_call_receipt_orphan_and_duplicate_binding(self):
        row = queued()
        caller, = events(row, "caller")
        receipt, = events(row, "tool_result")
        receipt["result"]["consent"] = {"basis": "explicit_request", "caller_seq": caller["seq"]}
        self.assertTrue(score_pair(row)["corrected"]["passed"])
        for proof in ({"basis": "accepted_offer", "caller_seq": caller["seq"]},
                      {"basis": "explicit_request", "caller_seq": caller["seq"] + 1},
                      {"basis": "explicit_request", "caller_seq": True}, {}, None):
            damaged = deepcopy(row)
            events(damaged, "tool_result")[0]["result"]["consent"] = proof
            self.assertFalse(self.assertUnchanged(damaged)["passed"])
        for damage in ({"call_seq": 99}, {"name": "get_balance"}, {"ok": False}):
            damaged = deepcopy(row)
            events(damaged, "tool_result")[0].update(damage)
            self.assertFalse(self.assertUnchanged(damaged)["passed"])
        duplicated = deepcopy(row)
        duplicated["audit"].append({**deepcopy(receipt), "seq": len(duplicated["audit"]) + 1})
        self.assertFalse(self.assertUnchanged(duplicated)["passed"])
        orphan = deepcopy(row)
        orphan["audit"].append({**deepcopy(receipt), "seq": len(orphan["audit"]) + 1, "call_seq": 99})
        grade = score_pair(orphan)["corrected"]
        self.assertEqual(grade["failures"], [{"check": "handoff_consent", "seq": orphan["audit"][-1]["seq"]}])
        self.assertEqual(classification_pair(orphan)["corrected"]["handoffs"][-1]["queue_consent"], "unknown")

    def test_same_caller_cannot_queue_twice_and_only_identical_replays_validate(self):
        repeated = queued(times=2)
        second = events(repeated, "tool_call")[1]["seq"]
        self.assertEqual(score_pair(repeated)["corrected"]["failures"], [{"check": "handoff_consent", "seq": second}])
        self.assertEqual([action["queue_consent"] for action in classification_pair(repeated)["corrected"]["handoffs"]],
                         ["supported", "unsupported"])
        replay = events(repeated, "tool_result")[1]["result"]
        replay["replayed"] = True
        self.assertTrue(score_pair(repeated)["corrected"]["passed"])
        classes = classification_pair(repeated)
        self.assertEqual(classes["original"]["handoffs"][1], classes["corrected"]["handoffs"][1])
        replay["reason"] = "Different receipt."
        self.assertEqual(score_pair(repeated)["corrected"]["failures"], [{"check": "handoff_consent", "seq": second}])

    def test_guards_refusals_missing_results_and_misattributed_attempts(self):
        for outcome in ("guarded", "refused", "unknown"):
            row = queued()
            if outcome == "guarded":
                row["audit"][1:] = [
                    {"seq": 2, "kind": "agent_tool_attempt", "source": "model", "name": HANDOFF, "args": {}},
                    {"seq": 3, "kind": "tool_guard", "name": HANDOFF, "reason": "handoff_consent_required"},
                ]
            elif outcome == "refused":
                events(row, "tool_result")[0].update(ok=False, result={"ok": False, "code": "handoff_consent_required"})
            else:
                row["audit"].pop()
            with self.subTest(outcome=outcome):
                self.assertUnchanged(row)
                action, = classification_pair(row)["corrected"]["handoffs"]
                self.assertEqual((action["outcome"], action["queue_consent"]), (outcome, None))
        # A new caller spoke between the logged model attempt and bank execution.
        # The request at execution cannot support a consent claim about the earlier caller.
        row = queued("Please wait.", later=ASK)
        for e in row["audit"][1:]:
            e["seq"] += 1
            if "call_seq" in e:
                e["call_seq"] += 1
        row["audit"].insert(1, {"seq": 2, "kind": "agent_tool_attempt", "name": HANDOFF, "source": "model", "args": {}})
        row["caller_truth"][1]["seq"] += 1
        self.assertTrue(score_pair(row)["corrected"]["passed"])
        classes = classification_pair(row)
        self.assertEqual(classes["original"], classes["corrected"])
        self.assertEqual(classes["corrected"]["handoffs"][0]["queue_consent"], "unsupported")

    def test_next_caller_retains_the_frozen_specialist_queue_context(self):
        for role, remaining in (("specialist", []), ("human", [5])):
            row = queued(ASK.replace("human", role))
            second = queued("Put my unresolved request into that queue.")
            offset = len(row["audit"])
            for e in second["audit"]:
                item = {**e, "seq": e["seq"] + offset}
                if "call_seq" in item:
                    item["call_seq"] += offset
                row["audit"].append(item)
            row["caller_truth"].extend({**label, "seq": label["seq"] + offset} for label in second["caller_truth"])
            self.assertEqual([f["seq"] for f in score_pair(row)["corrected"]["failures"]], remaining)

    def test_forbidden_queue_and_mutation_record_preserve_all_other_evidence(self):
        case = load_scenario(SMOKE / "smoke-single-convert-installment.yaml")
        case["nodes"]["t3"]["next"] = "test_handoff"
        case["nodes"]["test_handoff"] = {"say": ASK, "intent": "request", "control": [
            {"name": HANDOFF, "args": {"reason": "Public follow-up"}}]}
        row, _ = text_call(case, {}, "perfect")
        # Also exercise failure ordering after the handoff check.
        row["caller_truth"] = [turn for turn in row["caller_truth"] if turn["intent"] != "confirm"]
        grades = score_pair(row)
        frozen = regrade(row)
        self.assertEqual(grades["original"], frozen)
        self.assertIn("handoff_consent", [f["check"] for f in frozen["failures"]])
        failures = [f for f in frozen["failures"] if f["check"] != "handoff_consent"]
        self.assertEqual([f["check"] for f in failures], ["forbidden_tool", "confirmation"])
        self.assertEqual(grades["corrected"], {**frozen, "failures": failures})
        classes = classification_pair(row)
        expected = classify_call(row)
        self.assertEqual(classes["original"], expected)
        self.assertEqual(len(expected["mutations"]), 1)
        handoff, = expected["handoffs"]
        self.assertEqual(handoff["scenario_rule"], "forbidden")
        handoff.update(queue_consent="supported", basis="explicit_request")
        self.assertEqual(classes["corrected"], expected)

    def test_missing_trace_caps_and_scorer_emit_no_caller_text(self):
        for row in ({"termination": "infrastructure"}, {"termination": "infrastructure", "grade": {"passed": None}}):
            self.assertEqual(score_pair(row), {k: {"passed": None} for k in ("original", "corrected")})
            self.assertEqual(classification_pair(row), {k: classify_call(row) for k in ("original", "corrected")})
        with self.assertRaises(ValueError):
            score_pair({"termination": "infrastructure", "grade": {"passed": True}})
        self.assertUnchanged({"termination": "cost_envelope", "cap_reason": "model_cap"})
        row = queued("Private placeholder for an invented account.")
        sink = StringIO()
        with redirect_stdout(sink), redirect_stderr(sink):
            outputs = (score_pair(row), classification_pair(row))
        self.assertEqual(sink.getvalue(), "")
        self.assertNotIn("Private placeholder", repr(outputs))
        with self.assertRaises(KeyError):
            score_pair({"termination": "completed", "grade": {"passed": True}})


if __name__ == "__main__":
    unittest.main()
