"""Currency rendering at the transactional agent's synthesis and read-back boundaries."""

import asyncio
from contextlib import closing
from importlib.util import find_spec
import unittest
from unittest.mock import patch

from runner.calls import simulation_bank_options
from tx_voice import ReadbackNumberGate, TxBank, format_for_tts


class RupeeFormattingTest(unittest.TestCase):
    def test_currency_amounts(self):
        for raw, words in (
            ("INR 0.00", "0 rupees"), ("₹0.01", "0 rupees and 1 paisa"),
            ("₹ 1", "1 rupee"), ("inr\u00a01.10", "1 rupee and 10 paise"),
            ("INR1.1", "1 rupee and 10 paise"), ("1.01 INR", "1 rupee and 1 paisa"),
            ("50₹", "50 rupees"), ("₹12,34,567.89", "1,234,567 rupees and 89 paise"),
            ("INR 1,234,567.89", "1,234,567 rupees and 89 paise"),
            ("Rs. 2,450.50", "2,450 rupees and 50 paise"), ("Rs 2,450.50", "2,450 rupees and 50 paise"),
            ("₹1.5 lakh", "150,000 rupees"), ("0.25 crore INR", "2,500,000 rupees"),
            ("-₹10.01", "minus 10 rupees and 1 paisa"), ("INR -1.05", "minus 1 rupee and 5 paise"),
            ("₹1.25 rupees", "1 rupee and 25 paise"), ("7.50 rupees", "7 rupees and 50 paise"),
            ("INR 500, including ₹5.", "500 rupees, including 5 rupees."),
            ("The account is in INR.", "The account is in Indian rupees."),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(format_for_tts(raw), words)
                self.assertEqual(format_for_tts(words), words)

    def test_only_rewrites_complete_amounts(self):
        raw = ("USD 12.50, $20, €15 and GBP 2.05. OTP 123456, card 2001, term 12 months. "
               "IDs SPINR123, TX-INR-2026, INR123-A, ref_INR200, INR.csv, INR/USD, Rs, RS-123. "
               "INR 12,34 or ₹1.123 or ₹10ABC.")
        self.assertEqual(format_for_tts(raw), raw)


class CurrencyTokenAuditTest(unittest.TestCase):
    def test_malformed_amounts_dont_match_a_shorter_numeric_tail(self):
        gate = ReadbackNumberGate()
        for frame in ("I will convert {} into a 6-month EMI.", "The fee is {}. Do you confirm?"):
            for token in ("1,99 rupees", "2,99 rupees", "1,99.00 rupees", "1,99 rupees and zero paise",
                          "1,99.00", "1,,99 rupees", "INR 99,,1", "99.00,1", "1, INR 99.00", "99 rupees, 1",
                          "1, 99 rupees", "one 99.00 rupees"):
                with self.subTest(frame=frame, token=token):
                    verdict = gate.verify_transcript(frame.format("INR 99.00"), frame.format(token))
                    self.assertFalse(verdict.verified, verdict)

        verdict = gate.verify_transcript("The fee is INR 1,99.00.", "The fee is 99 rupees.")
        self.assertEqual(verdict.reason, "unparsed_expected_commitments")
        for expected, malformed in (("INR 0.99", "1,99 paise"), ("INR 9900000.00", "1,99 lakh"),
                                    ("USD 99.00", "1,99.00 dollars")):
            with self.subTest(malformed=malformed):
                self.assertFalse(gate.verify_transcript(f"Pay {expected}.", f"Pay {malformed}.").verified)

    def test_comma_separated_expected_terms_date_and_card_are_preserved(self):
        gate = ReadbackNumberGate()
        expected = "Card ending in two zero zero one, INR 1234567.89, six months, 12 November 2026."
        for amount in ("12,34,567.89 rupees", "1,234,567.89 rupees", "12,34,567 rupees and 89 paise", "Rs.1,234,567.89"):
            with self.subTest(amount=amount):
                verdict = gate.verify_transcript(expected, f"Card ending in 2001, {amount}, 6 months, November 12, 2026.")
                self.assertTrue(verdict.verified, verdict.missing)

        verdict = gate.verify_transcript("The fee is INR 99.00.", "The fee is 99 rupees, 1.")
        self.assertEqual(verdict.missing, [{"kind": "extra_digits_next_to_amount", "value": "1"}])

    def test_bank_emi_offer_without_and_with_malformed_grouping(self):
        gate = ReadbackNumberGate()
        options = simulation_bank_options({"id": "currency-comma-emi", "subject": "C018", "calling_from": "registered"})
        with closing(TxBank(**options)) as bank:
            bank.enable_spoken_transactions(caller_identity=False)
            self.assertTrue(bank.invoke("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23",
                                                            "mobile_last4": ""})["ok"])
            before = bank.snapshot()
            proposal = bank.invoke("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12})
            self.assertTrue(proposal["ok"], proposal)
            expected = proposal["readback"]
            spoken = format_for_tts(expected)
            self.assertIn("14,635 rupees and 24 paise into a 12-month E.M.I.", spoken)
            self.assertTrue(gate.verify_transcript(expected, spoken).verified)
            corrupted = spoken.replace("14,635 rupees and 24 paise", "123,14,635 rupees and 24 paise", 1)
            verdict = gate.verify_transcript(expected, corrupted)
            self.assertFalse(verdict.verified, verdict)
            bank.on_played(expected, readback_audit=verdict.to_dict())
            bank.on_caller("Yes, please go ahead.")
            self.assertFalse(bank.invoke("commit_action", {"proposal_id": proposal["proposal_id"]})["ok"])
            self.assertEqual(bank.snapshot(), before)

            # These descriptive words are outside the numeric gate's scope.
            self.assertTrue(gate.verify_transcript(expected, spoken.replace("Skyloom Appliances", "Other Store")).verified)
            self.assertTrue(gate.verify_transcript("Block card ending in 2001.", "Unblock card ending in 2001.").verified)


VOICE_INSTALLED = all(find_spec(module) is not None for module in ("pipecat", "webrtcvad", "numpy"))


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class CurrencyAuditTest(unittest.TestCase):
    def test_recorded_pcm_and_currency_decisions(self):
        from tools.check_currency_speech import check

        faithful, clipped = check()["cases"]
        self.assertTrue(faithful["replay_verified"])
        self.assertEqual(faithful["heard_amounts"], [["INR", 1639147], ["INR", 175623]])
        self.assertEqual(faithful["original_call"]["writes"], 0)
        self.assertFalse(clipped["replay_verified"])
        self.assertEqual(clipped["heard_amounts"], [["USD", 1463500]])
        self.assertEqual(clipped["original_call"]["writes"], 1)

    def test_expected_amount_agrees_with_its_spoken_form(self):
        from tx_voice import ReadbackNumberGate

        gate = ReadbackNumberGate()
        for amount in ("₹0.01", "INR1.1", "INR 12,34,567.89", "50₹", "₹1.5 lakh", "INR -1.05"):
            with self.subTest(amount=amount):
                terms = f"Pay {amount}."
                audit = gate.verify_transcript(terms, format_for_tts(terms))
                self.assertTrue(audit.verified, audit.missing)
                self.assertEqual(len(audit.expected["amount_slots"]), 1)

        missing = gate.verify_transcript("Refund INR -1.05.", "Refund 1 rupee and 5 paise.").missing
        self.assertEqual(missing[0]["display"], "INR -1.05")

    def test_reported_logging_only_offer_and_same_number_dollar_control(self):
        from tx_voice import ReadbackNumberGate

        # The appendix transcribed this clipped offer separately from the subsequent receipt.
        historical_offer = (
            "Please confirm that you want me to convert the Skylum appliance's purchase on November twelfth "
            "twenty twenty six for inner fourteen thousand six hundred and thirty five dollars."
        )
        terms = ("Please confirm that you want me to convert the Skyloom Appliances purchase on 12 November 2026 "
                 "for INR 14635.24 into a 12-month EMI, with regular installments of INR 1365.96, a final "
                 "installment of INR 1365.91, and a total due of INR 16391.47 including INR 1756.23 interest. "
                 "Do you confirm?")
        gate = ReadbackNumberGate()
        historical = gate.verify_transcript(terms, historical_offer)
        self.assertFalse(historical.verified)
        self.assertEqual([(a["minor"], a["currency"]) for a in historical.spoken["amount_slots"]], [(1463500, "USD")])
        self.assertEqual(len(historical.expected["amount_slots"]), 5)
        for words in ("inner $14,635.24", "fourteen thousand six hundred and thirty five dollars and twenty four cents"):
            with self.subTest(words=words):
                audit = gate.verify_transcript("Pay INR 14635.24.", f"Pay {words}.")
                self.assertFalse(audit.verified)
                self.assertEqual(audit.missing[0]["detail"], "currency_mismatch")
        faithful = gate.verify_transcript(terms, format_for_tts(terms))
        self.assertTrue(faithful.verified, faithful.missing)

    def test_second_recognition_can_resolve_unclear_speech_but_cannot_clear_explicit_currency_conflict(self):
        from tx_voice import ReadbackNumberGate

        gate = ReadbackNumberGate()
        expected = "The fee is INR 20.50."
        faithful = "The fee is twenty rupees and fifty paise."
        for primary in ("The fee is twenty dollars and fifty cents.", "The fee is INR 20.50 dollars."):
            with self.subTest(primary=primary), patch.object(gate._auditor, "_transcribe", side_effect=[primary, faithful]) as read:
                audit = gate.audit_pcm_sync(expected, bytes(320))
                self.assertFalse(audit["verified"])
                self.assertEqual(audit["transcript"], primary)
                self.assertEqual(read.call_count, 1)
        with patch.object(gate._auditor, "_transcribe", side_effect=["The fee is…", faithful]):
            audit = gate.audit_pcm_sync(expected, bytes(320))
            self.assertTrue(audit["verified"], audit["missing"])
            self.assertEqual(audit["primary_transcript"], "The fee is…")


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class AgentCurrencySpeechTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_frames_for_ordinary_reply_offer_repeat_and_receipt(self):
        from pipecat.frames.frames import TTSSpeakFrame
        from pipecat.processors.frame_processor import FrameDirection

        from agent.model import ModelReply, ScriptedModel, ToolCall
        from agent.voice.providers import FakeSTT, FakeTTS
        from runner.budget import Caps
        from runner.calls import simulation_bank_options
        from tx_voice import ReadbackNumberGate, TxVoiceConfig, TxVoiceBank, WithdrawalHoldConfig
        from tx_voice.adapters.bank_v2 import AgentV2
        from tx_voice.pipecat_pipeline import TxVoicePipeline

        class RecordingTTS(FakeTTS):
            def __init__(self):
                super().__init__()
                self.texts = []

            async def process_frame(self, frame, direction):
                if direction is FrameDirection.DOWNSTREAM and isinstance(frame, TTSSpeakFrame):
                    self.texts.append(frame.text)
                await super().process_frame(frame, direction)

        bank = TxVoiceBank(**simulation_bank_options({"id": "currency-speech", "subject": "C018", "calling_from": "registered"}))
        proposal_id = None
        ordinary = "The minimum purchase is ₹5,000.00. An example of interest is INR 1.05."
        model = ScriptedModel([
            ModelReply(text=ordinary),
            ModelReply(tool_calls=(
                ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""}),
                ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}),
            )),
            lambda messages, tools: ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": proposal_id}),)),
        ])
        model.caps = Caps(agent_chars=2_000)  # The offline fixture speaks the entire offer twice.
        stt, tts = FakeSTT(), RecordingTTS()
        gate = ReadbackNumberGate(transcribe_pcm=lambda pcm, rate: tts.texts[-1])
        voice = TxVoicePipeline(AgentV2(model, bank), stt, tts, vad=True, readback_auditor=gate,
                                tx_config=TxVoiceConfig(withdrawal_hold=WithdrawalHoldConfig(0, 0)))

        async def turn(words, occurrence):
            bank.register_voice_occurrence(occurrence)
            stt.expect(words)
            await voice.input_pcm(bytes((1, 2)) * 320, source_occurrence=occurrence)
            await voice.caller_end(source_occurrence=occurrence)
            async with asyncio.timeout(8):
                while True:
                    event = await voice.events.get()
                    self.assertNotEqual(event.kind, "error", event.reason)
                    if event.kind == "audio_end":
                        break
            audit = await voice.await_readback_audit(event.turn_id)
            if audit is not None:
                self.assertTrue(audit["verified"], audit["missing"])
            self.assertTrue(voice.ack_played(event.turn_id, completed=True, delivered_text=event.text))
            return event.text

        try:
            await voice.start()
            self.assertEqual(await turn("What is the minimum purchase?", 1), ordinary)
            self.assertEqual(tts.texts[-1], "The minimum purchase is 5,000 rupees. An example of interest is 1 rupee and 5 paise.")

            offer = await turn("My DOB is 23 Sept 1991, convert Skyloom to 12 months.", 2)
            proposal_id = next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal")
            self.assertIn("INR 14635.24", offer)
            spoken_offer = tts.texts[-1]
            self.assertEqual(await turn("Yes, I", 3), offer)
            self.assertEqual(tts.texts[-1], spoken_offer)
            self.assertTrue(any(e["kind"] == "confirmation_repeat_requested" for e in bank.audit))

            receipt = await turn("Yes, I confirm.", 4)
            self.assertTrue(receipt.startswith("I've converted"), receipt)
            self.assertTrue(any(e.get("receipt_complete") for e in bank.audit))
            self.assertEqual(sum(e["kind"] == "state_delta" for e in bank.audit), 1)
            self.assertEqual(len(tts.texts), 4)
            for text in tts.texts[1:]:
                for amount in ("14,635 rupees and 24 paise", "1,365 rupees and 96 paise", "1,365 rupees and 91 paise",
                               "16,391 rupees and 47 paise", "1,756 rupees and 23 paise"):
                    self.assertIn(amount, text)
                self.assertNotRegex(text, r"INR|₹")
        finally:
            await voice.close()
            bank.close()
