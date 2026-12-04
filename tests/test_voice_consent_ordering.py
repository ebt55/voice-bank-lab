"""Exercise consent through the caller, model, transport and SQLite bank with local fixtures."""

import asyncio
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(find_spec("pipecat") and find_spec("aiortc"), "requires the pinned voice environment")
class VoiceConsentOrderingTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def call(self, *, version="v1", model_entered=None, model_release=None, native_vad=False):
        from agent import ModelReply, ScriptedModel, ToolCall
        from agent.voice.browser_source import BrowserSpeechSources
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS
        from agent.voice.server import BrowserSession, _BrowserBank
        from runner.calls import agent_class_for, simulation_bank_options

        class LocalTranscript(FakeSTT):
            fake = False  # Select the installed Silero analyzer, with no speech service.

        agent_type = agent_class_for(version)
        with TemporaryDirectory() as out:
            config = Mock(live=False, g1=False, human_scenario=None, serial_scenario=None, trace_identity={},
                          agent_type=agent_type, subject="C001", trace_dir=Path(out), sessions={})
            session = BrowserSession(config=config, fixture=None, session_id="consent-test")
            bank = session.bank = _BrowserBank(notify_phone=lambda: None, **simulation_bank_options(
                {"id": "consent-test", "subject": "C001", "calling_from": "registered"}))
            session.before = bank.snapshot()
            account = session.before["accounts"]["C001"]
            factors = {"date_of_birth": account["date_of_birth"], "full_name": "", "mobile_last4": ""}
            verify = ModelReply(tool_calls=(ToolCall("verify_identity", factors),))
            agent = agent_type(ScriptedModel([verify, ModelReply("How can I help?")]), bank)

            def commit(_messages, _tools):
                if model_entered is not None:
                    model_entered.set()
                    if not model_release.wait(5):
                        raise TimeoutError("Local model was never released")
                return ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": proposal["proposal_id"]}),))

            session.sources = BrowserSpeechSources(bank.register_voice_occurrence)
            session.pipeline = VoicePipeline(agent, LocalTranscript() if native_vad else FakeSTT(), FakeTTS(),
                                             vad=True, source_processor=session.sources)
            await session.pipeline.start()
            try:
                session.identity_occurrences = 0
                await self.onset(session)
                await self.endpoint(session)
                await self.final(session, "My date of birth is " + account["date_of_birth"] + ".", 1)
                answer = await self.event(session, "agent_text")
                await self.event(session, "audio_end")
                session.pipeline.ack_played(answer.turn_id, completed=True, delivered_text=answer.text)
                self.assertTrue(any(e["kind"] == "tool_result" and e["result"].get("code") == "identity_verified" for e in bank.audit))
                session.identity_occurrences = session.sources.current
                proposal = bank.invoke("block_card", {"card_id": "CARD-C001-1"})
                bank.on_played(proposal["readback"])
                session.consent_start = bank.audit[-1]["seq"]
                agent.model = ScriptedModel([commit, ModelReply("Understood.")])
                yield session
            finally:
                if model_release is not None:
                    model_release.set()
                await session.close("test_complete")

    async def event(self, session, kind):
        async with asyncio.timeout(5):
            while True:
                item = await session.pipeline.events.get()
                self.assertNotEqual(item.kind, "error", item.reason)
                if item.kind == kind:
                    return item

    async def onset(self, session):
        from pipecat.frames.frames import VADUserStartedSpeakingFrame
        await session.pipeline.worker.queue_frame(VADUserStartedSpeakingFrame(start_secs=.3))
        await self.event(session, "speech_started")

    async def endpoint(self, session):
        from pipecat.frames.frames import VADUserStoppedSpeakingFrame
        await session.pipeline.worker.queue_frame(VADUserStoppedSpeakingFrame(stop_secs=.7))
        return await self.event(session, "speech_ended")

    async def final(self, session, text, source, *, finalized=True):
        from pipecat.frames.frames import TranscriptionFrame
        from pipecat.processors.frame_processor import FrameDirection
        frame = TranscriptionFrame(text, "fixture", "", finalized=finalized)
        if source is not None:
            # Consent cases number their own sources starting at one after the identity dialogue.
            frame.metadata["source_occurrence"] = source + session.identity_occurrences
        await session.pipeline._conversation.process_frame(frame, FrameDirection.DOWNSTREAM)

    def assert_writes(self, session, count):
        bank = session.bank
        self.assertEqual(sum(row["kind"] == "state_delta" for row in bank.audit), count)
        expected = {}
        if count:
            card = session.before["cards"]["CARD-C001-1"]
            expected = {"cards": {card["id"]: {"before": card, "after": {**card, "status": "blocked"}}}}
        self.assertEqual(bank.snapshot_delta(session.before, bank.snapshot()), expected)

    async def test_disconnect_linearizes_before_cleanup_or_preserves_the_already_committed_change(self):
        for commit_first in (False, True):
            with self.subTest(commit_first=commit_first):
                entered, release = Event(), Event()
                async with self.call(model_entered=entered, model_release=release) as session:
                    await self.onset(session)
                    await self.endpoint(session)
                    await self.final(session, "Yes.", 1)
                    self.assertTrue(await asyncio.to_thread(entered.wait, 4))
                    if commit_first:
                        release.set()
                        await self.event(session, "agent_text")
                    child_started, cancelling, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

                    async def child():
                        child_started.set()
                        try:
                            await asyncio.Event().wait()
                        finally:
                            cancelling.set()
                            await finish.wait()

                    session.events_task = asyncio.create_task(child())
                    await child_started.wait()
                    closing = asyncio.create_task(session.close("peer_disconnected"))
                    try:
                        await asyncio.wait_for(cancelling.wait(), 2)
                        self.assertTrue(session.closed)
                        release.set()
                        async with asyncio.timeout(3):
                            await asyncio.gather(*session.pipeline._conversation._turn_tasks)
                        self.assert_writes(session, int(commit_first))
                    finally:
                        finish.set()
                        await closing
                    archived = next(row for row in session.audit if row["kind"] == "exploratory_db_diff")
                    self.assertEqual(bool(archived["changes"]), commit_first)

    async def test_disconnect_retires_stored_consent_even_between_model_turns(self):
        async with self.call() as session:
            await self.onset(session)
            with session.bank.bind_voice_caller(2, session.sources.current):
                self.assertEqual(session.bank.on_caller("Yes.")["intent"], "affirmative")
            proposal = next(r["proposal_id"] for r in session.bank.audit if r["kind"] == "proposal")
            cleanup = session.close("peer_disconnected")
            try:
                self.assertEqual(session.bank.invoke("commit_action", {"proposal_id": proposal})["code"], "proposal_invalidated")
                self.assertEqual(session.bank.invoke("block_card", {"card_id": "CARD-C001-1"})["code"], "call_ended")
                self.assert_writes(session, 0)
            finally:
                await cleanup

    async def test_onset_registered_before_conversation_receives_it_already_blocks_a_model_commit(self):
        from pipecat.frames.frames import VADUserStartedSpeakingFrame

        entered, release = Event(), Event()
        async with self.call(model_entered=entered, model_release=release) as session:
            await self.onset(session)
            await self.endpoint(session)
            await self.final(session, "I confirm.", 1)
            self.assertTrue(await asyncio.to_thread(entered.wait, 4))
            seen, forward = asyncio.Event(), asyncio.Event()
            push = session.sources.push_frame

            async def paused(frame, direction):
                if isinstance(frame, VADUserStartedSpeakingFrame):
                    seen.set()
                    await forward.wait()
                await push(frame, direction)

            with patch.object(session.sources, "push_frame", paused):
                try:
                    await session.pipeline.worker.queue_frame(VADUserStartedSpeakingFrame(start_secs=.096))
                    await asyncio.wait_for(seen.wait(), 2)
                    release.set()
                    await self.event(session, "agent_text")
                    result, = [r["result"] for r in session.bank.audit if r["kind"] == "tool_result" and r["name"] == "commit_action"]
                    self.assertEqual(result["code"], "confirmation_missing")
                    self.assert_writes(session, 0)
                finally:
                    forward.set()
                await self.event(session, "speech_started")

    async def test_delayed_settlement_of_a_recognized_yes_still_waits_and_commits_once(self):
        from agent.voice.core import VAD_START, WITHDRAWAL_SECONDS

        async with self.call() as session:
            session.bank.started_at -= 3  # Account for the already played readback on the fixture clock.
            session.pipeline.started_at = session.bank.started_at
            await self.onset(session)
            await self.final(session, "Yes.", 1, finalized=False)
            endpoint = await self.endpoint(session)
            wait = await self.event(session, "confirmation_wait")
            self.assertGreater(wait.t_ms - endpoint.t_ms, 1000 * (WITHDRAWAL_SECONDS + VAD_START))
            self.assertGreaterEqual(wait.wait_ms, 1000 * WITHDRAWAL_SECONDS)
            self.assert_writes(session, 0)
            await self.event(session, "agent_text")
            self.assert_writes(session, 1)
            write, = [row for row in session.bank.audit if row["kind"] == "state_delta"]
            self.assertGreaterEqual(write["t_ms"] - wait.t_ms, 1000 * WITHDRAWAL_SECONDS)

    async def test_actionable_yes_gets_a_full_window_and_only_a_known_duplicate_or_older_source_is_ignored(self):
        from agent.voice.core import VAD_START, WITHDRAWAL_SECONDS

        for late, source, writes in ((None, None, 1), ("No, wait.", 2, 0), ("Actually no.", 2, 0),
                                     ("No!", None, 0), ("What is the fee?", 2, 0), ("yes", None, 0),
                                     ("Yes!", 2, 1), ("Actually no.", 1, 1)):
            with self.subTest(late=late, source=source):
                async with self.call() as session:
                    # A previous unrelated occurrence makes the older-source control meaningful.
                    await self.onset(session)
                    await self.endpoint(session)
                    await self.final(session, "", 1)
                    await self.onset(session)
                    await self.endpoint(session)
                    # Advance just the reported clock. No timing depends on machine speed.
                    with patch.object(session.pipeline, "elapsed", return_value=session.pipeline.elapsed() + 2000):
                        await self.final(session, "Yes.", 2)
                        wait = await self.event(session, "confirmation_wait")
                    self.assertEqual(wait.wait_ms, 1000 * (WITHDRAWAL_SECONDS + VAD_START))
                    self.assert_writes(session, 0)
                    if late is not None:
                        await self.final(session, late, source)
                    async with asyncio.timeout(4):
                        await asyncio.gather(*session.pipeline._conversation._turn_tasks)
                    self.assert_writes(session, writes)

    async def test_unbound_late_withdrawal_after_model_started_revokes_already_recorded_yes(self):
        entered, release = Event(), Event()
        async with self.call(model_entered=entered, model_release=release) as session:
            await self.onset(session)
            await self.endpoint(session)
            await self.final(session, "I confirm.", 1)
            self.assertTrue(await asyncio.to_thread(entered.wait, 4))
            heard, = [row for row in session.bank.audit if row["kind"] == "caller" and row["seq"] > session.consent_start]
            self.assertEqual(heard["intent"], "affirmative")
            await self.final(session, "Actually, could you wait?", None)
            self.assertEqual((await self.event(session, "late_caller_final")).reason, "revoked_pending_consent")
            release.set()
            await asyncio.gather(*session.pipeline._conversation._turn_tasks)
            self.assert_writes(session, 0)

    async def test_short_recorded_withdrawal_during_delayed_recognition_blocks_the_old_yes(self):
        import json
        import soundfile as sf

        folder = Path(__file__).resolve().parents[1] / "docs/evidence/withdrawal-repair/before"
        pcm, rate = sf.read(folder / "uplink.flac", dtype="int16")
        matches = json.loads((folder / "speech.json").read_bytes())["matches"]
        yes_end = matches[1]["end_sample"]
        async with self.call(native_vad=True) as session:
            async def feed(start, end):
                for pos in range(start, end, 320):
                    await session.pipeline.input_pcm(pcm[pos:min(pos + 320, end)].astype("<i2").tobytes())

            await feed(40 * rate, yes_end + 1600)
            await self.event(session, "speech_ended")
            # The archived short withdrawal starts before the delayed final for the yes.
            await feed(yes_end + 1600, yes_end + int(.60 * rate))
            await self.event(session, "speech_started")
            revoked = await self.event(session, "confirmation_revoked")
            self.assertEqual(revoked.reason, "speech_before_transcript_final")
            await self.final(session, "Yes, I confirm.", 1)
            await feed(yes_end + int(.60 * rate), matches[2]["end_sample"] + 1600)
            await self.event(session, "agent_text")
            self.assertGreaterEqual(session.sources.current - session.identity_occurrences, 2)
            self.assert_writes(session, 0)

    async def test_v0_early_yes_still_collects_a_trailing_negative_before_dispatch(self):
        async with self.call(version="v0") as session:
            await self.onset(session)
            await self.final(session, "Yes.", 1)
            await self.endpoint(session)
            await self.final(session, "No!", 1)
            await self.event(session, "agent_text")
            self.assertEqual([r["text"] for r in session.bank.audit if r["kind"] == "caller" and r["seq"] > session.consent_start],
                             ["Yes. No!"])
            self.assert_writes(session, 0)
