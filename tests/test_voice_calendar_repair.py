from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from agent import ModelReply, ScriptedModel, ToolCall
from agent.spoken_input import ambiguous_birthday, complete_partial_birthday, partial_birthday, registered_birthday
from bank import Bank
from bank.fixtures import fixture
from runner.calls import agent_class_for


class NamedBirthdayTests(unittest.TestCase):
    def test_date_belongs_to_the_caller_and_not_another_referenced_day(self):
        named = {
            "My birthday is April third nineteen ninety one.": "1991-04-03",
            "I was born 25 March 1987.": "1987-03-25",
            "My name is Aisha. Born on January twelfth nineteen seventy six.": "1976-01-12",
            "Gurdeep Singh Sandhu is the name on the account. Birthday 7 November 1985. Phone number ending 2957.": "1985-11-07",
            "Can you help? Ji, date of birth 1 November 1994 hai.": "1994-11-01",
            "Mera naam Longjam Iromcha Meitei hai. Date of birth 27 August 1999, aur mobile ke last four 9053.": "1999-08-27",
            "Then 8 December 1970 for the date of birth, and my phone ends in 1234.": "1970-12-08",
        }
        for text, expected in named.items():
            with self.subTest(text=text):
                self.assertEqual(registered_birthday(text), expected)
        for text in ("The order was on January 12, 1976.", "My sister was born on 25 March 1987.",
                     "If my birthday is 12 January 1976, can you verify me?",
                     "Her birthday is April 3, 1991.", "My birthday is 3 April 1991 or 4 March 1991.",
                     "Was my card charged on 3 April 1991?", "My birthday is February 29, 1991."):
            with self.subTest(text=text):
                self.assertIsNone(registered_birthday(text, answering=True))

    def test_ambiguous_digits_need_an_independent_named_month(self):
        parts, ask = partial_birthday("My birthday is 04/03/1991.")
        self.assertIn("just the month name", ask)
        self.assertEqual(complete_partial_birthday(parts, "I was born in April."), "1991-04-03")
        self.assertEqual(complete_partial_birthday(parts, "March."), "1991-03-04")
        for answer in ("3", "4", "June", "April or March", "My purchase was in April.", "Not April.", "Yes."):
            self.assertIsNone(complete_partial_birthday(parts, answer), answer)
        for text in ("The purchase happened on 04/03/1991.", "My birthday is 13/03/1991.",
                     "If my birthday is 04/03/1991, could you check?", "My birthday is 04/03/1991 or 05/03/1991."):
            self.assertIsNone(ambiguous_birthday(text), text)

    def test_contact_date_clarification_happens_before_any_model_attempt(self):
        # The contact path has no card/purchase catalog to prefetch. Both actual interpretations
        # still require a named month even when a scripted model would immediately choose one.
        account = fixture()["accounts"]["C008"]
        proposal = ModelReply(tool_calls=(ToolCall("verify_identity", {
            "full_name": "", "mobile_last4": "", "date_of_birth": "1976-12-01"}),))
        for full, fresh in ((True, True), (True, False), (False, True)):
            with self.subTest(played=full, trusted=fresh):
                bank = Bank(caller_number=account["mobile"])
                self.addCleanup(bank.close)
                agent = agent_class_for("v1")(ScriptedModel([proposal, ModelReply("What can I help you with?")]), bank)
                ask = agent.respond("Please update my mobile. My date of birth is 01/12/1976.")
                self.assertIn("month name", ask)
                self.assertFalse(agent.model_events)
                self.assertFalse(any(e["kind"] == "tool_call" for e in bank.audit))
                first = next(e["seq"] for e in bank.audit if e["kind"] == "caller")
                agent.mark_played(ask if full else "", completed=full)
                if full and fresh:
                    agent.respond("January.", trusted=True)
                    verification = next(e for e in bank.audit if e["kind"] == "tool_call" and e["name"] == "verify_identity")
                    self.assertEqual(verification["args"]["date_of_birth"], "1976-01-12")
                else:
                    # Exercise the production DOB turn transition independently of identity guard responses.
                    event = bank.on_caller("January.", trusted=fresh)
                    played = next(e for e in reversed(bank.audit) if e["kind"] == "played")
                    evidence = {}
                    agent._birthday_question(event, played, evidence)
                    self.assertNotIn("birthday", evidence)
                self.assertLess(first, bank.audit[-1]["seq"])


@unittest.skipUnless(find_spec("deepgram"), "Requires the optional speech runtime")
class LocalDOBSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_recent_bound_pcm_is_exposed_and_no_provider_socket_opens(self):
        from agent.voice.dob_recovery import DOBRecovery, DOB_SOURCE, RATE

        sock = object()
        word = SimpleNamespace(word="04/03/1991", start=1.0, end=3.4)
        primary = SimpleNamespace(channel=SimpleNamespace(alternatives=[SimpleNamespace(words=[word])]))
        frame = SimpleNamespace(result=primary, metadata={DOB_SOURCE: sock, "source_occurrence": 3})
        provider = AsyncMock()
        ring = DOBRecovery(provider, {}, 15)
        ring.capture(sock, 0, bytes(5 * RATE * 2))
        recognizer = AsyncMock(return_value={"outcome": "no_transcript", "segments": []})
        with patch("agent.voice.local_dob.recognize", recognizer):
            for source in (None, -1, True):
                frame.metadata["source_occurrence"] = source
                self.assertEqual((await ring.recover_local(frame, 1.0, 3.4))["outcome"], "unbound_or_invalid_word")
            self.assertEqual(recognizer.await_count, 0)
            frame.metadata["source_occurrence"] = 3
            result = await ring.recover_local(frame, 1.0, 3.4)
            self.assertEqual(result["submitted_samples"], 0)
            self.assertEqual(result["source_occurrence"], 3)
            self.assertLessEqual(result["local_samples"], RATE * 5)
            self.assertEqual((await ring.recover_local(frame, 1.0, 3.4))["outcome"], "local_span_limit")
            self.assertEqual(recognizer.await_count, 1)
            self.assertEqual(ring.attempts, [])
            provider.assert_not_called()

    def test_only_recorded_portion_of_local_words_can_supply_the_month(self):
        from agent.voice.dob_words import DOBToken
        from agent.voice.local_dob import grounded_local_date

        token = DOBToken(None, "01/12/1976", 1.0, 3.9)
        words = [("January", .02, .60), ("twelfth", .61, 1.0), ("nineteen", 1.1, 1.5),
                 ("seventy", 1.6, 2.1), ("six", 2.2, 2.6)]
        observed = {"method": "offline_windows_dictation", "window_start_seconds": .88, "window_end_seconds": 4.02,
                    "secondary_prefix_seconds": .25, "segments": [{"words": [
                        {"word": w, "start": a, "end": b} for w, a, b in words]}]}
        self.assertEqual(grounded_local_date(token, observed), "12 January 1976")
        observed["segments"][0]["words"][0]["end"] = .24
        self.assertIsNone(grounded_local_date(token, observed))

    def test_local_alternatives_can_resolve_a_day_homophone_but_cannot_supply_an_absent_month(self):
        from agent.voice.dob_words import DOBToken
        from agent.voice.local_dob import grounded_local_date

        def reading(words):
            return {"words": [{"word": w, "start": .3 + i * .25, "end": .5 + i * .25}
                              for i, w in enumerate(words.split())]}

        token = DOBToken(None, "12/04/1988", 0, 3)
        top = reading("for december nineteen eighty eight")
        candidate = reading("four december nineteen eighty eight")
        top["alternatives"] = [candidate]
        observation = {"window_start_seconds": 0, "window_end_seconds": 3, "secondary_prefix_seconds": .25,
                       "segments": [top]}
        self.assertEqual(grounded_local_date(token, observation), "4 December 1988")
        for text in ("four twelve slash nineteen eighty eight", "some day nineteen eighty eight",
                     "the fourth of december nineteen eighty seven", "november fourth nineteen eighty eight",
                     "not december fourth nineteen eighty eight", "december nineteen ninety"):
            with self.subTest(text=text):
                observation["segments"] = [{**reading(text), "alternatives": [candidate]}]
                self.assertIsNone(grounded_local_date(token, observation))
        observation["segments"] = [{**top, "alternatives": [candidate, reading("april twelfth nineteen eighty eight")]}]
        self.assertIsNone(grounded_local_date(token, observation))
