import asyncio
from contextlib import asynccontextmanager
from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock


def primary_frame(connection, start, end, word="12/04/1988"):
    from agent.voice.dob_recovery import DOB_SOURCE

    recognized = SimpleNamespace(word=word, start=start, end=end)
    result = SimpleNamespace(channel=SimpleNamespace(alternatives=[SimpleNamespace(words=[recognized])]))
    return SimpleNamespace(metadata={DOB_SOURCE: connection}, result=result)


class _Socket:
    def __init__(self, request_id, results=()):
        self._websocket = SimpleNamespace(response_headers={"dg-request-id": request_id}, transport=Mock())
        self.results = results
        self.send_media = AsyncMock()
        self.send_close_stream = AsyncMock()

    async def __aiter__(self):
        for result in self.results:
            yield result


def lexical_result(text):
    from deepgram.listen.v1.types import ListenV1Results

    words = [{"word": word, "start": i * .25, "end": (i + 1) * .25} for i, word in enumerate(text.split())]
    channel = {"alternatives": [{"transcript": text, "words": words}]}
    return ListenV1Results.model_construct(is_final=True, channel=channel)


@unittest.skipUnless(find_spec("deepgram") and find_spec("pipecat"), "requires native speech dependencies")
class DOBRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_captures_complete_ab_tokens_and_only_requested_pcm(self):
        from agent.voice.dob_recovery import DOBRecovery, PREFIX, RATE, SHOULDER, TAIL

        primary = _Socket("primary")
        opening = b"\x01\0" * (8 * RATE)
        closing = b"\x02\0" * (8 * RATE)
        submitted = {primary: 16 * RATE}
        connections = []

        @asynccontextmanager
        async def connect(**options):
            socket = _Socket(f"secondary-{len(connections)}", [lexical_result("December fourth nineteen eighty eight")])
            connections.append((socket, options))
            yield socket

        replay = DOBRecovery(connect, submitted, 23)
        replay.capture(primary, 0, opening)
        replay.capture(primary, 8 * RATE, closing)
        for index, (start, end, sample) in enumerate(((1.8399999, 4.16, b"\x01\0"),
                                                     (12.725, 14.245001, b"\x02\0"))):
            frame = primary_frame(primary, start, end)
            result = await replay.recover(frame, start, end)
            self.assertEqual(result["outcome"], "recognized")
            self.assertEqual((result["primary_request_id"], result["secondary_request_id"]), ("primary", f"secondary-{index}"))
            self.assertEqual(result["segments"][0]["words"][0]["word"], "December")
            self.assertEqual(result["secondary_prefix_seconds"], .25)
            self.assertEqual(result["window_start_seconds"], (round(start * RATE) - SHOULDER) / RATE)
            body = round(end * RATE) - round(start * RATE) + 2 * SHOULDER
            socket, options = connections[index]
            socket.send_media.assert_awaited_once_with(bytes(2 * PREFIX) + sample * body + bytes(2 * TAIL))
            socket.send_close_stream.assert_awaited_once()
            self.assertEqual(options, {"model":"nova-3", "language":"multi", "encoding":"linear16",
                                       "sample_rate":"16000", "channels":"1", "multichannel":"false",
                                       "smart_format":"false", "numerals":"false", "punctuate":"true",
                                       "endpointing":"false", "interim_results":"false"})
            self.assertEqual(result["submitted_samples"], body + PREFIX + TAIL)
            if not index:
                self.assertEqual((await replay.recover(frame, start, end))["outcome"], "duplicate_span")
        self.assertEqual((await replay.recover(primary_frame(primary, 4, 5), 4, 5))["outcome"], "attempt_limit")
        self.assertEqual(len(submitted), 3)
        self.assertFalse(replay.held_seconds)

    async def test_skips_unbound_overlong_and_non_date_tokens_without_dialing(self):
        from agent.voice.dob_recovery import CACHE_SAMPLES, DOBRecovery, RATE

        primary = _Socket("primary")
        connect = Mock()
        replay = DOBRecovery(connect, {primary:CACHE_SAMPLES + RATE}, 60)
        replay.capture(primary, 0, bytes(2 * (CACHE_SAMPLES + RATE)))
        for start, end, word, outcome in ((0, .9, "12/04/1988", "window_unavailable"),
                (2, 5.5, "12/04/1988", "window_unavailable"), (2, 3, "0999000112017011", "invalid_word_span"),
                (2, 3, "04/04/1988", "invalid_word_span"), (2, 3, "21/01/1988", "invalid_word_span")):
            result = await replay.recover(primary_frame(primary, start, end, word), start, end)
            self.assertEqual(result["outcome"], outcome)
        replay.capture(_Socket("new-primary"), 0, bytes(2 * RATE))
        result = await replay.recover(primary_frame(primary, 2, 3), 2, 3)
        self.assertEqual(result["outcome"], "window_unavailable")
        connect.assert_not_called()

    async def test_recovers_call_4_2880ms_date_span_within_submission_window(self):
        from agent.voice.dob_recovery import DOBRecovery, PREFIX, RATE, SHOULDER, TAIL

        primary = _Socket("primary")
        submitted = {primary: 8 * RATE}

        @asynccontextmanager
        async def connect(**_options):
            yield _Socket("secondary-call4", [lexical_result("twelfth of January nineteen seventy six")])

        replay = DOBRecovery(connect, submitted, 20)
        replay.capture(primary, 0, b"\x03\0" * (8 * RATE))
        start, end = 4.345, 7.225  # 2.88 s span from sizing call 4 (4.13 s with shoulders+prefix+tail).
        result = await replay.recover(primary_frame(primary, start, end, "01/12/1976"), start, end)
        self.assertEqual(result["outcome"], "recognized")
        expected_body = round(end * RATE) - round(start * RATE) + 2 * SHOULDER
        self.assertEqual(result["submitted_samples"], expected_body + PREFIX + TAIL)
        self.assertEqual(result["rounded_seconds"], 5)

    async def test_same_primary_cap_holds_through_secondary_handshake_and_receipts(self):
        from agent.voice.providers import deepgram_services, speech_units
        from runner.budget import Caps

        stt, tts = deepgram_services("provider-fixture", Caps(audio_seconds=5), enable_dob_recovery=True)
        primary, secondary = _Socket("primary"), _Socket("secondary", [lexical_result("December fourth")])
        stt._connection = primary
        self.assertEqual([item async for item in stt.run_stt(bytes(64000))], [None])
        waiting, release = asyncio.Event(), asyncio.Event()
        sending, sent = asyncio.Event(), asyncio.Event()
        tts.connected_once = True

        async def send(_pcm):
            sending.set()
            await sent.wait()

        secondary.send_media.side_effect = send

        @asynccontextmanager
        async def connect(**_):
            waiting.set()
            await release.wait()
            yield secondary

        stt._dob_recovery.connect = connect
        task = asyncio.create_task(stt.recover_dob(primary_frame(primary, .6, 1.5), .6, 1.5))
        await asyncio.wait_for(waiting.wait(), 2)
        error, = [item async for item in stt.run_stt(bytes(4000))]
        self.assertEqual(error.error, "cap:audio_seconds")
        primary.send_media.assert_awaited_once()
        self.assertFalse(speech_units(stt, tts, complete=True)["complete"])
        release.set()
        await asyncio.wait_for(sending.wait(), 2)
        self.assertFalse(speech_units(stt, tts, complete=True)["complete"])
        sent.set()
        replay = await task
        self.assertEqual(replay["outcome"], "recognized")
        self.assertEqual(replay["rounded_seconds"], 3)
        units = speech_units(stt, tts, complete=True)
        self.assertTrue(units["complete"])
        self.assertEqual(units["rounded_seconds"], 5)
        self.assertEqual(units["samples_per_connection"], [32000, replay["submitted_samples"]])
        self.assertEqual(units["dob_recovery_submissions"][0]["secondary_request_id"], "secondary")
        self.assertFalse(hasattr(deepgram_services("provider-fixture")[0], "recover_dob"))

    async def test_timeout_accounts_for_uncertain_send_and_aborts_secondary_socket(self):
        from agent.voice.dob_recovery import DOBRecovery, RATE

        primary, secondary = _Socket("primary"), _Socket("secondary")
        forever = asyncio.Event()

        async def blocked_send(_):
            await forever.wait()

        secondary.send_media.side_effect = blocked_send

        @asynccontextmanager
        async def connect(**_):
            yield secondary

        submitted = {primary:2 * RATE}
        recovery = DOBRecovery(connect, submitted, 5, timeout=.02)
        recovery.capture(primary, 0, bytes(4 * RATE))
        result = await recovery.recover(primary_frame(primary, .6, 1.5), .6, 1.5)
        self.assertEqual(result["outcome"], "timeout")
        self.assertEqual(result["segments"], [])
        self.assertGreater(result["submitted_samples"], 0)
        self.assertEqual(list(submitted.values())[-1], result["submitted_samples"])
        self.assertTrue(recovery.uncertain)
        self.assertEqual(recovery.held_seconds, 0)
        self.assertFalse(recovery.meter_complete)
        secondary._websocket.transport.abort.assert_called_once()

    async def test_local_dob_unresolved_falls_back_to_remote_recovery(self):
        from agent import ModelReply, ScriptedModel
        from agent.v1 import Agent as V1Agent
        from agent.voice.core import VoicePipeline
        from agent.voice.dob_words import DOBToken
        from agent.voice.providers import FakeSTT, FakeTTS
        from bank import Bank

        class LocalFallbackSTT(FakeSTT):
            def __init__(self, local_result, remote_result):
                super().__init__()
                self.recover_dob_locally = AsyncMock(return_value=local_result)
                self.recover_dob = AsyncMock(return_value=remote_result)

        remote_ok = {
            "outcome": "recognized",
            "window_start_seconds": 0.75,
            "secondary_prefix_seconds": 0.25,
            "segments": [{"display": "ninth May nineteen ninety seven", "words": [
                {"word": "ninth", "start": 0.6, "end": 0.8},
                {"word": "May", "start": 0.8, "end": 1.0},
                {"word": "nineteen", "start": 1.0, "end": 1.2},
                {"word": "ninety", "start": 1.2, "end": 1.4},
                {"word": "seven", "start": 1.4, "end": 1.6},
            ]}],
        }
        # Case 1: Local recognizer returns noisy garbage -> automatically falls back to remote Nova-3.
        bank = Bank()
        try:
            stt = LocalFallbackSTT({"outcome": "recognized", "window_start_seconds": 0.75, "window_end_seconds": 3.0, "secondary_prefix_seconds": 0.25,
                                    "segments": [{"words": [{"word": "but", "start": 0.6, "end": 0.8}, {"word": "who", "start": 0.8, "end": 1.0}]}]}, remote_ok)
            agent = V1Agent(ScriptedModel([ModelReply("Thanks.")]), bank)
            pipe = VoicePipeline(agent, stt, FakeTTS())
            pipe._guard.current = 1
            pipe._conversation._respond = AsyncMock()
            cand = DOBToken(primary_frame("p", 1.0, 2.5, "05/09/1997"), "05/09/1997", 1.0, 2.5)
            await pipe._conversation._recover_then_respond(1, "My birthday is 05/09/1997.", 1, (1,), "v", cand)
            stt.recover_dob_locally.assert_awaited_once()
            stt.recover_dob.assert_awaited_once()
            self.assertEqual(pipe.dob_diagnostics[-1]["outcome"], "grounded_month")
            self.assertEqual(pipe.dob_diagnostics[-1]["delivered_text"], "My birthday is 9 May 1997.")
            self.assertIn("local_secondary", pipe.dob_diagnostics[-1])
        finally:
            bank.close()

        # Case 2: Local recognizer succeeds -> remote secondary is never called.
        bank2 = Bank()
        try:
            local_ok = {
                "outcome": "recognized",
                "window_start_seconds": 0.75,
                "window_end_seconds": 3.0,
                "secondary_prefix_seconds": 0.25,
                "segments": [{"alternatives": [{"words": [
                    {"word": "ninth", "start": 0.6, "end": 0.8},
                    {"word": "May", "start": 0.8, "end": 1.0},
                    {"word": "nineteen", "start": 1.0, "end": 1.2},
                    {"word": "ninety", "start": 1.2, "end": 1.4},
                    {"word": "seven", "start": 1.4, "end": 1.6},
                ], "confidence": 0.9}], "words": [
                    {"word": "ninth", "start": 0.6, "end": 0.8},
                    {"word": "May", "start": 0.8, "end": 1.0},
                    {"word": "nineteen", "start": 1.0, "end": 1.2},
                    {"word": "ninety", "start": 1.2, "end": 1.4},
                    {"word": "seven", "start": 1.4, "end": 1.6},
                ]}],
            }
            stt2 = LocalFallbackSTT(local_ok, remote_ok)
            agent2 = V1Agent(ScriptedModel([ModelReply("Thanks.")]), bank2)
            pipe2 = VoicePipeline(agent2, stt2, FakeTTS())
            pipe2._guard.current = 1
            pipe2._conversation._respond = AsyncMock()
            cand2 = DOBToken(primary_frame("p", 1.0, 2.5, "05/09/1997"), "05/09/1997", 1.0, 2.5)
            await pipe2._conversation._recover_then_respond(1, "My birthday is 05/09/1997.", 1, (1,), "v", cand2)
            stt2.recover_dob_locally.assert_awaited_once()
            stt2.recover_dob.assert_not_awaited()
            self.assertEqual(pipe2.dob_diagnostics[-1]["outcome"], "grounded_month")
            self.assertEqual(pipe2.dob_diagnostics[-1]["delivered_text"], "My birthday is 9 May 1997.")
        finally:
            bank2.close()
