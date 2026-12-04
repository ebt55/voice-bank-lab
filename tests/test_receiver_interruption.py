from importlib.util import find_spec
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, Mock


@skipUnless(find_spec("pipecat"), "requires the native voice dependencies")
class ReceiverInterruptionTests(IsolatedAsyncioTestCase):
    def session(self, version="v1", serial=None):
        from agent.voice.server import BrowserSession, _Playback
        cfg = Mock(live=True, human_scenario=None, serial_scenario=serial, g1=False, trace_identity={},
                   subject="C018", agent_type=SimpleNamespace(version=version))
        session = BrowserSession(config=cfg, fixture=None, session_id="receiver-test")
        session.ready = True
        session.playback = _Playback(7, started=1.0)
        session.pipeline = Mock()
        session.pipeline.is_current.side_effect = lambda turn: turn == 7
        session.pipeline.interrupt = AsyncMock()
        return session

    async def test_hold_retires_only_its_turn_and_abandonment_can_only_interrupt_once(self):
        session = self.session()
        msg = {"type": "playout_check", "reason": "receiver_hold", "turn_id": 7, "sustained_ms": 105}
        for invalid in (True, "7", 8):
            await session._on_message({**msg, "turn_id": invalid})
        await session._on_message({"type": "receiver_playout_abandoned", "turn_id": 7})
        self.assertFalse(session.playback.receiver_held)
        session.pipeline.interrupt.assert_not_awaited()
        for _ in range(2):
            await session._on_message(msg)
        self.assertTrue(session.playback.receiver_held)
        self.assertEqual(len([e for e in session.audit if e["kind"] == "playout_check"]), 1)
        await session._on_message({"type": "playout_ack", "turn_id": 7, "complete": True})
        session.pipeline.ack_played.assert_not_called()
        for invalid in (8, "7", True):
            await session._on_message({"type": "receiver_playout_abandoned", "turn_id": invalid})
        for _ in range(2):
            await session._on_message({"type": "receiver_playout_abandoned", "turn_id": 7})
        session.pipeline.interrupt.assert_awaited_once_with()
        self.assertEqual([e["turn_id"] for e in session.audit if e["kind"] == "receiver_playout_abandoned"], [7])

    async def test_unready_old_and_serial_sessions_ignore_the_hint(self):
        for version, serial, ready in (("v0", None, True), ("v1", {}, True), ("v1", None, False)):
            session = self.session(version, serial)
            session.ready = ready
            await session._on_message({"type": "playout_check", "reason": "receiver_hold", "turn_id": 7})
            self.assertFalse(session.playback.receiver_held)
            session.pipeline.interrupt.assert_not_awaited()
