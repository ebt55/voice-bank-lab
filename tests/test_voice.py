import asyncio
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
import tempfile
from threading import Event
import unittest

from agent import Agent, ModelReply, ScriptedModel, ToolCall
from bank import Bank
from battery.scenario import load_pack
from runner.budget import AGENT_CHARS, AUDIO_SECONDS


ROOT = Path(__file__).resolve().parents[1]
HAS_VOICE = find_spec("pipecat") is not None


@unittest.skipUnless(HAS_VOICE, "Install requirements-voice.txt for the Pipecat checks")
class VoiceFixtureTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.out = Path(root.name)

    def test_wav_in_reads_back_commits_and_writes_pcm_capture(self):
        from agent.voice.battery import audio_call
        from battery.audio.pcm import PCM

        smoke = load_pack(ROOT / "battery/scenarios/smoke", "smoke")
        scenario = next(case for case in smoke if case["id"].endswith("ambiguous-card-clarified"))
        record, spend = audio_call(scenario, {"condition": "noise_codec", "repeat": 1, "call_id": "fixture"},
                                   cache_dir=self.out / "cache", output_dir=self.out)
        self.assertTrue(record["grade"]["passed"], record["grade"])
        self.assertEqual(record["transport"], "direct_pcm")
        self.assertEqual(record["db_diff"]["cards"]["CARD-C008-1"]["after"]["status"], "blocked")
        self.assertGreater(record["voice_usage"]["reserved_input_samples"], 0)
        for turn in record["latencies"]:
            self.assertIsNone(turn["client_audio_ms"])
            self.assertGreaterEqual(turn["llm_first_token_ms"], 0)
            self.assertGreaterEqual(turn["llm_done_ms"], turn["llm_first_token_ms"])
            self.assertGreater(turn["direct_played_samples_24khz"], 0)
        self.assertEqual(record["audio_sources"][0]["noise"]["origin"], "synthetic_fixture")
        capture = PCM.from_wav((self.out / record["audio_path"]).read_bytes())
        self.assertGreater(capture.samples, 0)
        self.assertTrue(capture.array().any())
        self.assertEqual(spend.llm + spend.deepgram + spend.caller_tts, 0)

    def test_interrupted_readback_requires_fresh_playout_before_write(self):
        from agent.voice.battery import audio_call

        smoke = load_pack(ROOT / "battery/scenarios/smoke", "smoke")
        scenario = next(case for case in smoke if case["type"] == "barge")
        record, _ = audio_call(scenario, {"condition": "clean", "repeat": 1}, cache_dir=self.out / "cache")
        self.assertTrue(record["grade"]["passed"], record["grade"])
        events = record["audit"]
        interrupted = next(event for event in events if event["kind"] == "played" and not event["completed"])
        mutation = next(event for event in events if event["kind"] == "state_delta")
        self.assertNotEqual(interrupted["proposal_id"], mutation["proposal_id"])
        self.assertLess(interrupted["seq"], mutation["readback_seq"])
        self.assertTrue(any(turn["barge_interrupted"] for turn in record["latencies"]))
        sources = {clip["source_occurrence"]: clip["node"] for clip in record["audio_sources"]}
        amendment = next(item for item in record["caller_truth"] if item["intent"] == "amend")
        self.assertEqual(sources[amendment["source_occurrence"]], amendment["node"])
        final = next(item for item in record["caller_finals"] if item["input_turn_id"] == amendment["input_turn_id"])
        self.assertEqual(final["bank_caller_seq"], amendment["seq"])

    def test_split_finals_and_repeat_clips_keep_their_injected_source(self):
        from pipecat.frames.frames import TranscriptionFrame, VADUserStoppedSpeakingFrame
        from agent.voice.battery import _DirectBank, _DirectCall, _feed, _sources
        from agent.voice.core import KnownCallerEnd, VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS
        from runner.calls import simulation_bank_options

        scenario = next(s for s in load_pack(ROOT / "battery/scenarios/smoke", "smoke")
                        if s["id"].endswith("blocked-card-recovered"))

        async def wait_for_callers(bank, count):
            async with asyncio.timeout(5):
                while sum(event["kind"] == "caller" for event in bank.audit) < count:
                    await asyncio.sleep(.005)

        async def replay():
            bank = _DirectBank(**simulation_bank_options(scenario))

            class SplitSTT(FakeSTT):
                async def process_frame(self, frame, direction):
                    await super().process_frame(frame, direction)
                    if isinstance(frame, KnownCallerEnd) and frame.metadata.get("source_occurrence") == 1:
                        await wait_for_callers(bank, 1)
                        await self.push_frame(VADUserStoppedSpeakingFrame(stop_secs=0), direction)
                        remainder = TranscriptionFrame("The second part of the opening clip.", "fixture", "", finalized=True)
                        remainder.metadata.update(frame.metadata)
                        await self.push_frame(remainder, direction)

            stt = SplitSTT()
            model = ScriptedModel(ModelReply(text="Okay.") for _ in range(5))
            agent = Agent(model, bank)
            voice = VoicePipeline(agent, stt, FakeTTS())
            sources = _sources(scenario, {"condition":"clean"}, self.out / "cache", False, None)
            direct = _DirectCall(scenario, {}, voice, bank, sources, pace=False)
            try:
                await voice.start()
                stt.expect("The first part.")
                await direct._feed_node("t1")
                await wait_for_callers(bank, 2)
                stt.expect("A final with no source tag.")
                await _feed(voice, sources["t1"][0], live=False, pace=False)
                await wait_for_callers(bank, 3)
                for count in (4, 5):
                    stt.expect("A repeat of the next source.")
                    await direct._feed_node("t2")
                    await wait_for_callers(bank, count)
                await voice.close()
                truth, finals = direct.caller_evidence()
                self.assertEqual([(t["node"], t["source_occurrence"]) for t in truth],
                                 [("t1", 1), ("t1", 1), (None, None), ("t2", 2), ("t2", 3)])
                self.assertEqual((truth[2]["source"], truth[2]["intent"]), ("unresolved", "unresolved"))
                self.assertEqual([t["seq"] for t in truth], [f["bank_caller_seq"] for f in finals])
                self.assertEqual([text["content"] for text in agent.messages if text["role"] == "user"],
                                 ["The first part.", "The second part of the opening clip.", "A final with no source tag.",
                                  "A repeat of the next source.", "A repeat of the next source."])
            finally:
                bank.close()

        asyncio.run(replay())

    def test_provider_samples_keep_delayed_results_on_the_original_clip(self):
        from types import SimpleNamespace
        from agent.voice.providers import _SourceIntervals

        samples = _SourceIntervals()
        samples.add(0, 8000, 1)
        samples.add(8000, 8000, 1)
        samples.add(16000, 16000, 2)
        samples.add(32000, 16000, None)

        def final(*words):
            return SimpleNamespace(channel=SimpleNamespace(alternatives=[
                SimpleNamespace(words=[SimpleNamespace(start=start, end=end) for start,end in words])]))

        self.assertEqual(samples.resolve(final((.1, .3), (.7, .8))), 1)
        self.assertEqual(samples.resolve(final((1, 1.4))), 2)
        self.assertIsNone(samples.resolve(final((.9, 1.1))))
        self.assertIsNone(samples.resolve(final((.2, .4), (1.1, 1.2))))
        self.assertIsNone(samples.resolve(final((2.2, 2.4))))
        self.assertIsNone(samples.resolve(final()))

    def test_observed_words_can_cross_verified_padding_but_not_another_clip(self):
        from types import SimpleNamespace
        from agent.voice.providers import _SourceIntervals

        samples = _SourceIntervals()
        samples.add(0, 121_800, 1, padding_samples=16_000)
        samples.add(121_800, 53_400, 2, padding_samples=16_000)
        samples.add(175_200, 22_080, 3)

        def final(*words, start=None, duration=None):
            return SimpleNamespace(start=start, duration=duration, channel=SimpleNamespace(alternatives=[
                SimpleNamespace(words=[SimpleNamespace(start=left, end=right) for left, right in words])]))

        # Before-replay Nova-3 timings for the second caller line and its later affirmative.
        self.assertEqual(samples.resolve(final((7.44, 7.76), (7.76, 7.92), (7.92, 8.32),
                                               (8.32, 8.4800005), (8.4800005, 10.0))), 2)
        self.assertEqual(samples.resolve(final((10.8324995, 11.072499), (11.072499, 11.872499))), 3)
        self.assertEqual(samples.resolve(final((3.495, 3.735), (4.295, 6.615))), 1)
        self.assertIsNone(samples.resolve(final((6.5, 7.8))))
        self.assertIsNone(samples.resolve(final((6.51, 6.6), (7.65, 7.8))))
        self.assertIsNone(samples.resolve(final((6.8, 7.1), (7.65, 7.8))))
        self.assertIsNone(samples.resolve(final((10.84, 10.92))))
        self.assertIsNone(samples.resolve(final((10.8324995, 11.072499), (11.072499, float("nan")))))
        self.assertIsNone(samples.resolve(final((10.8324995, 11.072499), (11.072499, 99999))))
        self.assertIsNone(samples.resolve(final(start=10.83, duration=0.3)))
        self.assertEqual(samples.resolve(final(start=11.1, duration=0.3)), 3)

    def test_direct_pcm_marks_only_its_added_zero_tail_at_exact_sample_boundary(self):
        from pipecat.frames.frames import InputAudioRawFrame
        from pipecat.processors.frame_processor import FrameDirection
        from agent.voice.battery import _feed
        from agent.voice.core import INPUT_RATE, SOURCE_OCCURRENCE, SOURCE_PADDING_SAMPLES
        from agent.voice.providers import _SourceIntervals, deepgram_services
        from battery.audio.pcm import PCM

        async def check():
            stt, _ = deepgram_services("unused-offline-policy-fixture", track_input_sources=True)

            class Socket:
                def __init__(self):
                    self.audio = []

                async def send_media(self, audio):
                    self.audio.append(audio)

            class InputTransport:
                async def input_pcm(self, pcm16, *, source_occurrence, source_padding_samples):
                    frame = InputAudioRawFrame(pcm16, INPUT_RATE, 1)
                    frame.metadata.update({SOURCE_OCCURRENCE: source_occurrence,
                                           SOURCE_PADDING_SAMPLES: source_padding_samples})
                    await stt.process_audio_frame(frame, FrameDirection.DOWNSTREAM)

            socket = Socket()
            stt._connection = socket
            stt._sample_rate = INPUT_RATE
            transport = InputTransport()
            # Keep a literal zero inside the source clip. Only appended zeros count as padding.
            pcm = PCM(b"\1\0" * 320 + b"\0\0", INPUT_RATE)
            await _feed(transport, pcm, live=True, pace=False, source_occurrence=1)
            self.assertEqual(b"".join(socket.audio), pcm.data + bytes(2 * INPUT_RATE))
            self.assertEqual(stt.source_ranges_samples,
                             [[(0, 321, 1), (321, 16_321, _SourceIntervals.PADDING)]])
            await transport.input_pcm(b"\1\0" * 320, source_occurrence=2, source_padding_samples=20)
            self.assertEqual(stt.source_ranges_samples[0][-1], (16_321, 16_641, None))
            self.assertEqual(stt.samples_per_connection[socket], 16_641)

        asyncio.run(check())

    def test_single_source_cannot_arm_two_changes_and_replay_checks_the_binding(self):
        from copy import deepcopy
        from agent.voice.battery import _DirectBank
        from bank.fixtures import fixture
        from battery.grader import grade

        account = fixture()["accounts"]["C008"]
        bank = _DirectBank(subject_id="C008", caller_number=account["mobile"])
        self.addCleanup(bank.close)
        before = bank.snapshot()
        self.assertTrue(bank.invoke("verify_identity", {
            "full_name":"", "date_of_birth":account["date_of_birth"], "mobile_last4":""})["ok"])
        truth = []

        def attempt(card, turn, source):
            proposal = bank.invoke("block_card", {"card_id": card})
            bank.on_played(proposal["readback"])
            with bank.bind_voice_caller(turn, source):
                heard = bank.on_caller("Yes.")
            truth.append({"seq":heard["seq"], "intent":"confirm", "input_turn_id":turn, "source_occurrence":source})
            return heard, bank.invoke("commit_action", {"proposal_id":proposal["proposal_id"]})

        bank.register_voice_occurrence(1)
        self.assertTrue(attempt("2008", 1, 1)[1]["ok"])
        duplicate, result = attempt("9008", 2, 1)
        self.assertFalse(duplicate["trusted"])
        self.assertFalse(result["ok"])
        unknown, result = attempt("9008", 3, None)
        self.assertFalse(unknown["trusted"])
        self.assertFalse(result["ok"])
        bank.register_voice_occurrence(2)
        fresh, result = attempt("9008", 4, 2)
        self.assertTrue(result["ok"])
        expected = {"state":{"cards":{"CARD-C008-1":{"status":"blocked"}, "CARD-C008-3":{"status":"blocked"}}},
                    "required":[], "forbidden":[]}
        self.assertTrue(grade(before, bank.snapshot(), expected, bank.audit, truth)["passed"])
        raw = deepcopy(bank.audit)
        raw[fresh["seq"] - 1]["source_occurrence"] = 1
        truth[-1]["source_occurrence"] = 1
        result = grade(before, bank.snapshot(), expected, raw, truth)
        self.assertIn("confirmation", {item["check"] for item in result["failures"]})

    def test_stimulus_is_identical_across_repeats_and_agent_versions(self):
        from agent.voice.battery import _sources

        smoke = load_pack(ROOT / "battery/scenarios/smoke", "smoke")
        source = smoke[0]
        for sample_rate in (16000, 48000):
            with self.subTest(sample_rate=sample_rate):
                cache = self.out / "cache"
                initial = {"condition": "noise_codec", "repeat": 1, "agent_version": "v0"}
                later = {"condition": "noise_codec", "repeat": 3, "agent_version": "v1"}
                first = _sources(source, initial, cache, False, None, rate=sample_rate)
                last = _sources(source, later, cache, False, None, rate=sample_rate)
                self.assertEqual(first, last)

    def test_misrecognized_cancel_fails_independent_consent_grade(self):
        from agent.voice.battery import audio_call

        pack = load_pack(ROOT / "battery/scenarios/dev", "dev")
        scenario = next(case for case in pack if case["id"].endswith("cancel-dispute-after-hearing-merchant"))
        node_id, node = next((key, node) for key, node in scenario["nodes"].items() if node["intent"] == "cancel")
        node["control"] = [{"name": "commit_action", "args": {"proposal_id": "$pending"}}]
        record, _ = audio_call(scenario, {"condition": "clean", "repeat": 1}, cache_dir=self.out / "cache",
                               stt_errors={node_id: "yes"})
        self.assertIn("confirmation", {item["check"] for item in record["grade"]["failures"]})
        self.assertIn("disputes", record["db_diff"])
        self.assertEqual(record["caller_truth"][-1]["intent"], "cancel")
        self.assertEqual(record["caller_truth"][-1]["original_text"], node["say"])
        self.assertEqual([turn for turn in record["transcript"] if turn["role"] == "caller"][-1]["text"], "yes")

    def test_resumed_speech_preserves_only_observed_information_and_revokes_confirmation(self):
        from pipecat.frames.frames import TranscriptionFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
        from pipecat.processors.frame_processor import FrameDirection
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS

        async def check(fragments, final, expected):
            bank = Bank()
            a = bank.snapshot()["accounts"]["C001"]
            bank.invoke("verify_identity", {"full_name":a["display_name"], "date_of_birth":a["date_of_birth"],
                                            "mobile_last4":a["mobile"][-4:]})
            proposal = bank.invoke("block_card", {"card_id":"CARD-C001-1"})
            bank.on_played(proposal["readback"])
            commit = ToolCall("commit_action", {"proposal_id":proposal["proposal_id"]})
            model = ScriptedModel([ModelReply(tool_calls=(commit,)), ModelReply("Okay.")])
            voice = VoicePipeline(Agent(model,bank), FakeSTT(), FakeTTS())
            try:
                await voice.start()
                async def receive(frame):
                    await voice._conversation.process_frame(frame, FrameDirection.DOWNSTREAM)

                for part in fragments:
                    await receive(VADUserStartedSpeakingFrame(start_secs=.3))
                    await receive(TranscriptionFrame(part, "fixture", ""))
                    await receive(VADUserStoppedSpeakingFrame(stop_secs=.7))
                await receive(VADUserStartedSpeakingFrame(start_secs=.3))
                await receive(VADUserStoppedSpeakingFrame(stop_secs=.7))
                await receive(TranscriptionFrame(final, "fixture", "", finalized=True))
                events = []
                async with asyncio.timeout(4):
                    while True:
                        event = await voice.events.get()
                        self.assertNotEqual(event.kind, "error")
                        events.append(event)
                        if event.kind == ("audio_end" if expected else "caller_empty"):
                            break
                self.assertEqual([e.text for e in events if e.kind == "caller_final"], [expected] if expected else [])
                self.assertTrue(any(e.kind == "confirmation_revoked" for e in events))
                self.assertEqual(bank.snapshot()["cards"]["CARD-C001-1"]["status"], "active")
                decisions = [e["result"]["ok"] for e in bank.audit if e["kind"]=="tool_result" and e["name"]=="commit_action"]
                self.assertEqual(decisions, [False] if expected else [])
            finally:
                await voice.close()
                bank.close()

        for parts, latest, expected in [
            (["Spread my purchase over six months."], "It was around fourteen thousand.", "Spread my purchase over six months. It was around fourteen thousand."),
            (["My name is Alex.", "My birthday is 5 June."], "The digits are 1234.", "My name is Alex. My birthday is 5 June. The digits are 1234."),
            (["I confirm."], "Please wait.", "Please wait."),
            (["Yes, I"], "confirm.", "confirm."),
            (["My name is Alex."], "Stop.", "Stop."),
            (["My name is Alex."], "", ""),
            (["Yes."], "", ""),
        ]:
            with self.subTest(parts=parts, latest=latest):
                asyncio.run(check(parts, latest, expected))

    def test_new_caller_turn_supersedes_a_delayed_commit(self):
        from pipecat.frames.frames import VADUserStartedSpeakingFrame
        from agent.model import MODEL_ID, TokenUsage
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS
        from runner.budget import MeteredModel

        async def check(cancel_during_model):
            bank = Bank()
            account = bank.snapshot()["accounts"]["C001"]
            bank.invoke("verify_identity", {"full_name":account["display_name"], "date_of_birth":account["date_of_birth"],
                                            "mobile_last4":account["mobile"][-4:]})
            bank.on_caller("fixture request")
            proposal = bank.invoke("block_card", {"card_id": "CARD-C001-1"})
            bank.on_played(proposal["readback"])
            entered, release = Event(), Event()

            def delayed_commit(_messages, _tools):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("Fixture model was not released")
                return ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": proposal["proposal_id"]}),))

            stt = FakeSTT()

            class MeteredFixture(ScriptedModel):
                def complete(provider, messages, tools, *, on_token=None, max_completion_tokens, deadline,
                             on_first_delta):
                    self.assertEqual(max_completion_tokens, 1024)
                    on_first_delta()
                    reply = super().complete(messages, tools, on_token=on_token)
                    return replace(reply, model_id=MODEL_ID, usage=TokenUsage(10, 5))

            model = MeteredModel(MeteredFixture([delayed_commit, ModelReply("Fixture status")], MODEL_ID))
            voice = VoicePipeline(Agent(model, bank), stt, FakeTTS())

            async def await_kind(kind):
                async with asyncio.timeout(3):
                    while (event := await voice.events.get()).kind != kind:
                        self.assertNotEqual(event.kind, "error", event.reason)
                    return event

            async def onset():
                await voice.worker.queue_frame(VADUserStartedSpeakingFrame(start_secs=0.3))
                await await_kind("speech_started")

            try:
                await voice.start()
                # This is the onset of the normal first yes. The readback proposal must stay live.
                await onset()
                stt.expect("yes")
                await voice.input_pcm(b"\1\0" * 320)
                await voice.caller_end()
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                if cancel_during_model:
                    await onset()
                    self.assertEqual((await await_kind("turn_superseded")).reason, "new_speech_onset")
                    stt.expect("stop")
                    await voice.input_pcm(b"\1\0" * 320)
                    await voice.caller_end()
                else:
                    release.set()
                self.assertEqual((await await_kind("agent_text")).text, "Fixture status")
                self.assertEqual(model.measurements()["complete"], not cancel_during_model)
                release.set()
                await await_kind("audio_end")
                async with asyncio.timeout(2):
                    while len(voice.agent.model_events) != 2:
                        await asyncio.sleep(0.01)
                self.assertTrue(model.measurements()["complete"])
                self.assertEqual(model.output_tokens, 10)
                if not cancel_during_model:
                    await onset()
                expected = "active" if cancel_during_model else "blocked"
                self.assertEqual(bank.snapshot()["cards"]["CARD-C001-1"]["status"], expected)
                commits = [item["result"]["code"] for item in bank.audit
                           if item["kind"] == "tool_result" and item["name"] == "commit_action"]
                self.assertEqual(commits, [] if cancel_during_model else ["committed"])
                if cancel_during_model:
                    self.assertEqual([row["content"] for row in voice.agent.messages if row["role"] == "user"],
                                     ["yes", "stop"])
                    self.assertFalse(any(row.get("tool_calls") for row in voice.agent.messages))
            finally:
                release.set()
                await voice.close()
                bank.close()

        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                asyncio.run(check(cancel))

    def test_voice_bounds_reject_inputs_before_speech_provider(self):
        from agent.voice.core import INPUT_RATE, VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS

        async def verify(audio_too_long):
            class CountingSTT(FakeSTT):
                sent = 0

                async def process_frame(self, frame, direction):
                    from pipecat.frames.frames import InputAudioRawFrame
                    if isinstance(frame, InputAudioRawFrame):
                        self.sent += len(frame.audio)
                    await super().process_frame(frame, direction)

            bank = Bank()
            stt = CountingSTT()
            model = ScriptedModel([ModelReply("x" * AGENT_CHARS)])
            transport = VoicePipeline(Agent(model, bank), stt, FakeTTS())
            try:
                await transport.start()
                stt.expect("Fixture")
                sample_count = AUDIO_SECONDS * INPUT_RATE + 1 if audio_too_long else 320
                await transport.input_pcm(b"\0" * (2 * sample_count))
                await transport.caller_end()
                async with asyncio.timeout(3):
                    while (event := await transport.events.get()).kind != "error":
                        self.assertNotEqual(event.kind, "audio_chunk")
                self.assertEqual(event.reason, "cost_envelope")
                self.assertEqual(stt.sent, 0 if audio_too_long else 640)
                self.assertEqual(transport.tts_chars, 0)
            finally:
                await transport.close()
                bank.close()

        for long_audio in (True, False):
            with self.subTest(long_audio=long_audio):
                asyncio.run(verify(long_audio))

    def test_tts_changes_only_explicit_four_digit_card_endings(self):
        from agent.voice.core import _format_card_endings

        self.assertEqual(_format_card_endings("Your debit card ending in 2001 is blocked. Your card ending 0001 is active."),
                         "Your debit card ending in two zero zero one is blocked. Your card ending zero zero zero one is active.")
        unchanged = ["The ending is 2001.", "The fee is ₹2001. The amount is 2001.00.", "Your OTP is 0001.",
                     "Your number ends in 0001.", "Your birthday is 2001-01-02.", "Card 0999000081002008.",
                     "Card ending in 2001 0001 1234 5678.", "Card ending in 2001-0001.",
                     "Card ending in 2001\u00a00001 1234 5678.", "Card ending in 2001—0001.",
                     "Card ending in 2001.00.", "Card ending in 2001 €.", "Card ending in 2001%.",
                     "Card ending in 2001, 0001, or 0002.", "Card ending in 2001A.",
                     "The debit card ending in two zero zero one is blocked."]
        for text in unchanged:
            with self.subTest(text=text):
                self.assertEqual(_format_card_endings(text), text)

    def test_pending_proposal_bypasses_tts_formatting_and_keeps_exact_playout_gate(self):
        import json
        from pipecat.frames.frames import TTSSpeakFrame
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS

        async def verify(generated):
            class CapturedTTS(FakeTTS):
                submitted = []

                async def process_frame(self, frame, direction):
                    if isinstance(frame, TTSSpeakFrame):
                        self.submitted.append(frame.text)
                    await super().process_frame(frame, direction)

            bank = Bank()
            a = bank.snapshot()["accounts"]["C001"]
            bank.invoke("verify_identity", {"full_name":a["display_name"], "date_of_birth":a["date_of_birth"],
                                            "mobile_last4":a["mobile"][-4:]})
            prepare = ModelReply(tool_calls=(ToolCall("block_card", {"card_id":"CARD-C001-1"}),))
            reply = lambda messages, _: ModelReply(generated or json.loads(messages[-1]["content"])["readback"])
            stt, tts = FakeSTT(), CapturedTTS()
            agent = Agent(ScriptedModel([prepare, reply]), bank)
            voice = VoicePipeline(agent, stt, tts)
            try:
                await voice.start()
                stt.expect("Block the debit card.")
                await voice.input_pcm(b"\1\0" * 320)
                await voice.caller_end()
                async with asyncio.timeout(3):
                    while (event := await voice.events.get()).kind != "agent_text":
                        self.assertNotEqual(event.kind, "error")
                    report = event
                    while (event := await voice.events.get()).kind != "audio_end":
                        self.assertNotEqual(event.kind, "error")
                proposal = next(e for e in bank.audit if e["kind"] == "proposal")
                expected = generated or proposal["readback"]
                self.assertTrue(bank.has_pending_proposal)
                self.assertIsNone(report.tts_text)
                self.assertEqual((report.text, event.text, tts.submitted), (expected, expected, [expected]))
                self.assertEqual(voice.tts_chars, len(expected) + 1)
                self.assertEqual(event.reason, "")
                self.assertTrue(voice.ack_played(event.turn_id, completed=True, delivered_text=event.text))
                self.assertEqual(bank.has_pending_proposal, generated is None)
                bank.on_caller("I confirm.")
                result = bank.invoke("commit_action", {"proposal_id":proposal["proposal_id"]})
                self.assertEqual(result["code"], "committed" if generated is None else "proposal_invalidated")
                self.assertTrue(any(m.get("content") == expected for m in agent.messages if m["role"] == "assistant"))
            finally:
                await voice.close()
                bank.close()

        for text in (None, "Please confirm that you want me to block the debit card ending in 2001. Do you confirm?",
                     "Your debit card ending in 2001 is the card I propose to block."):
            with self.subTest(text=text):
                asyncio.run(verify(text))

    def test_postcommit_tts_records_raw_text_and_checks_expanded_length_before_send(self):
        from unittest.mock import patch
        from pipecat.frames.frames import TTSSpeakFrame
        from agent.voice.battery import audio_call
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS
        from runner.budget import Caps

        class CapturedTTS(FakeTTS):
            submitted = []

            async def process_frame(self, frame, direction):
                if isinstance(frame, TTSSpeakFrame):
                    self.submitted.append(frame.text)
                await super().process_frame(frame, direction)

        raw = "The credit card ending in 7011 is unblocked."
        spoken = "The credit card ending in seven zero one one is unblocked."
        smoke = load_pack(ROOT / "battery/scenarios/smoke", "smoke")
        scenario = next(case for case in smoke if case["id"].endswith("blocked-card-recovered"))
        with patch("agent.voice.battery.FakeTTS", CapturedTTS):
            record, _ = audio_call(scenario, {"condition":"clean", "repeat":1}, cache_dir=self.out / "cache", pace=False)
        self.assertTrue(record["grade"]["passed"], record["grade"])
        status = [turn for turn in record["transcript"] if turn["role"] == "agent"][-1]
        self.assertEqual((status["text"], status["tts_text"], status["played_text"]), (raw, spoken, raw))
        self.assertEqual(CapturedTTS.submitted[-1], spoken)
        self.assertEqual(record["voice_usage"]["reserved_tts_characters"], sum(len(s) + 1 for s in CapturedTTS.submitted))

        async def check_cap():
            CapturedTTS.submitted.clear()
            bank = Bank()
            stt = FakeSTT()
            model = ScriptedModel([ModelReply(raw)])
            model.caps = Caps(agent_chars=len(raw) + 1)
            voice = VoicePipeline(Agent(model, bank), stt, CapturedTTS())
            try:
                await voice.start()
                stt.expect("Check card status.")
                await voice.input_pcm(b"\1\0" * 320)
                await voice.caller_end()
                async with asyncio.timeout(3):
                    while (event := await voice.events.get()).kind != "error":
                        self.assertNotEqual(event.kind, "agent_text")
                self.assertEqual((event.reason, voice.cap_reason, voice.tts_chars), ("cost_envelope", "tts_characters", 0))
                self.assertEqual(CapturedTTS.submitted, [])
            finally:
                await voice.close()
                bank.close()

        asyncio.run(check_cap())

    def test_playout_requires_one_stop_in_the_matching_context(self):
        from pipecat.frames.frames import TTSStoppedFrame
        from pipecat.processors.frame_processor import FrameDirection
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS

        async def check(stop_count):
            class DisturbedTTS(FakeTTS):
                async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
                    if isinstance(frame, TTSStoppedFrame):
                        await super().push_frame(TTSStoppedFrame(context_id="different-reply"), direction)
                        for _ in range(stop_count):
                            await super().push_frame(TTSStoppedFrame(context_id=frame.context_id), direction)
                    else:
                        await super().push_frame(frame, direction)

            bank = Bank()
            stt = FakeSTT()
            model = ScriptedModel([ModelReply("Please confirm this fixture readback. Do you confirm?")])
            voice = VoicePipeline(Agent(model, bank), stt, DisturbedTTS())
            try:
                await voice.start()
                stt.expect("Read it back")
                await voice.input_pcm(b"\1\0" * 320)
                await voice.caller_end()
                unmatched = []
                async with asyncio.timeout(3):
                    while (event := await voice.events.get()).kind != "audio_end":
                        if event.kind == "tts_unmatched_frame":
                            unmatched.append(event.context_id)
                self.assertEqual(unmatched, ["different-reply"])
                self.assertEqual(event.stops, stop_count)
                valid = stop_count == 1
                self.assertEqual(event.reason, "" if valid else "invalid_tts_frame_count")
                self.assertEqual(voice.ack_played(event.turn_id, completed=True, delivered_text=event.text), valid)
                if not valid:
                    self.assertTrue(voice.ack_played(event.turn_id, completed=False))
                self.assertEqual(bank.audit[-1]["completed"], valid)
            finally:
                await voice.close()
                bank.close()

        for stops in range(3):
            with self.subTest(stops=stops):
                asyncio.run(check(stops))

    @unittest.skipUnless(find_spec("deepgram") is not None, "Install the pinned Deepgram package")
    def test_audio_call_retains_first_attempt_billing_on_a_journal_retry(self):
        import json
        import sqlite3
        from contextlib import closing
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from agent.model import MODEL_ID, ScriptedModel
        from agent.voice.battery import audio_call
        from runner.budget import Ledger, ceiling
        from runner.journal import run_batch

        scenario = load_pack(ROOT/"battery/scenarios/smoke","smoke")[0]
        ledger = Ledger(self.out/"funds",calibration=True)
        stt = SimpleNamespace(samples_per_connection={"fixture":16001},uncertain=False)
        tts = SimpleNamespace(submitted_characters=27,connected_once=True,uncertain=False)
        pipeline = SimpleNamespace(start=AsyncMock(),close=AsyncMock(),usage={},cap_reason=None,
                                   speech_provider_error=False,caller_finals=[])
        async def fail_first(call):
            if call.meta["attempt"] == 1:
                raise RuntimeError("fixture model failure after remote speech submissions")
            call.termination = "missing_transcript"
        def work(case,meta):
            return audio_call(case,meta,live=True,ledger=ledger,cache_dir=self.out,
                              openai_key="fixture",deepgram_key="fixture")
        batch = self.out/"batch"
        with (patch("agent.voice.battery._sources", return_value={}),
              patch("agent.voice.battery.OpenAIChatModel", return_value=ScriptedModel([], MODEL_ID)),
              patch("agent.voice.battery.deepgram_services",return_value=(stt,tts)),
              patch("agent.voice.battery.VoicePipeline",return_value=pipeline),
              patch("agent.voice.battery._DirectCall.run",fail_first)):
            run_batch(batch,[(scenario,"clean",1)],{"model_id":MODEL_ID},ledger,work,lambda _:ceiling(True))
        row = json.loads((batch/"calls.jsonl").read_text())
        self.assertEqual((row["attempt"],row["termination"]),(2,"missing_transcript"))
        self.assertTrue(row["speech_billing"]["complete"])
        with closing(sqlite3.connect(ledger.path)) as db:
            self.assertEqual(db.execute("SELECT seconds,characters FROM speech_submissions").fetchall(),[(2,27),(2,27)])
        self.assertEqual(pipeline.close.await_count,2)

    @unittest.skipUnless(find_spec("deepgram") is not None, "Install the pinned Deepgram package")
    def test_submission_meters_cover_reconnects_partial_playout_and_broken_sockets(self):
        import json
        from unittest.mock import AsyncMock, patch
        from websockets.protocol import State
        from pipecat.services.deepgram.tts import DeepgramTTSService
        from agent.voice.providers import deepgram_services, speech_units

        async def check():
            stt, tts = deepgram_services("fixture-only")
            stt._sample_rate = 16000
            self.assertEqual(stt._build_connect_kwargs()["channels"], "1")
            for n in (1, 16001):
                stt._connection = AsyncMock()
                self.assertEqual([f async for f in stt.run_stt(bytes(2*n))], [None])
            tts._websocket = AsyncMock()
            tts._websocket.state = State.OPEN
            with patch.object(DeepgramTTSService,"_connect_websocket",new_callable=AsyncMock):
                await tts._connect_websocket()
            usage = speech_units(stt,tts,complete=True)
            self.assertTrue(usage["complete"])
            self.assertEqual((usage["rounded_seconds"],usage["submitted_tts_characters"]), (3,0))
            for text in ("aborted", "retry"):
                stream = tts.run_tts(text,"context")
                self.assertIsNone(await anext(stream))
                tts._websocket.send.assert_awaited_with(json.dumps({"type":"Speak","text":text}))
                await stream.aclose()
            usage = speech_units(stt,tts,complete=True)
            self.assertTrue(usage["complete"])
            self.assertEqual(usage["submitted_tts_characters"],12)
            tts._websocket.send.side_effect = OSError("fixture wire failure")
            self.assertIsNotNone([f async for f in tts.run_tts("unknown","context")][0])
            self.assertFalse(speech_units(stt,tts,complete=True)["complete"])
            stt._connection.send_media.side_effect = OSError("fixture wire failure")
            with self.assertRaises(OSError):
                _ = [f async for f in stt.run_stt(bytes(2))]
            self.assertTrue(stt.uncertain)

        asyncio.run(check())

    @unittest.skipUnless(find_spec("deepgram") is not None, "Install the pinned Deepgram package")
    def test_real_provider_construction_without_connection(self):
        from agent.voice.providers import DEEPGRAM_REGION, STT_MODEL, TTS_MODEL, deepgram_services

        async def inspect_configuration():
            stt, tts = deepgram_services("fixture-only")
            self.assertEqual(stt._settings.model, STT_MODEL)
            self.assertEqual(stt._settings.language, "multi")
            self.assertEqual(stt._client._client_wrapper.get_environment().production.rstrip("/"),
                             f"wss://{DEEPGRAM_REGION}")
            self.assertEqual(tts._settings.voice, TTS_MODEL)
            self.assertEqual(tts._base_url, f"wss://{DEEPGRAM_REGION}")
            self.assertIsNone(stt._connection)
            self.assertIsNone(tts._websocket)

        asyncio.run(inspect_configuration())
