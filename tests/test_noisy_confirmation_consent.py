"""A recorded Nova final through the native reply detector, caller source gate and SQLite bank."""

import asyncio
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
from statistics import median
from types import SimpleNamespace
import unittest

from agent import ModelReply, ScriptedModel, ToolCall
from agent.v1 import Agent
from agent.voice.caller_source import VoiceSourceBank
from bank import snapshot_delta
from bank.fixtures import fixture


NOISY = (Path(__file__).resolve().parents[1] / "docs/evidence/workflow-followup-voice-panel" /
         "public-voice-workflow-followup-v1-r1-hinglish-line")
BLOCK = {"card_id": "CARD-C029-1"}
REQUEST = "Block my debit card ending in 2029. My birthday is 3 April 1991."


def choose(name, **args):
    return ModelReply(tool_calls=(ToolCall(name, args),))


def voice_turn(agent, turn, source, text):
    with agent.bank.bind_voice_caller(turn, source):
        return agent.respond(text)


class DeliveredProposalTests(unittest.TestCase):
    def bank(self, subject):
        bank = VoiceSourceBank(subject_id=subject, caller_number=fixture()["accounts"][subject]["mobile"])
        self.addCleanup(bank.close)
        return bank

    def test_only_a_fresh_occurrence_after_an_exact_complete_live_proposal_can_confirm(self):
        for case in ("early", "clipped", "different terms", "cancelled", "old onset", "unbound", "non-affirmative", "fresh"):
            with self.subTest(case=case):
                bank = self.bank("C029")
                before = bank.snapshot()
                agent = Agent(ScriptedModel([choose("block_card", **BLOCK)]), bank)
                bank.register_voice_occurrence(1)
                terms = voice_turn(agent, 1, 1, REQUEST)
                proposal, = [e for e in bank.audit if e["kind"] == "proposal"]
                self.assertFalse(bank.has_delivered_proposal)
                if case == "old onset":
                    bank.register_voice_occurrence(2)
                if case == "clipped":
                    agent.mark_played(terms[:18], completed=False)
                elif case == "different terms":
                    bank.on_played("Different terms. Do you confirm?", completed=True)
                elif case != "early":
                    agent.mark_played(terms)
                self.assertEqual(bank.has_delivered_proposal, case not in ("clipped", "different terms", "early"))
                if case == "cancelled":
                    bank.register_voice_occurrence(2)
                    with bank.bind_voice_caller(2, 2):
                        bank.on_caller("Cancel.")
                    self.assertFalse(bank.has_delivered_proposal)
                occurrence = 3 if case == "cancelled" else 2
                if case != "old onset":
                    bank.register_voice_occurrence(occurrence)
                with bank.bind_voice_caller(occurrence, None if case == "unbound" else occurrence):
                    # "at" was the independent Windows dictation's top reading
                    # on the noisy clip. It supplies no affirmative intent.
                    caller = bank.on_caller("at" if case == "non-affirmative" else "Yes, I confirm.")
                if case in ("unbound", "old onset"):
                    self.assertFalse(caller["trusted"])
                result = bank.invoke("commit_action", {"proposal_id": proposal["proposal_id"]})
                self.assertEqual(result["ok"], case == "fresh")
                self.assertEqual(bool(snapshot_delta(before, bank.snapshot())), case == "fresh")
                self.assertFalse(bank.has_delivered_proposal)

    def test_a_played_otp_prompt_opens_no_consent_window_and_exact_terms_follow_a_real_code(self):
        bank = self.bank("C001")
        agent = Agent(ScriptedModel([choose("unblock_card", card_id="7001")]), bank)
        bank.register_voice_occurrence(1)
        prompt = voice_turn(agent, 1, 1, "Please unblock the credit card ending in 7001. My birthday is 17 April 1993.")
        agent.mark_played(prompt)
        self.assertIn("six-digit code", prompt)
        self.assertFalse(bank.has_pending_proposal)
        self.assertFalse(bank.has_delivered_proposal)
        bank.register_voice_occurrence(2)
        with bank.bind_voice_caller(2, 2):
            bank.on_caller("Yes, I confirm.")
        self.assertFalse(bank.has_delivered_proposal)
        self.assertFalse(any(e["kind"] in ("otp_used", "state_delta") for e in bank.audit))
        bank.register_voice_occurrence(3)
        terms = voice_turn(agent, 3, 3, "My code is " + bank.phone_messages[0]["code"])
        self.assertFalse(bank.has_delivered_proposal)
        agent.mark_played(terms)
        self.assertTrue(bank.has_delivered_proposal)
        self.assertEqual(bank.snapshot()["cards"]["CARD-C001-2"]["status"], "blocked")


def sample_meter(origin, segment):
    from pipecat.frames.frames import InputAudioRawFrame, VADUserStoppedSpeakingFrame
    from pipecat.processors.frame_processor import FrameDirection
    from agent.voice.browser_source import BROWSER_PCM
    from agent.voice.core import SOURCE_OCCURRENCE
    from agent.voice.providers import FakeSTT, _SourceIntervals
    from tools.replay_nova_source import nova_result

    class Capture(FakeSTT):
        fake = False  # Use the real Silero/WebRTC reply detector. No speech service opens.

        def __init__(self):
            super().__init__()
            self.intervals = _SourceIntervals()
            self.submitted = origin
            self.ready = asyncio.Event()
            self.source = self.endpoint_sample = self.endpoint_clock = None

        async def process_frame(self, frame, direction):
            if direction is not FrameDirection.DOWNSTREAM:
                return await super().process_frame(frame, direction)
            if isinstance(frame, InputAudioRawFrame):
                owner = frame.metadata.get(SOURCE_OCCURRENCE)
                count = len(frame.audio) // 2
                if frame.metadata.get(BROWSER_PCM):
                    self.intervals.add_browser(self.submitted, frame.audio, owner)
                else:
                    self.intervals.add(self.submitted, count, owner)
                self.submitted += count
                if self.submitted == segment["submitted_samples"]:
                    self.source = self.intervals.resolve(nova_result(segment))
                    self.ready.set()
            elif isinstance(frame, VADUserStoppedSpeakingFrame) and self.submitted > origin:
                self.endpoint_sample = self.submitted
                self.endpoint_clock = asyncio.get_running_loop().time()
            await super().process_frame(frame, direction)

    return Capture()


@unittest.skipUnless(find_spec("pipecat") and find_spec("soundfile"), "requires the installed CPU voice dependencies")
class NoisyConfirmationPipelineTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from tools.noisy_confirmation_replay import inspect_call
        cls.record = inspect_call(NOISY)

    @asynccontextmanager
    async def call(self):
        from agent.voice.browser_source import BrowserSpeechSources
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeTTS
        from tests import test_voice_consent_ordering as ordering

        r = self.record
        bank = VoiceSourceBank(subject_id="C029", caller_number=fixture()["accounts"]["C029"]["mobile"])
        before = bank.snapshot()
        def commit(messages, tools):
            proposal, = [e for e in bank.audit if e["kind"] == "proposal"]
            return choose("commit_action", proposal_id=proposal["proposal_id"])
        agent = Agent(ScriptedModel([choose("block_card", **BLOCK), commit, ModelReply("Understood.")]), bank)
        sources = BrowserSpeechSources(bank.register_voice_occurrence)
        # Start this bounded integration at the first full 20 ms packet after the
        # archived receiver edge. Keep the provider's original absolute sample clock.
        origin = r["offer_sample"] + (len(r["pcm"]) - r["offer_sample"]) % 320
        stt = sample_meter(origin, r["segment"])
        pipeline = VoicePipeline(agent, stt, FakeTTS(), vad=True, source_processor=sources)
        session = SimpleNamespace(pipeline=pipeline, sources=sources, identity_occurrences=0)
        h = ordering.VoiceConsentOrderingTests()
        try:
            await pipeline.start()
            await h.onset(session)
            await h.endpoint(session)
            await h.final(session, REQUEST, sources.current)
            reply = await h.event(session, "agent_text")
            await h.event(session, "audio_end")
            self.assertEqual(reply.text, r["readback"]["text"])
            self.assertTrue(pipeline.ack_played(reply.turn_id, completed=True, delivered_text=reply.text))
            self.assertTrue(bank.has_delivered_proposal)
            yield session, h, stt, origin, bank, before
        finally:
            await pipeline.close()
            bank.close()

    async def exercise(self, mode):
        from pipecat.frames.frames import TranscriptionFrame
        from pipecat.processors.frame_processor import FrameDirection
        from agent.voice.core import EMPTY_REPLY_STT_LIMIT, SOURCE_OCCURRENCE, SOURCE_SEGMENT_ID, WITHDRAWAL_SECONDS
        from tools.replay_nova_source import nova_result
        from tools.workflow_affirmative_audio import read, references

        r = self.record
        segment = r["segment"]
        async with self.call() as (session, h, stt, origin, bank, before):
            # The source tracker buffers quiet audio. Feed enough original PCM for
            # the retained provider submission landmark to actually reach the meter.
            end = segment["submitted_samples"] + 16000
            audio = r["pcm"][origin:end].copy()
            if mode == "noise":
                item = read(NOISY, "browser.json")["inputs"][-1]
                _, noise = references(item, (NOISY / "caller/confirm.wav").read_bytes())
                audio.fill(0)
                start = r["acoustic"]["decoded_start_sample"] - origin
                audio[start:start + len(noise)] = noise.round().astype("int16")
            for pos in range(0, len(audio), 320):
                await session.pipeline.input_pcm(audio[pos:pos + 320].astype("<i2").tobytes())
            await asyncio.wait_for(stt.ready.wait(), timeout=8)
            self.assertFalse(any(e["kind"] == "state_delta" for e in bank.audit))
            if mode == "noise":
                self.assertIsNone(stt.source)
                self.assertIsNone(stt.endpoint_sample)
                self.assertEqual(session.sources.current, 1)
                return
            self.assertEqual(stt.source, session.sources.current)
            self.assertEqual(stt.source, 2)
            self.assertIsNotNone(stt.endpoint_clock)
            target = r["event"]
            delay = (target["t_ms"] - median(r["server_clock_offsets_ms"]) - stt.endpoint_sample / 16) / 1000
            self.assertGreater(delay, 2.0)
            self.assertLess(delay, 2.5)
            if mode == "expired":
                await h.event(session, "caller_empty")
                self.assertGreaterEqual(asyncio.get_running_loop().time() - stt.endpoint_clock, EMPTY_REPLY_STT_LIMIT - .02)
            else:
                await asyncio.sleep(max(0, stt.endpoint_clock + delay - asyncio.get_running_loop().time()))
            # The final and its three word boundaries are the original Nova result.
            # Detection, a scheduled line and the fixture's expected text cannot supply a yes.
            # The acquisition retained the words but not the provider's from_finalize
            # flag. Exercise a regular is_final segment and a finalized response.
            final = TranscriptionFrame(target["text"], "captured-nova", "", result=nova_result(segment),
                                       finalized=mode != "regular_provider_final")
            final.metadata[SOURCE_OCCURRENCE] = stt.source
            final.metadata[SOURCE_SEGMENT_ID] = segment["id"]
            await session.pipeline._conversation.process_frame(final, FrameDirection.DOWNSTREAM)
            if mode == "expired":
                self.assertEqual((await h.event(session, "late_caller_final")).reason, "unbound_or_settled")
                self.assertEqual(bank.snapshot(), before)
                return
            wait = await h.event(session, "confirmation_wait")
            if mode == "regular_provider_final":
                self.assertGreaterEqual(asyncio.get_running_loop().time() - stt.endpoint_clock, EMPTY_REPLY_STT_LIMIT - .02)
            self.assertEqual(wait.source_occurrence, stt.source)
            self.assertGreaterEqual(wait.wait_ms, WITHDRAWAL_SECONDS * 1000)
            self.assertEqual(bank.snapshot(), before)
            if mode == "withdraw":
                await h.onset(session)
                await h.endpoint(session)
                await h.final(session, "No, wait.", session.sources.current)
                await h.event(session, "agent_text")
                withdrawal = next(e for e in reversed(bank.audit) if e["kind"] == "caller")
                self.assertEqual(withdrawal["text"], "No, wait.")
                self.assertTrue(withdrawal["trusted"])
                self.assertGreater(withdrawal["source_occurrence"], stt.source)
                self.assertEqual(bank.snapshot(), before)
                return
            receipt = await h.event(session, "agent_text")
            await h.event(session, "audio_end")
            self.assertTrue(session.pipeline.ack_played(receipt.turn_id, completed=True, delivered_text=receipt.text))
            write, = [e for e in bank.audit if e["kind"] == "state_delta"]
            played, yes = (bank.audit[write[key] - 1] for key in ("readback_seq", "affirmative_seq"))
            self.assertTrue(played["completed"] and yes["trusted"] and yes["spoken"])
            self.assertLess(played["seq"], yes["seq"])
            self.assertEqual((yes["text"], yes["source_occurrence"]), (target["text"], stt.source))
            self.assertGreaterEqual(write["t_ms"] - wait.t_ms, WITHDRAWAL_SECONDS * 1000)
            card = before["cards"][BLOCK["card_id"]]
            self.assertEqual(snapshot_delta(before, bank.snapshot()), {"cards": {card["id"]:
                             {"before": card, "after": {**card, "status": "blocked"}}}})
            self.assertEqual(sum(bool(e.get("receipt_complete")) for e in bank.audit), 1)

    async def test_real_noisy_nova_words_at_the_recorded_delay_can_commit_once(self):
        await self.exercise("commit")
        await self.exercise("regular_provider_final")

    async def test_the_same_words_after_the_reply_grace_cannot_establish_fresh_consent(self):
        await self.exercise("expired")

    async def test_new_withdrawal_after_the_recovered_yes_revokes_the_write(self):
        await self.exercise("withdraw")

    async def test_the_same_conditioned_noise_alone_has_no_caller_source_or_write(self):
        await self.exercise("noise")
