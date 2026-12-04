"""Transport authorization and PCM pacing for a receipt replay. These checks do not contact a provider."""

import asyncio
from importlib.util import find_spec
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock


@unittest.skipUnless(find_spec("pipecat") and find_spec("aiortc"), "requires the pinned voice environment")
class CachedReceiptTests(unittest.TestCase):
    def bank(self):
        from agent.voice.server import _BrowserBank
        from bank.fixtures import fixture
        account = fixture()["accounts"]["C018"]
        bank = _BrowserBank(subject_id="C018",caller_number=account["mobile"],notify_phone=lambda: None)
        self.addCleanup(bank.close)
        bank.enable_spoken_transactions()
        bank.invoke("verify_identity", {"date_of_birth":account["date_of_birth"],"full_name":"","mobile_last4":""})
        proposal=bank.invoke("convert_to_emi", {"transaction_id":"TX-C018-1","term_months":12})
        return bank, proposal

    def test_only_the_exact_durable_undelivered_receipt_can_replay(self):
        bank,p = self.bank()
        self.assertIsNone(bank.undelivered_receipt(p["readback"]))
        bank.on_played(p["readback"])
        bank.register_voice_occurrence(1)
        with bank.bind_voice_caller(1,1): bank.on_caller("Yes, I confirm.")
        result=bank.invoke("commit_action",{"proposal_id":p["proposal_id"]})
        text=result["receipt"]["spoken_text"]
        self.assertEqual(bank.undelivered_receipt(text),p["proposal_id"])
        self.assertIsNone(bank.undelivered_receipt(text+" revised"))
        self.assertIsNone(bank.undelivered_receipt(p["readback"]))
        bank.on_played(text)
        self.assertIsNone(bank.undelivered_receipt(text))

    def test_late_ack_from_first_attempt_or_wrong_renderer_never_finishes_second(self):
        from agent.voice.server import _Playback
        from agent.voice.webrtc_media import RenderReference
        from battery.audio.pcm import SignalBounds
        r=_Playback(2,started=perf_counter()-2,ended=True,samples=14400,source_signal=SignalBounds(0,14400,14400),
                    render=RenderReference(600,50,600,[100]*6),proof_id="b"*32,replay_id="c"*32)
        msg={"turn_id":2,"proof_id":"b"*32,"render_attempt_id":"c"*32,"complete":True,"observed_audio_ms":740,
             "observed_signal_span_ms":600,"active_audio_ms":600,"observed_tail_ms":140,
             "observed_activity_regions_ms":[100]*6,"observed_render_gaps_ms":[]}
        self.assertTrue(r.accepts(msg))
        for wrong in ({"proof_id":"a"*32},{"render_attempt_id":None},{"render_attempt_id":"d"*32},
                      {"turn_id":1},{"observed_render_gaps_ms":[[200,220]]},
                      {"observed_signal_span_ms":450},{"observed_activity_regions_ms":[100,100,100,15,100,100]}):
            self.assertFalse(r.accepts({**msg,**wrong}))
        r.receiver_held=True
        self.assertFalse(r.accepts(msg))

    def test_original_budget_closed_route_or_used_replay_cannot_dispatch(self):
        from agent.voice.server import BrowserSession, _Playback
        for have_room,connected,used in ((False,True,False),(True,False,False),(True,True,True)):
            with self.subTest(have_room=have_room,connected=connected,used=used):
                slot=_Playback(2,samples=24000,receipt_id="bank-saved",receipt_pcm=b"a",text="stored",
                               replay_id="active" if used else None)
                s=BrowserSession.__new__(BrowserSession)
                s.closed,s.playback=False,slot
                s.pipeline=SimpleNamespace(is_current=lambda turn: turn==2)
                s.bank=SimpleNamespace(undelivered_receipt=lambda text:"bank-saved")
                s._receipt_room=lambda:60 if have_room else 1
                s._connected_channel=lambda:connected
                s._receipt_unverified=Mock(); s._send=Mock()
                s._offer_receipt_replay(slot)
                s._receipt_unverified.assert_called_once()
                s._send.assert_not_called()
                slot.receiver_held=True
                s._receipt_unverified.reset_mock();s._offer_receipt_replay(slot)
                s._receipt_unverified.assert_not_called()

    def test_replay_uses_remaining_call_time_and_rounds_each_speech_connection_up(self):
        from unittest.mock import patch
        from agent.voice.server import BrowserSession, INPUT_RATE

        session = BrowserSession.__new__(BrowserSession)
        session.created = 80
        session.admitted_at = 100
        session.config = SimpleNamespace(caps=SimpleNamespace(wall_seconds=120, audio_seconds=100))
        session.stt = SimpleNamespace(samples_per_connection={"one": INPUT_RATE + 1, "two": 2 * INPUT_RATE + 1})
        with patch("agent.voice.server.perf_counter", return_value=115):
            self.assertEqual(session._receipt_room(), 95)
        with patch("agent.voice.server.perf_counter", return_value=215):
            self.assertEqual(session._receipt_room(), 5)

    def test_cached_audio_resends_only_the_original_bytes_and_zero_frame_padding(self):
        from agent.voice.webrtc_media import OutboundOpus
        output=OutboundOpus(24000)
        data=bytes(range(256))*5
        chunks=[]
        async def add(block): chunks.append(block); return True
        output.track=SimpleNamespace(add_audio_bytes=add)
        coroutine=output.resend_pcm(data)
        with self.assertRaises(StopIteration): coroutine.send(None)
        self.assertEqual(b"".join(chunks),data+bytes(-len(data)%480))
        self.assertTrue(all(0<len(block)<=960 and len(block)%480==0 for block in chunks))
        calls=[]
        async def closed(block): calls.append(block); return False
        output.track=SimpleNamespace(add_audio_bytes=closed)
        with self.assertRaisesRegex(ValueError,"closed"):
            output.resend_pcm(data).send(None)
        self.assertEqual(len(calls),1)

    def test_original_rejected_receiver_evidence_stays_rejected(self):
        from tools.receipt_render_analysis import analyze
        r=analyze(); first,last=r["turns"]
        self.assertEqual((first["original_accepted"],last["original_accepted"]),(True,False))
        self.assertEqual((last["sender_span_ms"],last["reported_span_ms"],last["receiver_flac_span_ms"]),(34550,32970,32960))
        self.assertEqual((r["original_passed"],r["database_writes"],r["final_rtp_counters_available"]),(False,1,False))


@unittest.skipUnless(find_spec("pipecat") and find_spec("aiortc"), "requires the pinned voice environment")
class ReceiptReplayMessageTests(unittest.IsolatedAsyncioTestCase):
    def session(self):
        from agent.voice.server import BrowserSession, _Playback
        from agent.voice.webrtc_media import RenderReference
        from battery.audio.pcm import SignalBounds

        config = Mock(live=True, human_scenario=None, serial_scenario=None, g1=False, trace_identity={},
                      subject="C018", agent_type=SimpleNamespace(version="v1"))
        session = BrowserSession(config=config, fixture=None, session_id="receipt-ordering")
        reference = RenderReference(600, 50, 600, [100] * 6)
        session.playback = _Playback(2, started=perf_counter() - 2, ended=True, samples=14400,
                                     source_signal=SignalBounds(0, 14400, 14400), receipt_id="recorded",
                                     text="Stored receipt", receipt_pcm=b"fixture", render=reference)
        session.ready = True
        session.pipeline = Mock(is_current=Mock(return_value=True), interrupt=AsyncMock())
        session.bank = SimpleNamespace(audit=[], undelivered_receipt=lambda text: "recorded")
        session._receipt_room = lambda: 60
        session._connected_channel = lambda: True
        session.outbound = Mock(raw_end=0, resend_pcm=AsyncMock(), reference=AsyncMock(return_value=reference))
        return session

    async def test_stale_hold_and_abandon_leave_the_rearmed_receipt_deliverable(self):
        session = self.session()
        slot = session.playback
        first_proof = slot.proof_id
        session._offer_receipt_replay(slot)
        try:
            second = {"turn_id": 2, "proof_id": slot.proof_id, "render_attempt_id": slot.replay_id}
            for stale in ({"turn_id": 2}, {"turn_id": 2, "proof_id": first_proof},
                          {**second, "proof_id": first_proof}, {**second, "render_attempt_id": "d" * 32}):
                await session._on_message({"type": "playout_check", "reason": "receiver_hold", **stale})
                await session._on_message({"type": "receiver_playout_abandoned", **stale})
            self.assertFalse(slot.receiver_held or slot.receiver_abandoned)
            await session._on_message({"type": "receipt_replay_ready", **second})
            async with asyncio.timeout(2):
                while slot.render is None:
                    await asyncio.sleep(0)
            slot.started = perf_counter() - 2
            await session._on_message({"type": "playout_ack", **second, "complete": True, "observed_audio_ms": 740,
                                       "observed_signal_span_ms": 600, "active_audio_ms": 600, "observed_tail_ms": 140,
                                       "observed_activity_regions_ms": [100] * 6, "observed_render_gaps_ms": []})
            self.assertIsNone(session.playback)
            session.pipeline.ack_played.assert_called_once_with(2, completed=True, delivered_text=slot.text)
            session.pipeline.interrupt.assert_not_awaited()
            self.assertEqual([r["kind"] for r in session.audit if r["kind"] in
                              ("playout_ack", "assistant_played", "receipt_delivery_unverified")],
                             ["playout_ack", "assistant_played"])
        finally:
            slot.cancel_tasks()
            await asyncio.gather(slot.replay_task, return_exceptions=True)

    async def test_only_current_abandonment_interrupts_a_held_replay_and_it_ends_unverified(self):
        session = self.session()
        slot = session.playback
        first_proof = slot.proof_id
        session._offer_receipt_replay(slot)
        try:
            current = {"turn_id": 2, "render_attempt_id": slot.replay_id}
            await session._on_message({"type": "receipt_replay_ready", **current})
            await session._on_message({"type": "playout_check", "reason": "receiver_hold", **current})
            self.assertTrue(slot.receiver_held)
            for stale in ({"turn_id": 2}, {**current, "proof_id": first_proof}):
                await session._on_message({"type": "receiver_playout_abandoned", **stale})
            session.pipeline.interrupt.assert_not_awaited()
            await session._on_message({"type": "receiver_playout_abandoned", **current})
            session.pipeline.interrupt.assert_awaited_once()
            # Onset can retire the pipeline reply before the browser terminal is recorded.
            session.pipeline.ack_played.return_value = False
            await asyncio.wait_for(slot.replay_task, 2)
            self.assertIsNone(session.playback)
            terminal, = [r for r in session.audit if r["kind"] == "receipt_delivery_unverified"]
            self.assertEqual((terminal["proposal_id"], terminal["render_attempt_id"]), (slot.receipt_id, slot.replay_id))
            self.assertFalse(any(r["kind"] == "assistant_played" for r in session.audit))
            session.outbound.resend_pcm.assert_not_awaited()
        finally:
            slot.cancel_tasks()
            await asyncio.gather(slot.replay_task, return_exceptions=True)

    async def test_delivery_deadline_and_receiver_readiness_bind_to_the_current_attempt(self):
        from asyncio import Event
        from agent.voice.server import BrowserSession, _Playback

        session = BrowserSession.__new__(BrowserSession)
        session.closed = False
        session.ready = True
        session._offer_receipt_replay = Mock()
        attempt = _Playback(2, receipt_id="bank-receipt", proof_id="b" * 32, replay_id="c" * 32)
        attempt.replay_ready = Event()
        attempt.render = object()
        session.playback = attempt
        deadline = {"type": "receipt_playout_timeout", "turn_id": 2, "proof_id": attempt.proof_id,
                    "render_attempt_id": attempt.replay_id}
        for previous in ({"turn_id": 1}, {"proof_id": "a" * 32}, {"render_attempt_id": None}):
            await session._on_message({**deadline, **previous})
        session._offer_receipt_replay.assert_not_called()
        await session._on_message(deadline)
        session._offer_receipt_replay.assert_called_once_with(attempt)

        ready = {"type": "receipt_replay_ready", "turn_id": 2, "render_attempt_id": attempt.replay_id}
        for previous in ({"turn_id": 1}, {"render_attempt_id": "d" * 32}):
            await session._on_message({**ready, **previous})
        attempt.receiver_held = True
        await session._on_message(ready)
        self.assertFalse(attempt.replay_ready.is_set())
        attempt.receiver_held = False
        await session._on_message(ready)
        self.assertTrue(attempt.replay_ready.is_set())
