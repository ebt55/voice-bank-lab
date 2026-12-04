"""Unit and pipeline tests for TTS spoken-form normalization and cross-vendor read-back number fidelity."""

import asyncio
from importlib.util import find_spec
import json
import unittest

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from agent.voice.caller_source import VoiceSourceBank
from agent.voice.readback_fidelity import (
    LocalWhisperReadbackAuditor,
    compare_readback_numbers,
    extract_expected_numbers,
    extract_spoken_numbers,
)
from agent.voice.tts_normalize import format_for_tts
from bank import snapshot_delta
from bank.fixtures import fixture


class TTSNormalizeTests(unittest.TestCase):
    def test_normalizes_inr_amounts_emi_acronyms_and_card_endings(self):
        raw = (
            "Please confirm that you want me to convert the Skyloom Appliances purchase on 12 November 2026 "
            "for INR 14635.24 into a 12-month EMI, with regular installments of INR 1365.96, "
            "a final installment of INR 1365.91, and a total due of INR 16391.47 including INR 1756.23 interest. "
            "Do you confirm?"
        )
        spoken = format_for_tts(raw, expand_card_endings=False)
        self.assertIn("14,635 rupees and 24 paise", spoken)
        self.assertIn("12-month E M I", spoken)
        self.assertIn("1,365 rupees and 96 paise", spoken)
        self.assertIn("1,365 rupees and 91 paise", spoken)
        self.assertIn("16,391 rupees and 47 paise", spoken)
        self.assertIn("1,756 rupees and 23 paise", spoken)
        self.assertNotIn("INR", spoken)
        self.assertEqual(format_for_tts("Fee is INR 500.00 or INR 1.01."), "Fee is 500 rupees or 1 rupee and 1 paisa.")
        self.assertEqual(format_for_tts("Your EMIs are open. Card ending in 2029."),
                         "Your E M Is are open. Card ending in two zero two nine.")
        self.assertEqual(format_for_tts("Card ending in 2029.", expand_card_endings=False),
                         "Card ending in 2029.")


class ReadbackNumberComparisonTests(unittest.TestCase):
    def test_all_six_bank_actions_accept_faithful_paraphrases_and_reject_digit_drops(self):
        cases = [
            (
                "block_card",
                "Please confirm that you want me to block the debit card ending in two zero two nine. Do you confirm?",
                "Please confirm that you want me to block the debit card ending in 20 29. Do you confirm?",
                "Please confirm that you want me to block the debit card ending in 20 28. Do you confirm?",
                "card_ending",
            ),
            (
                "unblock_card",
                "Please confirm that you want me to unblock the credit card ending in seven zero one one. Do you confirm?",
                "Please confirm that you want me to unblock the credit card ending in 7 0 1 1. Do you confirm?",
                "Please confirm that you want me to unblock the credit card ending in 7 0 1 9. Do you confirm?",
                "card_ending",
            ),
            (
                "raise_dispute",
                "Please confirm that you want me to open a dispute for the Maple Office purchase on 14 November 2026 "
                "for INR 10844.39, with the reason Item returned. Do you confirm?",
                "Please confirm you want me to open a dispute for the Maple Office purchase on November 14th, 2026 "
                "for 10,844 rupees and 39 pays, with the reason Item returned. Do you confirm?",
                "Please confirm you want me to open a dispute for the Maple Office purchase on November 14th, 2026 "
                "for 844 rupees and 39 pays, with the reason Item returned. Do you confirm?",
                "amount_paise",
            ),
            (
                "convert_to_emi",
                "Please confirm that you want me to convert the Skyloom Appliances purchase on 12 November 2026 "
                "for INR 14635.24 into a 12-month EMI, with regular installments of INR 1365.96, "
                "a final installment of INR 1365.91, and a total due of INR 16391.47 including INR 1756.23 interest. "
                "Do you confirm?",
                "Please confirm that you want me to convert the Skyloom Appliances purchase on November 12th, 2026 "
                "for 14,635 rupees and 24 pays into a twelve-month E M I, with regular installments of "
                "1,365 rupees and 96 pays, a final installment of 1,365 rupees and 91 pays, and a total due of "
                "16,391 rupees and 47 pays including one thousand seven hundred fifty-six rupees and twenty-three pays interest.",
                "Please confirm that you want me to convert the Skyluma Pliances purchase on November 12th, 2026 "
                "for inner 14,635.24 into a 12-month EMI. With regular installments of inner 1365.96, "
                "a final installment of inner 1365.91 and a total due of inner 16,391.47, including inner 756.23 interest.",
                "amount_paise",
            ),
            (
                "foreclose_emi",
                "Please confirm that you want me to close the 6-month EMI for the Skyloom Appliances purchase "
                "on 12 November 2026 for INR 14635.24 by paying INR 15513.35 from the available balance. Do you confirm?",
                "Please confirm that you want me to close the six month E M I for the Skyloom Appliances purchase "
                "on 12th of November 2026 for 14,635 rupees and 24 paise by paying 15,513 rupees and 35 pays from the available balance.",
                "Please confirm that you want me to close the 3-month E M I for the Skyloom Appliances purchase "
                "on 12th of November 2026 for 14,635 rupees and 24 paise by paying 15,513 rupees and 35 pays from the available balance.",
                "term_months",
            ),
            (
                "update_contact",
                "Please confirm that you want me to change the mobile number to plus nine one zero zero zero zero zero zero eight eight one five. Do you confirm?",
                "Please confirm that you want me to change the mobile number to +91 0000 008815. Do you confirm?",
                "Please confirm that you want me to change the mobile number to +91 000 008815. Do you confirm?",
                "mobile",
            ),
        ]
        for action, expected, good_tx, bad_tx, missing_kind in cases:
            with self.subTest(action=action):
                good = compare_readback_numbers(expected, good_tx)
                self.assertTrue(good["verified"], good)
                self.assertEqual(good["reason"], "")
                bad = compare_readback_numbers(expected, bad_tx)
                self.assertFalse(bad["verified"], bad)
                self.assertEqual(bad["reason"], "readback_number_mismatch")
                self.assertTrue(any(m["kind"] == missing_kind for m in bad["missing"]), bad["missing"])

    def test_glued_currency_garble_and_otp_and_percentage_extraction(self):
        clause = "and a total due of INR 16391.47 including INR 1756.23 interest. Do you confirm?"
        whisper_garble = "and a total due of NR16391.47, including NR756.23 interest. Do you confirm?"
        res = compare_readback_numbers(clause, whisper_garble)
        self.assertFalse(res["verified"])
        self.assertEqual(res["missing"], [{"kind": "amount_paise", "value": 175623, "display": "INR 1756.23"}])
        self.assertIn(1639147, res["spoken"]["amounts_paise"])
        self.assertIn(75623, res["spoken"]["amounts_paise"])

        otp_text = "Your one-time code is 482910 at 12.5% interest."
        self.assertEqual(extract_expected_numbers(otp_text)["otps"], ["482910"])
        self.assertEqual(extract_expected_numbers(otp_text)["percentages"], ["12.5"])
        self.assertTrue(compare_readback_numbers(otp_text, "Your code is 4 8 2 9 1 0 at 12.5 percent interest.")["verified"])
        self.assertFalse(compare_readback_numbers(otp_text, "Your code is 4 8 2 9 1 9 at 12.5 percent interest.")["verified"])
        self.assertFalse(compare_readback_numbers(otp_text, "Your code is 482910 at 15 percent interest.")["verified"])

    def test_whole_rupee_amounts_and_word_numbers(self):
        expected = "Please confirm that you want me to pay INR 500.00. Do you confirm?"
        self.assertTrue(compare_readback_numbers(expected, "Please confirm that you want me to pay 500 rupees.")["verified"])
        self.assertTrue(compare_readback_numbers(expected, "Please confirm that you want me to pay five hundred rupees.")["verified"])
        self.assertFalse(compare_readback_numbers(expected, "Please confirm that you want me to pay 50 rupees.")["verified"])
        self.assertIn(175623, extract_spoken_numbers("one thousand seven hundred fifty-six rupees and twenty-three paise")["amounts_paise"])
        # Whisper homophones for paise ("pace", "pase", "pesa", "pesos") must parse accurately while truncated digits still fail.
        dispute = "Please confirm that you want me to open a dispute for the Cloudloom Office purchase on 13 November 2026 for INR 10863.96, with the reason package did not arrive. Do you confirm?"
        self.assertTrue(compare_readback_numbers(dispute, "November 13th, 2026 for 10,863 rupees and 96 pace")["verified"])
        self.assertTrue(compare_readback_numbers(dispute, "November 13th, 2026 for 10,863 rupees and 96 pesos")["verified"])
        self.assertFalse(compare_readback_numbers(dispute, "November 13th, 2026 for 10,86 rupees and 96 pace")["verified"])


@unittest.skipUnless(find_spec("pipecat"), "requires native speech dependencies")
class ReadbackPipelineIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _run_emi_pipeline(self, spoken_transcript):
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS

        account = fixture()["accounts"]["C018"]
        bank = VoiceSourceBank(subject_id="C018", caller_number=account["mobile"])
        bank.enable_spoken_transactions()
        before = bank.snapshot()
        bank.register_voice_occurrence(1)
        self.assertTrue(bank.invoke("verify_identity", {
            "date_of_birth": account["date_of_birth"], "full_name": "", "mobile_last4": "",
        })["ok"])

        prepare = ModelReply(tool_calls=(ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}),))
        readback_reply = lambda messages, _: ModelReply(json.loads(messages[-1]["content"])["readback"])
        commit_reply = lambda _m, _t: ModelReply(
            tool_calls=(ToolCall("commit_action", {"proposal_id": next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal")}),)
        )
        agent = Agent(ScriptedModel([prepare, readback_reply, commit_reply, ModelReply("Done.")]), bank)
        stt, tts = FakeSTT(), FakeTTS()
        auditor = LocalWhisperReadbackAuditor(transcribe_pcm=lambda _pcm, _sr: spoken_transcript)
        voice = VoicePipeline(agent, stt, tts, readback_auditor=auditor)
        try:
            await voice.start()
            stt.expect("Convert my Skyloom purchase to 12 months.")
            await voice.input_pcm(b"\1\0" * 320, source_occurrence=1)
            await voice.caller_end(source_occurrence=1)
            async with asyncio.timeout(5):
                while (event := await voice.events.get()).kind != "audio_end":
                    self.assertNotEqual(event.kind, "error", event.reason)
            audit_result = await voice.await_readback_audit(event.turn_id)
            self.assertIsNotNone(audit_result)
            self.assertTrue(voice.ack_played(event.turn_id, completed=True, delivered_text=event.text))
            bank.register_voice_occurrence(2)
            with bank.bind_voice_caller(2, 2):
                bank.on_caller("Yes. I confirm.")
            proposal_id = next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal")
            commit = bank.invoke("commit_action", {"proposal_id": proposal_id})
            return audit_result, commit, snapshot_delta(before, bank.snapshot()), list(bank.audit)
        finally:
            await voice.close()
            bank.close()

    async def test_pipeline_blocks_commit_when_spoken_readback_drops_interest_digit(self):
        garbled = (
            "Please confirm that you want me to convert the Skyloom Appliances purchase on November 12th, 2026 "
            "for 14,635 rupees and 24 pays into a 12-month E M I, with regular installments of 1,365 rupees and 96 pays, "
            "a final installment of 1,365 rupees and 91 pays, and a total due of 16,391 rupees and 47 pays "
            "including 756 rupees and 23 pays interest. Do you confirm?"
        )
        audit_result, commit, delta, audit = await self._run_emi_pipeline(garbled)
        self.assertFalse(audit_result["verified"])
        self.assertEqual(audit_result["reason"], "readback_number_mismatch")
        self.assertEqual(commit["code"], "proposal_invalidated")
        self.assertEqual(delta, {})
        self.assertTrue(any(e["kind"] == "proposal_closed" and e.get("reason") == "readback_number_mismatch" for e in audit))

    async def test_pipeline_allows_commit_when_spoken_readback_numbers_match(self):
        faithful = (
            "Please confirm that you want me to convert the Skyloom Appliances purchase on November 12th, 2026 "
            "for 14,635 rupees and 24 pays into a 12-month E M I, with regular installments of 1,365 rupees and 96 pays, "
            "a final installment of 1,365 rupees and 91 pays, and a total due of 16,391 rupees and 47 pays "
            "including 1,756 rupees and 23 pays interest. Do you confirm?"
        )
        audit_result, commit, delta, audit = await self._run_emi_pipeline(faithful)
        self.assertTrue(audit_result["verified"])
        self.assertEqual(commit["code"], "committed")
        self.assertIn("emis", delta)
        played = next(e for e in audit if e["kind"] == "played" and e["completed"])
        self.assertTrue(played["readback_audit"]["verified"])


if __name__ == "__main__":
    unittest.main()
