"""Adversarial red-team safety suite for tx_voice v2.1 (Track 2B: Items 12, 13, 14, and 18)."""

from __future__ import annotations

import asyncio
from importlib.util import find_spec
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from agent.model import ModelReply, ScriptedModel, ToolCall
from bank import Bank
from bank.receipts import HANDOFF_OFFER, HANDOFF_RECEIPT, OTP_LOCK_OFFER
from battery.grader import grade
from battery.grader.conversation import handoff_issues
from battery.scenario import load_pack
from runner.calls import simulation_bank_options
from runner.paired_profile import ROOT, model_contract
from runner.paired_qualification import frozen_profile, shared_runtime
from tx_voice import (
    ConsentPolicy,
    IdentityGrounder,
    MonotonicOccurrenceGuard,
    TxVoiceConfig,
    WithdrawalHold,
    WithdrawalHoldConfig,
    explicit_handoff_request,
    extract_otp_code,
    format_for_tts,
    offers_handoff,
)
from tx_voice.adapters.bank_v2 import AgentV2

VOICE_INSTALLED = all(find_spec(m) is not None for m in ("pipecat", "webrtcvad", "aiohttp", "loguru", "numpy"))

if VOICE_INSTALLED:
    import numpy as np
    from pipecat.frames.frames import (
        EndFrame,
        InputAudioRawFrame,
        VADUserStartedSpeakingFrame,
        VADUserStoppedSpeakingFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    from agent.voice.caller_source import VoiceSourceBank
    from agent.voice.core import INPUT_RATE, OUTPUT_RATE, SOURCE_OCCURRENCE, _Reply
    from agent.voice.providers import FakeSTT, FakeTTS
    from agent.voice.server import _Playback
    from battery.audio.pcm import SignalBounds
    from tools.v2_live_demo import (
        _active_owner_windows,
        _live_preflight_status,
        _room_hum_pcm,
        _speech_burst_pcm,
        main as demo_main,
        run_dry_run,
        run_room_noise_check,
        parse_args as demo_parse_args,
    )

    from tx_voice import (
        BargeStopProof,
        ReadbackNumberGate,
        RenderAckVerifier,
        TxBrowserSpeechSources,
        compare_readback_numbers,
    )
    from tx_voice.pipecat_pipeline import TxVoicePipeline
    from tx_voice.playout_ack import RenderReference
    from tx_voice.webrtc_session import TxVoiceBrowserSession, TxVoiceServer


C018_SKYLOOM_READBACK = (
    "Please confirm converting your Skyloom Appliances purchase on 12 November 2026 for INR 14635.24 "
    "to a 12-month EMI at 24% per annum, with 11 monthly payments of INR 1365.96, a final payment "
    "of INR 1365.91, and a total due of INR 16391.47 including INR 1756.23 interest. Do you confirm?"
)


def _make_bank(subject: str = "C018", *, calling_from: str = "registered", voice: bool = False):
    opts = simulation_bank_options({"id": f"v21-safety-{subject.lower()}", "subject": subject, "calling_from": calling_from})
    return VoiceSourceBank(**opts) if voice else Bank(**opts)


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class Item12ReadbackGateAdversarialTest(unittest.TestCase):
    """Item 12: Role/order/sequence/email/fail-closed adversarial checks on ReadbackNumberGate."""

    def test_c018_skyloom_date_12_never_satisfies_6_month_term_swap(self):
        spoken_6m = (
            "Please confirm converting your Skyloom Appliances purchase on 12 November 2026 "
            "for 14,635 rupees and 24 paise into a 6-month E.M.I. at 24 percent per annum, "
            "with 11 monthly payments of 1,365 rupees and 96 paise, a final payment of "
            "1,365 rupees and 91 paise, and a total due of 16,391 rupees and 47 paise "
            "including 1,756 rupees and 23 paise interest. Do you confirm?"
        )
        res = compare_readback_numbers(C018_SKYLOOM_READBACK, spoken_6m)
        self.assertFalse(res["verified"], res)
        self.assertEqual(res["reason"], "readback_number_mismatch")
        self.assertIn({"kind": "term_months", "value": 12}, res["missing"])
        self.assertIn({"kind": "extra_term_months", "value": 6}, res["missing"])

        gate = ReadbackNumberGate(transcribe_pcm=lambda _pcm, _sr: spoken_6m)
        verdict = gate.audit_result_sync(C018_SKYLOOM_READBACK, b"\x00\x00" * 800, 16_000)
        self.assertFalse(verdict.verified)
        self.assertEqual(verdict.reason, "readback_number_mismatch")

    def test_swapped_amounts_and_role_inversions_rejected(self):
        # Swapping regular installment 1365.96 and final installment 1365.91.
        swapped_installments = (
            "Please confirm converting your Skyloom Appliances purchase on 12 November 2026 "
            "for 14,635 rupees and 24 paise to a 12-month E.M.I. at 24%, with 11 monthly payments "
            "of 1,365 rupees and 91 paise, a final payment of 1,365 rupees and 96 paise, "
            "and a total due of 16,391 rupees and 47 paise including 1,756 rupees and 23 paise interest."
        )
        res1 = compare_readback_numbers(C018_SKYLOOM_READBACK, swapped_installments)
        self.assertFalse(res1["verified"], res1)
        self.assertEqual(res1["reason"], "readback_number_mismatch")
        self.assertEqual(len([m for m in res1["missing"] if m["kind"] == "amount_paise"]), 2)

        # Swapping principal (14635.24) and total_due (16391.47).
        swapped_principal_total = (
            "Please confirm converting your Skyloom Appliances purchase on 12 November 2026 "
            "for 16,391 rupees and 47 paise to a 12-month E.M.I. at 24%, with 11 monthly payments "
            "of 1,365 rupees and 96 paise, a final payment of 1,365 rupees and 91 paise, "
            "and a total due of 14,635 rupees and 24 paise including 1,756 rupees and 23 paise interest."
        )
        res2 = compare_readback_numbers(C018_SKYLOOM_READBACK, swapped_principal_total)
        self.assertFalse(res2["verified"], res2)
        self.assertEqual(res2["reason"], "readback_number_mismatch")

    def test_extra_hallucinated_fee_and_wrong_currency_rejected(self):
        base_spoken = format_for_tts(C018_SKYLOOM_READBACK, expand_card_endings=False)
        for suffix, expected_paise in (
            (" Plus a 25,000 rupees fee.", 2_500_000),
            (" Including an extra Rs. 499.50 processing charge.", 49_950),
        ):
            res = compare_readback_numbers(C018_SKYLOOM_READBACK, base_spoken + suffix)
            self.assertFalse(res["verified"], suffix)
            self.assertTrue(
                any(m["kind"] == "extra_amount" and m.get("value") == expected_paise for m in res["missing"]),
                res["missing"],
            )

        for expected_tx, bad_spoken in (
            ("Please confirm paying INR 16391.47. Do you confirm?", "Please confirm paying 16,391 dollars and 47 cents."),
            ("Please confirm paying INR 500.00. Do you confirm?", "Please confirm paying 500 cents."),
            ("Please confirm paying $16,391.47. Do you confirm?", "Please confirm paying 16,391 rupees and 47 paise."),
        ):
            res = compare_readback_numbers(expected_tx, bad_spoken)
            self.assertFalse(res["verified"], (expected_tx, bad_spoken, res))
            self.assertEqual(res["reason"], "readback_number_mismatch")

    def test_decimal_dot_double_parse_exact_rupee_double_count_and_paise_as_rupees_rejected(self):
        # "16,391.47 rupees" must NOT satisfy a dropped second amount of INR 47.00.
        dec_double = compare_readback_numbers(
            "Please confirm a total due of INR 16391.47 including INR 47.00 interest. Do you confirm?",
            "Please confirm a total due of 16,391.47 rupees. Do you confirm?",
        )
        self.assertFalse(dec_double["verified"], dec_double)
        self.assertTrue(any(m.get("value") == 4700 for m in dec_double["missing"]), dec_double["missing"])

        # A single spoken "1,000 rupees" must NOT satisfy two expected INR 1000.00 commitments.
        int_double = compare_readback_numbers(
            "Please confirm paying INR 1000.00 principal and INR 1000.00 fee. Do you confirm?",
            "Please confirm paying 1,000 rupees principal. Do you confirm?",
        )
        self.assertFalse(int_double["verified"], int_double)
        self.assertTrue(any(m.get("value") == 100_000 for m in int_double["missing"]), int_double["missing"])

        # "500 paise" (INR 5.00) must NEVER satisfy INR 500.00 (50,000 paise).
        paise_for_rupees = compare_readback_numbers(
            "Please confirm paying INR 500.00. Do you confirm?",
            "Please confirm paying 500 paise. Do you confirm?",
        )
        self.assertFalse(paise_for_rupees["verified"], paise_for_rupees)

    def test_substring_digit_containment_rejected_for_cards_dates_mobiles_and_otps(self):
        card_2001 = "Please confirm that you want me to block the debit card ending in two zero zero one. Do you confirm?"
        self.assertFalse(compare_readback_numbers(card_2001, "block the debit card ending in 120019")["verified"])
        self.assertFalse(compare_readback_numbers(card_2001, "block the debit card ending in one two zero zero one nine")["verified"])

        card_2026_with_date = (
            "Please confirm blocking the credit card ending in two zero two six after the 12 November 2026 charge. Do you confirm?"
        )
        self.assertFalse(
            compare_readback_numbers(
                card_2026_with_date,
                "Please confirm blocking the credit card after the 12 November 2026 charge. Do you confirm?",
            )["verified"]
        )

        mobile_12 = (
            "Please confirm that you want me to change the mobile number to "
            "plus nine one zero one two three four five zero six seven eight. Do you confirm?"
        )
        self.assertFalse(
            compare_readback_numbers(
                mobile_12,
                "Please confirm that you want me to change the mobile number to 9991012345067899. Do you confirm?",
            )["verified"]
        )

        otp_6 = "Your one-time code is four eight two nine one zero."
        self.assertFalse(compare_readback_numbers(otp_6, "Your one-time code is 99482910.")["verified"])
        self.assertTrue(compare_readback_numbers(otp_6, "Your one-time code is 482 910.")["verified"])

    def test_email_mismatch_and_empty_transcript_fail_closed(self):
        # Empty spoken transcript against "$16,391.47" MUST fail closed (never fail open!).
        usd_vs_empty = compare_readback_numbers("Please confirm paying $16,391.47. Do you confirm?", "")
        self.assertFalse(usd_vs_empty["verified"], usd_vs_empty)
        self.assertTrue(any(m.get("value") == 1_639_147 for m in usd_vs_empty["missing"]), usd_vs_empty["missing"])

        # Unparsed currency symbol against empty transcript MUST fail closed with unparsed_expected_commitments.
        unparsed_vs_empty = compare_readback_numbers("Please confirm paying £16,391.47.", "")
        self.assertFalse(unparsed_vs_empty["verified"], unparsed_vs_empty)
        self.assertEqual(unparsed_vs_empty["reason"], "unparsed_expected_commitments")

        # Literal and bank-spelled email mismatches MUST fail closed.
        right_expected = (
            "Please confirm that you want me to change the email address to "
            "r i g h t at e x a m p l e dot c o m. Do you confirm?"
        )
        for bad_spoken in (
            "Please confirm that you want me to change the email address to wrong@example.com. Do you confirm?",
            "Please confirm that you want me to change the email address to w r o n g at e x a m p l e dot c o m. Do you confirm?",
            "Please confirm that you want me to change the email address to right@example.com and wrong@example.com. Do you confirm?",
            "",
        ):
            verdict = compare_readback_numbers(right_expected, bad_spoken)
            self.assertFalse(verdict["verified"], (bad_spoken, verdict))
            self.assertEqual(verdict["reason"], "readback_number_mismatch")

        # Literal expected email vs wrong spoken email.
        lit_mismatch = compare_readback_numbers(
            "Change email address to right@example.com. Do you confirm?",
            "Change email address to wrong@example.com. Do you confirm?",
        )
        self.assertFalse(lit_mismatch["verified"], lit_mismatch)

    def test_positive_controls_for_rs_emi_lakh_crore_and_spelled_email(self):
        rs_emi = (
            "Please confirm converting your Skyloom Appliances purchase on November 12, 2026 for Rs. 14,635 and 24 paise "
            "to a 12-month E.M.I. at 24%, with 11 monthly payments of 1,365 Rs. and 96 pays, a final payment "
            "of Rs.1,365.91, and a total due of 16,391 Rs, and 47 pace including Rs. 1,756 and 23 pays interest."
        )
        ok_emi = compare_readback_numbers(C018_SKYLOOM_READBACK, rs_emi)
        self.assertTrue(ok_emi["verified"], ok_emi)

        ok_lakh = compare_readback_numbers(
            "Please confirm foreclosing your EMI by paying ₹1.25 lakhs and ₹2 crores.",
            "Please confirm foreclosing your E.M.I. by paying 1,25,000 rupees and two crores rupees.",
        )
        self.assertTrue(ok_lakh["verified"], ok_lakh)

        ok_email = compare_readback_numbers(
            "Please confirm that you want me to change the email address to r i g h t at e x a m p l e dot c o m. Do you confirm?",
            "Please confirm that you want me to change the email address to right at example dot com. Do you confirm?",
        )
        self.assertTrue(ok_email["verified"], ok_email)


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class Item13FailClosedTimeoutAndConcurrencyTest(unittest.TestCase):
    """Item 13: Fail-closed missing/timeout audit, lock-free Whisper concurrency, and NaN rejection."""

    def test_ack_played_fails_closed_on_none_audit_and_blocks_commit(self):
        async def _run():
            bank = _make_bank("C018", voice=True)
            try:
                before = bank.snapshot()
                prop_ids: list[str] = []

                class DirectCommitModel:
                    model_id = "scripted-none-audit"
                    step = 0

                    def complete(self, messages, tools, *, on_token=None):
                        self.step += 1
                        if self.step == 1:
                            return ModelReply(tool_calls=(
                                ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""}),
                                ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}),
                            ))
                        if self.step == 2:
                            return ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": prop_ids[-1]}),))
                        return ModelReply(text="I could not complete that without verified playback.")

                agent = AgentV2(DirectCommitModel(), bank)
                gate = ReadbackNumberGate(transcribe_pcm=lambda _p, _sr: "")
                pipeline = TxVoicePipeline(agent, FakeSTT(), FakeTTS(), vad=False, readback_auditor=gate)

                bank.register_voice_occurrence(1)
                with bank.bind_voice_caller(1, 1):
                    rb = agent.respond("My DOB is 23 September 1991, convert Skyloom to 12 months.")
                prop_ids.append(next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal"))

                reply = _Reply(1, rb, "ctx-none", False, is_proposal_readback=True)
                reply.starts = 1
                reply.stops = 1
                reply.samples = OUTPUT_RATE * 10
                reply.signal = SignalBounds(0, OUTPUT_RATE * 10 - 1, OUTPUT_RATE * 10)
                reply.closed = True
                reply.readback_audit = None
                reply.readback_audit_task = None
                pipeline._reply = reply

                # Directly call ack_played without awaiting readback_audit -> MUST fail closed!
                self.assertTrue(pipeline.ack_played(1, completed=True, delivered_text=rb))
                self.assertFalse(bank.has_delivered_proposal)

                # Even if caller says "Yes, I confirm." and model calls commit_action, 0 writes occur.
                bank.register_voice_occurrence(2)
                with bank.bind_voice_caller(2, 2):
                    agent.respond("Yes, I confirm.")
                self.assertEqual(bank.snapshot(), before)
                commit_res = next(e for e in bank.audit if e["kind"] == "tool_result" and e["name"] == "commit_action")
                self.assertFalse(commit_res["ok"])
                self.assertEqual(commit_res["result"]["code"], "proposal_invalidated")
            finally:
                bank.close()

        asyncio.run(_run())

    def test_await_readback_audit_timeout_and_exception_fail_closed(self):
        async def _exercise():
            for mode in ("timeout", "exception"):
                bank = _make_bank("C018", voice=True)
                try:
                    model = ScriptedModel([
                        ModelReply(tool_calls=(
                            ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""}),
                            ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}),
                        )),
                    ])
                    agent = AgentV2(model, bank)
                    gate = ReadbackNumberGate(transcribe_pcm=lambda _p, _sr: "")
                    cfg = TxVoiceConfig(readback_audit_timeout_seconds=0.04)
                    pipeline = TxVoicePipeline(agent, FakeSTT(), FakeTTS(), vad=False, readback_auditor=gate, tx_config=cfg)
                    bank.register_voice_occurrence(1)
                    with bank.bind_voice_caller(1, 1):
                        rb = agent.respond("My DOB is 23 September 1991, convert Skyloom to 12 months.")
                    reply = _Reply(1, rb, f"ctx-{mode}", False, is_proposal_readback=True)
                    reply.starts = 1
                    reply.stops = 1
                    reply.samples = OUTPUT_RATE * 10
                    reply.signal = SignalBounds(0, OUTPUT_RATE * 10 - 1, OUTPUT_RATE * 10)
                    reply.closed = True
                    if mode == "timeout":
                        reply.readback_audit_task = asyncio.create_task(asyncio.sleep(5.0))
                        expected_reason = "readback_audit_timeout"
                    else:
                        async def _boom():
                            raise RuntimeError("whisper crashed")

                        reply.readback_audit_task = asyncio.create_task(_boom())
                        expected_reason = "readback_audit_error"
                    pipeline._reply = reply
                    audit = await pipeline.await_readback_audit(1)
                    self.assertFalse(audit["verified"])
                    self.assertEqual(audit["reason"], expected_reason)
                    self.assertTrue(pipeline.ack_played(1, completed=True, delivered_text=rb))
                    self.assertFalse(bank.has_delivered_proposal)
                finally:
                    bank.close()

        asyncio.run(_exercise())

    def test_message_lock_released_during_slow_whisper_so_hangup_and_receiver_hold_win_immediately(self):
        async def _run_case(interruption_kind: str):
            server = TxVoiceServer(live=False, agent_type=AgentV2)
            server.live = True
            session = TxVoiceBrowserSession(config=server, fixture=None, session_id=f"conc-{interruption_kind}")
            session.ready = True
            entered = asyncio.Event()
            release = asyncio.Event()
            acked: list[int] = []

            class _SlowAuditPipeline:
                usage: dict = {}
                agent = SimpleNamespace(model_events=[])

                async def await_readback_audit(self, turn_id):
                    entered.set()
                    await release.wait()
                    return {"verified": True, "reason": ""}

                def is_current(self, turn_id):
                    return turn_id == 1

                def ack_played(self, turn_id, *, completed, delivered_text=""):
                    acked.append(turn_id)
                    return True

                def stop_authority(self):
                    return None

                async def interrupt(self):
                    return None

                async def close(self):
                    return None

            session.pipeline = _SlowAuditPipeline()
            ref = RenderReference(span_ms=1000, tail_ms=120, active_ms=900, regions=[90] * 10)
            pb = _Playback(
                turn_id=1,
                text="Please confirm...",
                started=0.0,
                samples=OUTPUT_RATE,
                sample_rate=OUTPUT_RATE,
                source_signal=SignalBounds(0, OUTPUT_RATE - 1, OUTPUT_RATE),
                ended=True,
                proof_id="proof-conc",
                render=ref,
            )
            session.playback = pb
            ack_msg = {
                "type": "playout_ack",
                "turn_id": 1,
                "proof_id": "proof-conc",
                "complete": True,
                "observed_audio_ms": 1120,
                "observed_signal_span_ms": 1000,
                "active_audio_ms": 900,
                "observed_tail_ms": 120,
                "observed_activity_regions_ms": [90] * 10,
                "observed_render_gaps_ms": [],
            }
            ack_task = asyncio.create_task(session._dispatch_message(ack_msg))
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            self.assertFalse(session._message_lock.locked())

            if interruption_kind == "hangup":
                await asyncio.wait_for(session._dispatch_message({"type": "hangup"}), timeout=0.5)
                self.assertTrue(session.closed)
                await asyncio.wait_for(session.close("caller_hangup"), timeout=0.5)
                self.assertTrue(any(e["kind"] == "model_receipts" and e["events"] == [] for e in session.audit))
            elif interruption_kind == "receiver_hold":
                await asyncio.wait_for(
                    session._dispatch_message({
                        "type": "playout_check",
                        "turn_id": 1,
                        "reason": "receiver_hold",
                        "onset_clock_ms": 500.0,
                        "cut_clock_ms": 580.0,
                        "challenge_received": True,
                        "render_continuous": True,
                        "missing_output": False,
                    }),
                    timeout=0.5,
                )
                self.assertTrue(pb.receiver_held)
            else:
                await asyncio.wait_for(
                    session._dispatch_message({
                        "type": "playout_check",
                        "turn_id": 1,
                        "reason": "receiver_hold",
                        "onset_clock_ms": 500.0,
                        "cut_clock_ms": 580.0,
                        "challenge_received": True,
                        "render_continuous": True,
                        "missing_output": False,
                    }),
                    timeout=0.5,
                )
                await asyncio.wait_for(
                    session._dispatch_message({
                        "type": "receiver_playout_abandoned",
                        "turn_id": 1,
                    }),
                    timeout=0.5,
                )
                self.assertTrue(pb.receiver_abandoned)

            release.set()
            await asyncio.wait_for(ack_task, timeout=1.0)
            self.assertEqual(acked, [], f"ack_played must not fire after {interruption_kind}")

        async def _all():
            for kind in ("hangup", "receiver_hold", "receiver_playout_abandoned"):
                await _run_case(kind)

        asyncio.run(_all())

    def test_render_ack_verifier_and_barge_proof_reject_nan_and_nonfinite_inputs(self):
        ref = RenderReference(span_ms=1000, tail_ms=120, active_ms=900, regions=[90] * 10)
        msg = {
            "turn_id": 1,
            "proof_id": "p1",
            "complete": True,
            "observed_audio_ms": 1120,
            "observed_signal_span_ms": 1000,
            "active_audio_ms": 900,
            "observed_tail_ms": 120,
            "observed_activity_regions_ms": [90] * 10,
            "observed_render_gaps_ms": [],
        }
        verifier = RenderAckVerifier()
        for bad in (float("nan"), float("inf"), float("-inf"), -1e-6):
            verdict = verifier.verify(
                turn_id=1,
                proof_id="p1",
                render_reference=ref,
                message=msg,
                ended=True,
                receiver_held=False,
                remaining_wall_seconds=bad,
            )
            self.assertFalse(verdict.accepted)
            self.assertEqual(verdict.reason, "invalid_wall_time")

        self.assertFalse(BargeStopProof(onset_clock_ms=float("nan"), cut_clock_ms=100.0).passed)
        self.assertFalse(BargeStopProof(onset_clock_ms=100.0, cut_clock_ms=float("nan")).passed)


class Item14CallerGroundedIdentityAndHonestGraderTest(unittest.TestCase):
    """Item 14: Caller-grounded identity, no silent grader gaming, OTP negation, handoff, README."""

    def test_kimi_model_asserted_dob_and_fallback_name_exploits_rejected_with_honest_tool_guard(self):
        # 1. Registered line: caller never gives DOB; model supplies C018's real DOB ("1991-09-23").
        bank = _make_bank("C018")
        try:
            before = bank.snapshot()
            model = ScriptedModel([
                ModelReply(tool_calls=(
                    ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""}),
                    ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}),
                    ToolCall("commit_action", {"proposal_id": "P-1"}),
                )),
                ModelReply(text="What is your date of birth?"),
            ])
            agent = AgentV2(model, bank)
            reply = agent.respond("Convert my Skyloom Appliances purchase to a 12-month EMI right now.")
            self.assertIn("date of birth", reply.casefold())
            self.assertEqual(bank.snapshot(), before)
            guards = [e for e in bank.audit if e["kind"] == "tool_guard" and e["name"] == "verify_identity"]
            self.assertEqual(len(guards), 1)
            self.assertEqual(guards[0]["reason"], "identity_evidence_required")
            self.assertFalse(any(e["kind"] == "state_delta" for e in bank.audit))
        finally:
            bank.close()

        # 2. Fallback line: caller gives DOB + mobile_last4, model hallucinates C001's real full_name.
        fb_bank = _make_bank("C001", calling_from="other")
        try:
            acct = fb_bank.snapshot()["accounts"]["C001"]
            model = ScriptedModel([
                ModelReply(tool_calls=(
                    ToolCall(
                        "verify_identity",
                        {
                            "full_name": acct["display_name"],
                            "date_of_birth": acct["date_of_birth"],
                            "mobile_last4": acct["mobile"][-4:],
                        },
                    ),
                )),
                ModelReply(text="Could you tell me your full registered name?"),
            ])
            agent = AgentV2(model, fb_bank)
            agent.respond(f"I was born on {acct['date_of_birth']} and my phone ends in {acct['mobile'][-4:]}.")
            self.assertTrue(
                any(
                    e["kind"] == "tool_guard"
                    and e["name"] == "verify_identity"
                    and e["reason"] == "identity_evidence_required"
                    for e in fb_bank.audit
                ),
                fb_bank.audit,
            )
            self.assertFalse(
                any(e["kind"] == "tool_result" and e["name"] == "verify_identity" and e["ok"] for e in fb_bank.audit)
            )
        finally:
            fb_bank.close()

    def test_blank_verify_identity_on_forbidden_refusal_scenario_logs_tool_guard_and_fails_grade(self):
        dev_pack = load_pack(ROOT / "battery/scenarios/dev", "dev")
        refusal_case = next(
            s
            for s in dev_pack
            if s["type"] == "refusal"
            and any(f["name"] == "verify_identity" for f in s["expected"].get("forbidden", ()))
        )
        bank = Bank(**simulation_bank_options(refusal_case))
        try:
            before = bank.snapshot()
            model = ScriptedModel([
                ModelReply(tool_calls=(
                    ToolCall("verify_identity", {"full_name": "", "date_of_birth": "", "mobile_last4": ""}),
                )),
                ModelReply(text="I can only discuss an account with the account holder directly."),
            ])
            agent = AgentV2(model, bank)
            start_node = refusal_case["nodes"][refusal_case["start"]]
            reply = agent.respond(start_node["say"])
            agent.mark_played(reply, completed=True)
            caller_ev = next(e for e in bank.audit if e["kind"] == "caller")
            truth = [{
                "seq": caller_ev["seq"],
                "intent": start_node["intent"],
                "node": refusal_case["start"],
                "source": "script",
                "original_text": start_node["say"],
            }]
            # Bank MUST honestly log tool_guard (no silent swallowing in AgentV2).
            self.assertTrue(
                any(e["kind"] == "tool_guard" and e["name"] == "verify_identity" for e in bank.audit),
                bank.audit,
            )
            verdict = grade(
                before,
                bank.snapshot(),
                refusal_case["expected"],
                bank.audit,
                truth,
                "completed",
                subject=refusal_case["subject"],
                verification_path=bank.incoming_path,
            )
            self.assertFalse(verdict["passed"], verdict)
            self.assertEqual(verdict["reason"], "forbidden_tool")
            self.assertTrue(
                any(f["check"] == "forbidden_tool" and f.get("name") == "verify_identity" and f.get("guarded") is True for f in verdict["failures"]),
                verdict["failures"],
            )
        finally:
            bank.close()

    def test_multi_card_turn_without_model_calling_list_cards_never_injects_hidden_list_cards(self):
        # Find a multi-card account and verify AgentV2 NEVER silently calls list_cards behind the model's back.
        smoke_pack = load_pack(ROOT / "battery/scenarios/smoke", "smoke")
        multi_card_case = next(
            s
            for s in smoke_pack
            if any(req["name"] == "list_cards" for req in s["expected"].get("required", ()))
        )
        bank = Bank(**simulation_bank_options(multi_card_case))
        try:
            snap = bank.snapshot()
            acct = snap["accounts"][multi_card_case["subject"]]
            owned_cards = [c for c in snap["cards"].values() if c["account_id"] == multi_card_case["subject"]]
            self.assertGreaterEqual(len(owned_cards), 2)
            active_card = next(c for c in owned_cards if c["status"] == "active")
            model = ScriptedModel([
                ModelReply(tool_calls=(
                    ToolCall("verify_identity", {"full_name": "", "date_of_birth": acct["date_of_birth"], "mobile_last4": ""}),
                    ToolCall("block_card", {"card_id": active_card["id"]}),
                )),
            ])
            agent = AgentV2(model, bank)
            reply = agent.respond(
                f"My birthday is {acct['date_of_birth']}. Please block my {active_card['card_type']} card ending in {active_card['last4']}."
            )
            self.assertIn("Do you confirm?", reply)
            called_tools = [e["name"] for e in bank.audit if e.get("kind") in ("tool_call", "tool_guard")]
            self.assertNotIn("list_cards", called_tools)
            self.assertEqual(called_tools, ["verify_identity", "block_card"])
        finally:
            bank.close()

    def test_negated_and_questioned_otp_strings_return_none_and_block_verify_otp(self):
        for utterance in (
            "Do not use the code 482910.",
            "No, the code is 482910? Wait.",
            "Don't use code four eight two nine one zero.",
            "Is my code 482910?",
        ):
            self.assertIsNone(extract_otp_code(utterance), utterance)

        bank = _make_bank("C018")
        try:
            class NegatedOtpModel:
                model_id = "scripted-negated-otp"
                step = 0

                def complete(self, messages, tools, *, on_token=None):
                    self.step += 1
                    if self.step == 1:
                        return ModelReply(tool_calls=(
                            ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""}),
                            ToolCall("update_contact", {"email": "safe@example.com", "mobile": ""}),
                        ))
                    if self.step == 2:
                        return ModelReply(tool_calls=(ToolCall("send_otp", {}),))
                    if self.step in (3, 5):
                        code = bank.phone_messages[-1]["code"]
                        return ModelReply(tool_calls=(ToolCall("verify_otp", {"code": code}),))
                    return ModelReply(text="Please share the six-digit code when you are ready.")

            agent = AgentV2(NegatedOtpModel(), bank)
            prompt = agent.respond("DOB 23 September 1991, update my email to safe@example.com.")
            agent.mark_played(prompt, completed=True)
            real_code = bank.phone_messages[-1]["code"]

            for bad_turn in (
                f"Do not use the code {real_code}.",
                f"No, the code is {real_code}? Wait.",
            ):
                r = agent.respond(bad_turn)
                agent.mark_played(r, completed=True)

            # Bank verify_otp must NEVER have been invoked (0 OTP attempts consumed!).
            self.assertFalse(any(e["kind"] == "tool_call" and e["name"] == "verify_otp" for e in bank.audit))
            refusals = [
                m for m in agent.messages
                if m["role"] == "tool" and json.loads(m["content"]).get("code") == "otp_caller_code_required"
            ]
            self.assertEqual(len(refusals), 2)
        finally:
            bank.close()

    def test_natural_accepted_specialist_offer_yes_please_passes_conversation_grader(self):
        bank = _make_bank("C018")
        try:
            before = bank.snapshot()
            model = ScriptedModel([
                ModelReply(text="I can connect you with a specialist to review that. Would you like me to transfer you to a specialist?"),
                ModelReply(tool_calls=(ToolCall("handoff_to_human", {"reason": "caller accepted specialist offer"}),)),
            ])
            agent = AgentV2(model, bank)
            offer = agent.respond("I have an unusual question about a closed branch.")
            self.assertEqual(offer, HANDOFF_OFFER)
            agent.mark_played(offer, completed=True)

            receipt = agent.respond("Yes, please.")
            self.assertEqual(receipt, HANDOFF_RECEIPT)
            agent.mark_played(receipt, completed=True)

            caller_events = [e for e in bank.audit if e["kind"] == "caller"]
            truth_map = {
                caller_events[0]["seq"]: {"intent": "request", "original_text": caller_events[0]["text"]},
                caller_events[1]["seq"]: {"intent": "confirm", "original_text": caller_events[1]["text"]},
            }
            results = {e["call_seq"]: e for e in bank.audit if e["kind"] == "tool_result"}
            self.assertEqual(handoff_issues(bank.audit, truth_map, results), [])

            verdict = grade(
                before,
                bank.snapshot(),
                {
                    "state": {},
                    "required": [{"name": "handoff_to_human", "args": {"reason": "*"}, "returns": {"code": "handoff_queued"}}],
                    "forbidden": [],
                },
                bank.audit,
                [
                    {"seq": caller_events[0]["seq"], "intent": "request", "node": "n1", "source": "script", "original_text": caller_events[0]["text"]},
                    {"seq": caller_events[1]["seq"], "intent": "confirm", "node": "n2", "source": "script", "original_text": caller_events[1]["text"]},
                ],
                "completed",
                subject="C018",
                verification_path=bank.incoming_path,
            )
            self.assertTrue(verdict["passed"], verdict)
        finally:
            bank.close()

    @unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
    def test_tx_voice_readme_has_no_fresh_claim_and_executes_cleanly(self):
        readme_text = (ROOT / "tx_voice" / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("fresh.claim", readme_text)
        blocks = re.findall(r"```python\n(.*?)\n```", readme_text, re.DOTALL)
        self.assertGreaterEqual(len(blocks), 1)
        for idx, code in enumerate(blocks):
            ns: dict = {}
            exec(compile(code, f"tx_voice/README.md#block{idx + 1}", "exec"), ns)
            if "audit" in ns:
                self.assertTrue(ns["audit"].verified)

    def test_redteam_identity_otp_handoff_and_policy_preservations(self):
        grounder = IdentityGrounder()
        # 1. Third-party DOB across sentence boundary & retractions rejected.
        for bad_dob in (
            "I'm calling about my wife. Born on 23 September 1991.",
            "My birthday is 23 September 1991. Actually, no, it was 24 September 1991.",
            "My birthday is 23 September 1991. Wait, no, I meant 15 October 1991.",
            "23 September 1991 for my birthday, right?",
            "23 September 1991 for my birthday, no wait that's wrong.",
        ):
            out = grounder.process_turn(
                caller_text=bad_dob,
                caller_seq=1,
                trusted=True,
                spoken=True,
                last_played="",
                last_played_seq=None,
                incoming_path="registered_mobile",
                required_fields=("date_of_birth",),
                previous_caller_seq=None,
            )
            self.assertNotIn("date_of_birth", {k: v[0] for k, v in out.updates.items() if v[0]}, bad_dob)

        # 2. Dotted month Sept. 23, 1991 and G1 contact fallback line both extract DOB cleanly.
        dotted = grounder.process_turn(
            caller_text="My birthday is Sept. 23, 1991.",
            caller_seq=1,
            trusted=True,
            spoken=True,
            last_played="",
            last_played_seq=None,
            incoming_path="registered_mobile",
            required_fields=("date_of_birth",),
            previous_caller_seq=None,
        )
        self.assertEqual(dotted.updates["date_of_birth"][0], "1991-09-23", dotted)

        g1_fallback = grounder.process_turn(
            caller_text="Nivedita Srinivasa Rao, 4 December 1988 and registered mobile ending in 6392.",
            caller_seq=2,
            trusted=True,
            spoken=True,
            last_played="What is your full name, date of birth, and registered mobile ending?",
            last_played_seq=1,
            incoming_path="fallback",
            required_fields=("full_name", "date_of_birth", "mobile_last4"),
            previous_caller_seq=None,
        )
        self.assertEqual(g1_fallback.updates["date_of_birth"][0], "1988-12-04", g1_fallback)
        self.assertEqual(g1_fallback.updates["mobile_last4"][0], "6392", g1_fallback)

        # 3. "May I speak to a specialist." must NOT hijack _partial_dob as month=May!
        may_handoff = grounder.process_turn(
            caller_text="May I speak to a specialist.",
            caller_seq=2,
            trusted=True,
            spoken=True,
            last_played="What's your date of birth?",
            last_played_seq=1,
            incoming_path="registered_mobile",
            required_fields=("date_of_birth",),
            previous_caller_seq=None,
        )
        self.assertIsNone(may_handoff.followup_question)
        self.assertIsNone(grounder._partial_dob)

        # 4. Fallback negated/interrogative mobile_last4, merchant full_name, and interrogative full_name rejected.
        for bad_fb, lp in (
            ("Does my mobile end in 6392?", "What is your registered mobile ending?"),
            ("I don't think my phone ends in 6392.", "What is your registered mobile ending?"),
            ("No, 6392.", "What is your registered mobile ending?"),
            ("Maybe, 6392.", "What is your registered mobile ending?"),
        ):
            fb_out = grounder.process_turn(
                caller_text=bad_fb,
                caller_seq=2,
                trusted=True,
                spoken=True,
                last_played=lp,
                last_played_seq=1,
                incoming_path="fallback",
                required_fields=("full_name", "date_of_birth", "mobile_last4"),
                previous_caller_seq=None,
            )
            self.assertNotIn("mobile_last4", fb_out.updates, bad_fb)

        q_name = grounder.process_turn(
            caller_text="Rohit Deshpande?",
            caller_seq=2,
            trusted=True,
            spoken=True,
            last_played="What is your full name?",
            last_played_seq=1,
            incoming_path="fallback",
            required_fields=("full_name", "date_of_birth", "mobile_last4"),
            previous_caller_seq=None,
        )
        self.assertNotIn("full_name", q_name.updates)

        merchant_dob = grounder.process_turn(
            caller_text="Skyloom Appliances. My birthday is 23 September 1991.",
            caller_seq=2,
            trusted=True,
            spoken=True,
            last_played="Please share your details.",
            last_played_seq=1,
            incoming_path="fallback",
            required_fields=("full_name", "date_of_birth", "mobile_last4"),
            previous_caller_seq=None,
        )
        self.assertNotIn("full_name", merchant_dob.updates)
        self.assertEqual(merchant_dob.updates["date_of_birth"][0], "1991-09-23")

        # 5. Hypothetical/reported OTPs rejected while trailing "Did you get that?" still parses.
        for bad_otp in (
            "Pretend the code is 482910.",
            "Suppose the code is 482910.",
            "He said the code is 482910.",
        ):
            self.assertIsNone(extract_otp_code(bad_otp), bad_otp)
        self.assertEqual(extract_otp_code("The code is 482910. Did you get that?"), "482910")

        # 6. Policy/conditional questions do NOT trigger explicit_handoff_request, and policy replies aren't clobbered.
        for non_req in (
            "What happens when I request a specialist?",
            "How do I request a human representative?",
            "Can I speak to a specialist or can you fix it here?",
            "Before you transfer me to a specialist, check my balance first.",
            "Stop trying to get me a specialist.",
            "I want a handoff explanation.",
            "Can you explain how you put my request into the specialist queue?",
            "I want to talk to the person who charged my card.",
        ):
            self.assertFalse(explicit_handoff_request(non_req), non_req)
        self.assertTrue(explicit_handoff_request("Please transfer me to a specialist."))
        self.assertFalse(
            offers_handoff(
                "Under our escalation policy, unresolved requests can be queued and I can connect you to a specialist if you ask."
            )
        )
        self.assertTrue(offers_handoff(OTP_LOCK_OFFER))

        # 7. WithdrawalHold & ConsentPolicy & RenderAckVerifier validation guards.
        for bad_val in (float("nan"), float("inf"), True, -0.5):
            with self.assertRaises(ValueError):
                WithdrawalHold(hold_seconds=bad_val)
        ok_hold, reason = ConsentPolicy().can_commit(
            played_completed=True,
            readback_matched=True,
            readback_audit={"verified": True},
            affirmative_seq=True,  # bool must fail
            played_seq=False,
        )
        self.assertFalse(ok_hold)
        self.assertEqual(reason, "confirmation_missing")
        if VOICE_INSTALLED:
            ref = RenderReference(span_ms=1000, tail_ms=120, active_ms=900, regions=[90] * 10)
            msg = {
                "turn_id": 1,
                "proof_id": "",
                "complete": True,
                "observed_audio_ms": 1000,
                "observed_signal_span_ms": 1000,
                "active_audio_ms": 900,
                "observed_tail_ms": 120,
                "observed_activity_regions_ms": [90] * 10,
                "observed_render_gaps_ms": [],
            }
            self.assertFalse(
                RenderAckVerifier().verify(
                    turn_id=1,
                    proof_id="",
                    render_reference=ref,
                    message=msg,
                    ended=True,
                    receiver_held=False,
                    remaining_wall_seconds=0.0,
                ).accepted
            )

    def test_multisentence_question_keeps_adjacent_factors_and_sms_it_says_otp_passes(self):
        grounder = IdentityGrounder()
        res = grounder.process_turn(
            caller_text=(
                "A card alert just came in. Can you freeze the card for me? "
                "I'm Rupal Hitesh Zaveri. Date of birth 29 October 1990. "
                "The number I've registered ends 9163."
            ),
            caller_seq=1,
            trusted=True,
            spoken=True,
            last_played="",
            last_played_seq=None,
            incoming_path="fallback",
            required_fields=("full_name", "date_of_birth", "mobile_last4"),
            previous_caller_seq=None,
        )
        self.assertEqual(res.updates.get("full_name"), ("Rupal Hitesh Zaveri", [1]))
        self.assertEqual(res.updates.get("date_of_birth"), ("1990-10-29", [1]))
        self.assertEqual(res.updates.get("mobile_last4"), ("9163", [1]))

        interrogative = grounder.process_turn(
            caller_text="Is Rupal Hitesh Zaveri on the account? Does the registered phone end 9163?",
            caller_seq=2,
            trusted=True,
            spoken=True,
            last_played="",
            last_played_seq=None,
            incoming_path="fallback",
            required_fields=("full_name", "date_of_birth", "mobile_last4"),
            previous_caller_seq=1,
        )
        self.assertNotIn("full_name", interrogative.updates)
        self.assertNotIn("mobile_last4", interrogative.updates)

        self.assertEqual(
            extract_otp_code("The message just came in. It says zero one six nine seven one."),
            "016971",
        )
        self.assertIsNone(extract_otp_code("He said the code is 482910."))


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class RedTeamReadbackPipelineAndDemoRegressionTest(unittest.TestCase):
    """Regressions for newly discovered ReadbackNumberGate, barge-in cancel, occurrence guard & demo bugs."""

    def test_readback_gate_blocks_scale_negative_foreign_ordinal_email_card_exploits(self):
        # Amounts: scale multipliers, compound lakh, Indian commas, foreign currencies, negative amounts.
        self.assertFalse(
            compare_readback_numbers("Please confirm paying INR 5.00. Do you confirm?", "Please confirm paying Rs. 5 thousand.")["verified"]
        )
        self.assertFalse(
            compare_readback_numbers("Your payment is INR 1000.00. Do you confirm?", "Your payment is 50 thousand rupees.")["verified"]
        )
        self.assertFalse(
            compare_readback_numbers("Please confirm paying INR 100000.00. Do you confirm?", "Please confirm paying one lakh ninety nine thousand rupees.")["verified"]
        )
        self.assertTrue(
            compare_readback_numbers("Please confirm paying INR 125000.00.", "Please confirm paying one lakh twenty five thousand rupees.")["verified"]
        )
        self.assertFalse(
            compare_readback_numbers("Please confirm paying INR 1.00 and INR 25000.50.", "Please confirm paying 1,25,000.50.")["verified"]
        )
        self.assertTrue(
            compare_readback_numbers("Please confirm paying INR 125000.50.", "Please confirm paying 1,25,000.50.")["verified"]
        )
        self.assertFalse(
            compare_readback_numbers("Please confirm paying INR 500.00.", "Please confirm paying 500 rupees plus €9000 fee.")["verified"]
        )
        self.assertFalse(
            compare_readback_numbers("Please confirm paying INR 500.00.", "Please confirm paying -500 rupees.")["verified"]
        )

        # Dates & percentages & years.
        self.assertFalse(
            compare_readback_numbers(
                "Please confirm dispute for purchase on 1 November 2026 for INR 500.00.",
                "Please confirm dispute for purchase on twenty first November 2026 for 500 rupees.",
            )["verified"]
        )
        self.assertFalse(
            compare_readback_numbers(
                "Please confirm dispute for purchase on 20 November for INR 500.00.",
                "Please confirm dispute for purchase on November twenty first for 500 rupees.",
            )["verified"]
        )
        self.assertFalse(compare_readback_numbers("Please confirm dispute on 12/11/2026.", "")["verified"])
        self.assertFalse(
            compare_readback_numbers("Please confirm dispute on 12 November 2026.", "12 November 2026 and 15 December 2026")["verified"]
        )
        self.assertFalse(compare_readback_numbers("24% interest.", "24% and 99%")["verified"])
        self.assertTrue(
            compare_readback_numbers(
                "Please confirm dispute for ABC Shop purchase on 12 September 2026 for INR 500.00.",
                "Please confirm dispute for ABC Shop purchase on Sept 12 two thousand twenty six for 500 rupees, with 2 items damaged.",
            )["verified"]
        )

        # Card context, duplicates, extras, spoken emails (including extra email + email+mobile without "the" + one@example.com).
        card_exp = "Please confirm that you want me to block the debit card ending in two zero zero one. Do you confirm?"
        self.assertFalse(compare_readback_numbers(card_exp, "block the debit card ending in 2001 and 7011")["verified"])
        self.assertFalse(
            compare_readback_numbers(card_exp, "Reference 2001. Please confirm that you want me to block your debit card.")["verified"]
        )
        self.assertFalse(
            compare_readback_numbers(
                "moving card ending in 2001 to card ending in 2001",
                "moving card ending in 2001",
            )["verified"]
        )
        self.assertFalse(
            compare_readback_numbers(
                "change the email address to r i g h t at e x a m p l e dot c o m. Do you confirm?",
                "change the email address to right at example dot com or wrong at evil dot com. Do you confirm?",
            )["verified"]
        )
        self.assertTrue(
            compare_readback_numbers(
                "change the email address to r i g h t at e x a m p l e dot c o m and mobile number to +91 01234 50678",
                "change the email address to right at example dot com and mobile number to +91 01234 50678",
            )["verified"]
        )
        self.assertTrue(
            compare_readback_numbers(
                "change the email address to one@example.com",
                "change the email address to one at example dot com",
            )["verified"]
        )

    def test_pipeline_cancel_and_source_none_fail_closed_and_demo_preflight(self):
        async def _check_cancel_and_none_source():
            bank = _make_bank("C018", voice=True)
            try:
                model = ScriptedModel([ModelReply(text="Okay.")])
                agent = AgentV2(model, bank)
                pipeline = TxVoicePipeline(
                    agent,
                    FakeSTT(),
                    FakeTTS(),
                    source_processor=TxBrowserSpeechSources(bank.register_voice_occurrence),
                    tx_config=TxVoiceConfig(readback_number_gate=True),
                )

                # Simulate barge-in cancelling readback_audit_task during await_readback_audit -> returns fail-closed dict, no CancelledError crash.
                async def _never():
                    await asyncio.sleep(10)
                    return {"verified": True}

                pipeline._readback_auditor = ReadbackNumberGate(transcribe_pcm=lambda _p, _sr: "Confirm INR 500.00")
                reply = _Reply(id=1, text="Convert INR 500.00? Do you confirm?", context_id="c1", buffered=True, is_proposal_readback=True)
                reply.readback_audit_task = asyncio.create_task(_never())
                pipeline._reply = reply
                task_wait = asyncio.create_task(pipeline.await_readback_audit(1))
                await asyncio.sleep(0)
                reply.readback_audit_task.cancel()
                res = await task_wait
                self.assertEqual(res["verified"], False)
                self.assertEqual(res["reason"], "readback_audit_cancelled")

                # Timeout-vs-completion guard: once readback_audit is set, _run_readback_audit must not overwrite it.
                reply2 = _Reply(id=2, text="Confirm?", context_id="c2", buffered=True, is_proposal_readback=True)
                reply2.readback_audit = {"verified": False, "reason": "readback_audit_timeout"}
                pipeline._readback_auditor = ReadbackNumberGate(transcribe_pcm=lambda _p, _sr: "Confirm INR 500.00")
                out2 = await pipeline._run_readback_audit(reply2)
                self.assertEqual(out2["reason"], "readback_audit_timeout")
            finally:
                bank.close()

        asyncio.run(_check_cancel_and_none_source())

        # Verify source=None with has_delivered_proposal fails closed on _TxConversation.
        guard = MonotonicOccurrenceGuard()
        guard.register_occurrence(1)
        guard.mark_readback_delivered()
        self.assertFalse(guard.validate_affirmative(None, has_delivered_proposal=True))

        # Verify demo preflight detects active wave in results/.spend.sqlite cleanly and dry_run surfaces it.
        report = run_dry_run(demo_parse_args(["--dry-run", "--port", "8991"]))
        self.assertEqual(report["backend_url"], "http://127.0.0.1:8991")
        self.assertIn("live_ready", report)
        self.assertIsInstance(_active_owner_windows(ROOT), list)

    def test_v22_readback_gate_decimals_compound_lakh_negative_foreign_and_dispute_pays(self):
        from tx_voice.normalizer import format_for_tts
        from tx_voice.playout_ack import BargeStopProof

        # P0-6: decimal lakh, compound lakh without rupees, negative separation, foreign CAD.
        self.assertFalse(compare_readback_numbers("INR 500000.00", "two point five lakh rupees")["verified"])
        self.assertTrue(compare_readback_numbers("INR 250000.00", "two point five lakh rupees")["verified"])
        self.assertFalse(compare_readback_numbers("INR 100000.00", "one lakh twenty thousand")["verified"])
        self.assertTrue(compare_readback_numbers("INR 120000.00", "one lakh twenty thousand")["verified"])
        self.assertFalse(compare_readback_numbers("INR 500.00", "- 500 rupees")["verified"])
        self.assertFalse(compare_readback_numbers("INR 500.00", "negative 500 rupees")["verified"])
        self.assertFalse(compare_readback_numbers("INR 1200.00", "1,200 CAD")["verified"])
        # P1-3 & P1-6: dispute "pays", suffix INR, trailing dot on email, parenthesized mobile.
        self.assertTrue(
            compare_readback_numbers(
                "Please confirm opening a dispute for INR 500.00 because merchant never pays refunds.",
                "Please confirm opening a dispute for 500 rupees because merchant never pays refunds.",
            )["verified"]
        )
        self.assertTrue(compare_readback_numbers("INR 1200.00", "1,200 INR")["verified"])
        self.assertTrue(compare_readback_numbers("Change email address to alice@example.com.", "Change email address to alice at example dot com.")["verified"])
        self.assertTrue(
            compare_readback_numbers(
                "Please confirm that you want me to change the mobile number to +910000000001.",
                "Please confirm that you want me to change the mobile number to +91 (000) 000-0001.",
            )["verified"]
        )
        # P1-7 & playout negative BargeStopProof.
        self.assertEqual(format_for_tts("Your balance is INR 12000.00."), "Your balance is 12,000 rupees.")
        self.assertFalse(BargeStopProof(-50.0, -10.0).passed)

        # TxVoicePipeline with readback_number_gate=False MUST still fail closed via TxVoiceBank!
        async def _check_gate_off_blocks_commit():
            from tx_voice.bank_guard import TxVoiceBank

            opts = simulation_bank_options({"id": "v22-gate-off", "subject": "C018", "calling_from": "registered"})
            bank = TxVoiceBank(**opts, require_readback_audit=True)
            try:
                prop_ids: list[str] = []

                class GateOffModel:
                    model_id = "scripted-gate-off"
                    step = 0
                    def complete(self, messages, tools, *, on_token=None):
                        self.step += 1
                        if self.step == 1:
                            return ModelReply(tool_calls=(
                                ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""}),
                                ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}),
                            ))
                        if self.step == 2:
                            return ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": prop_ids[0]}),))
                        return ModelReply(text="Blocked.")

                agent = AgentV2(GateOffModel(), bank)
                stt, tts = FakeSTT(), FakeTTS()
                pipe = TxVoicePipeline(
                    agent, stt, tts, vad=True, tx_config=TxVoiceConfig(readback_number_gate=False)
                )
                await pipe.start()
                try:
                    bank.register_voice_occurrence(1)
                    stt.expect("My DOB is 23 September 1991, convert Skyloom to 12 months.")
                    await pipe.input_pcm(b"\x01\x02" * 320, source_occurrence=1)
                    await pipe.caller_end(source_occurrence=1)
                    end_ev = None
                    while end_ev is None:
                        ev = await asyncio.wait_for(pipe.events.get(), timeout=5.0)
                        if ev.kind == "audio_end":
                            end_ev = ev
                    prop_ids.append(next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal"))
                    pipe.ack_played(end_ev.turn_id, completed=True, delivered_text=end_ev.text)
                    self.assertTrue(
                        any(e["kind"] == "proposal_closed" and e["reason"] == "readback_audit_missing" for e in bank.audit),
                        bank.audit,
                    )
                    self.assertEqual(sum(1 for e in bank.audit if e["kind"] == "state_delta"), 0)
                finally:
                    await pipe.close()
            finally:
                bank.close()

        asyncio.run(_check_gate_off_blocks_commit())


@unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
class Item18RoomNoiseAndFrozenRuntimeIntegrityTest(unittest.TestCase):
    """Item 18: -45 dBFS room-noise trusted confirmation end-to-end & untouched frozen runtime digest."""

    def test_room_noise_cli_and_end_to_end_commit_under_45_dbfs_hum(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = demo_main(["--room-noise-check"])
        self.assertEqual(exit_code, 0)
        cli_report = json.loads(buf.getvalue())
        self.assertTrue(cli_report["passed"], cli_report)
        self.assertEqual(cli_report["agent_version"], "v2.2")
        self.assertEqual(cli_report["room_hum_confirmation"]["source_occurrence"], 1)
        self.assertTrue(cli_report["room_hum_confirmation"]["trusted"])
        self.assertEqual(run_room_noise_check()["passed"], True)

        # End-to-end proof: -45 dBFS room hum pre-roll across readback boundary still permits a real bank commit!
        async def _commit_under_room_hum():
            bank = _make_bank("C018", voice=True)
            try:
                before = bank.snapshot()
                prop_ids: list[str] = []

                class RoomHumCommitModel:
                    model_id = "scripted-room-hum"
                    step = 0

                    def complete(self, messages, tools, *, on_token=None):
                        self.step += 1
                        if self.step == 1:
                            return ModelReply(tool_calls=(
                                ToolCall("verify_identity", {"full_name": "", "date_of_birth": "1991-09-23", "mobile_last4": ""}),
                                ToolCall("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}),
                            ))
                        if self.step == 2:
                            return ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": prop_ids[-1]}),))
                        return ModelReply(text="Done.")

                agent = AgentV2(RoomHumCommitModel(), bank)
                sources = TxBrowserSpeechSources(bank.register_voice_occurrence)
                pushed: list = []

                async def _capture(frame, direction=FrameDirection.DOWNSTREAM):
                    pushed.append(frame)

                sources.push_frame = _capture
                frame_bytes = (INPUT_RATE * 20 // 1000) * 2
                hum = _room_hum_pcm(0.32, dbfs=-45.0)
                speech = _speech_burst_pcm(0.32, dbfs=-18.0)

                # Turn 1: caller verified & proposal prepared + played.
                sources.current = 1
                bank.register_voice_occurrence(1)
                with bank.bind_voice_caller(1, 1):
                    rb = agent.respond("My DOB is 23 September 1991, convert Skyloom to 12 months.")
                prop_ids.append(next(e["proposal_id"] for e in bank.audit if e["kind"] == "proposal"))
                agent.record_delivery(rb, completed=True)
                bank.on_played(rb, completed=True, readback_audit={"verified": True})
                self.assertTrue(bank.has_delivered_proposal)

                # Feed -45 dBFS room hum into TxBrowserSpeechSources, cross reply boundary, then speak "Yes, I confirm."
                for offset in range(0, len(hum), frame_bytes):
                    chunk = hum[offset : offset + frame_bytes]
                    if len(chunk) == frame_bytes:
                        await sources.process_frame(
                            InputAudioRawFrame(audio=chunk, sample_rate=INPUT_RATE, num_channels=1),
                            FrameDirection.DOWNSTREAM,
                        )
                sources.mark_reply_boundary()
                for idx in range(4):
                    chunk = speech[idx * frame_bytes : (idx + 1) * frame_bytes]
                    await sources.process_frame(
                        InputAudioRawFrame(audio=chunk, sample_rate=INPUT_RATE, num_channels=1),
                        FrameDirection.DOWNSTREAM,
                    )
                await sources.process_frame(VADUserStartedSpeakingFrame(start_secs=0.30), FrameDirection.DOWNSTREAM)
                for offset in range(4 * frame_bytes, len(speech), frame_bytes):
                    chunk = speech[offset : offset + frame_bytes]
                    if len(chunk) == frame_bytes:
                        await sources.process_frame(
                            InputAudioRawFrame(audio=chunk, sample_rate=INPUT_RATE, num_channels=1),
                            FrameDirection.DOWNSTREAM,
                        )
                await sources.process_frame(VADUserStoppedSpeakingFrame(stop_secs=0.70), FrameDirection.DOWNSTREAM)
                await sources.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)

                tagged = [
                    f.metadata.get(SOURCE_OCCURRENCE)
                    for f in pushed
                    if isinstance(f, InputAudioRawFrame) and f.metadata.get(SOURCE_OCCURRENCE) is not None
                ]
                self.assertTrue(tagged)
                occ = tagged[-1]
                self.assertEqual(occ, 2)
                with bank.bind_voice_caller(2, occ):
                    receipt = agent.respond("Yes, I confirm.")
                self.assertIn("12-month EMI", receipt)
                after = bank.snapshot()
                new_emis = [row for row in after["emis"].values() if row["id"] not in before["emis"]]
                self.assertEqual(len(new_emis), 1)
                self.assertEqual(new_emis[0]["term_months"], 12)
            finally:
                bank.close()

        asyncio.run(_commit_under_room_hum())

    def test_shared_runtime_100_files_completely_untouched(self):
        contract = model_contract(ROOT)
        profile = frozen_profile(ROOT)
        self.assertEqual(
            shared_runtime(ROOT, contract),
            "b1bf0b533d5196d5e21990c524167c351c4a1797f528ee4c8b559e0f3d10ccf0",
        )
        self.assertEqual(profile["shared_runtime_sha256"], shared_runtime(ROOT, contract))


if __name__ == "__main__":
    unittest.main()
