import asyncio
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch


@unittest.skipUnless(find_spec("pipecat") and find_spec("numpy"), "Install requirements-voice.txt")
class VoiceProbeTests(unittest.TestCase):
    def test_natural_suite_uses_verified_paths_and_the_recorded_readback_mode(self):
        from agent.voice import calibration as probe
        from agent.v0 import incoming_context

        async def synthesize():
            hashes = set()
            for name, (text, _) in probe._aura_readbacks().items():
                for code_spoken in (False, True):
                    audio, result = await probe._synthesize(name, text, key=None, code_spoken=code_spoken)
                    self.assertGreater(audio.samples, 0)
                    self.assertEqual(result["spoken_text"], text)
                    self.assertEqual(result["scripted_model_rounds"], 1 if code_spoken else 2)
                    path = "registered_mobile" if name == "agent-card" else "fallback"
                    self.assertEqual(result["incoming_path"], path)
                    self.assertEqual(result["call_context"], incoming_context(path))
                    codes = [event["code"] for event in result["bank_results"]]
                    self.assertEqual(codes[0], "identity_verified")
                    self.assertEqual(codes[-1], "confirmation_required")
                    if path == "fallback":
                        self.assertEqual(codes[1:4], ["otp_required", "sent", "otp_verified"])
                    hashes.add(result["prompt_sha256"])
            self.assertEqual(len(hashes), 1)
        asyncio.run(synthesize())

    def test_recognized_proof_is_submitted_to_each_bank_after_carrier_extraction(self):
        from agent.voice import calibration as probe
        from battery.audio.conditions import Condition

        rows = {}
        for cond in Condition:
            for name, (text, expected) in probe._identifiers().items():
                tag = "caller-" + name
                rows[f"{tag}-{cond.value}"] = {"recognized_text":text, "recognized_value":probe._recognized_value(tag, text),
                                              "wav_sha256":name, "passed":True}
        self.assertEqual(probe._recognized_value("caller-fallback-dob", "12/04/1988"), "")
        self.assertEqual(probe._recognized_value("caller-registered-dob", "April 17th, 1993."), "1993-04-17")
        self.assertEqual(probe._recognized_value("caller-otp", "My code is maybe 123456"), "")
        self.assertTrue(all(row["passed"] for row in probe._identity_checks(rows, "fixture")))
        rows["caller-fallback-mobile-clean"]["recognized_value"] = "0000"
        rows["caller-otp-codec"]["recognized_value"] = "000000"
        outcomes = {(r["incoming_path"], r["condition"]):r for r in probe._identity_checks(rows, "fixture")}
        self.assertFalse(outcomes["fallback","clean"]["identity_result"]["ok"])
        self.assertIsNone(outcomes["fallback","clean"]["otp_result"])
        self.assertEqual(outcomes["fallback","codec"]["identity_result"]["verification_path"], "fallback")
        self.assertFalse(outcomes["fallback","codec"]["passed"])
        self.assertTrue(outcomes["registered_mobile","clean"]["passed"])

    def test_mobile_replay_reads_one_saved_wav_and_retains_one_reservation(self):
        from types import SimpleNamespace
        from pipecat.frames.frames import TranscriptionFrame
        from agent.voice import mobile_replay as probe
        from agent.voice.calibration import _write_wav
        from battery.audio.pcm import PCM
        from runner.budget import Ledger, atomic_lines, speech_cost_nusd

        word = SimpleNamespace(word="nine", punctuated_word="9", start=0., end=.2, confidence=.9, language="en")
        raw = SimpleNamespace(is_final=True, channel=SimpleNamespace(alternatives=[
            SimpleNamespace(transcript="9", words=[word])]))
        segment = probe._segment(TranscriptionFrame("9", "test", "", result=raw))
        self.assertEqual(segment["words"][0]["word"], "nine")
        with TemporaryDirectory() as td:
            out = Path(td)
            info = _write_wav(out, "agent-mobile", PCM(b"\0\0" * 24001, 24000))
            source = {"mode":"live", "check":"agent-mobile", "expected_digits":"91", **info, "stt":{
                "outcome":"caller_final", "recognized_text":"one", "stt_request_ids":["offline-example"]}}
            atomic_lines(out / "plan.jsonl", [{"mode":"live","batch":"probe","region":probe.DEEPGRAM_REGION,
                                               "stt_model":probe.STT_MODEL}])
            atomic_lines(out / "checks.jsonl", [source])
            ledger = Ledger(out / "ledger", calibration=True)
            result = {"recognized_text":"9", "segments":[segment], "stt_connection_samples":[32001]}
            with patch.object(probe, "_replay", AsyncMock(return_value=result)) as run:
                first = probe.replay_once(out, ledger, "offline-fixture")
                self.assertEqual(probe.replay_once(out, ledger, "offline-fixture"), first)
                run.assert_awaited_once()
            self.assertEqual(first["raw_word_digits"], "9")
            self.assertEqual(first["cap_seconds"], 3)
            self.assertEqual(ledger.exposure()[0]["deepgram_nusd"], speech_cost_nusd(3, 0, margin=True))
            (out / "agent-mobile.wav").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "digest"):
                probe.replay_once(out, ledger, "offline-fixture")

    def test_browser_replays_source_edge_silence_at_long_and_short_durations(self):
        from agent.voice.calibration import _playout
        from battery.audio.pcm import PCM

        def replay(leading, signal, trailing):
            data = b"\0\0" * (24 * leading) + b"\x00\x10" * (24 * signal) + b"\0\0" * (24 * trailing)
            return _playout(PCM(data, 24000))

        padded = replay(120, 1800, 120)
        self.assertIsNotNone(padded["ack"])
        for edge in ("leading_silence_ms", "trailing_silence_ms"):
            self.assertAlmostEqual(padded[edge], 120, delta=12)
        self.assertEqual(padded["source_signal_span_ms"], 1800)
        self.assertGreaterEqual(padded["ack"]["observed_tail_ms"], 120)
        self.assertEqual(padded["tolerance_ms"], 40)
        self.assertIsNotNone(replay(70, 1800, 70)["ack"])
        short = replay(36, 428, 36)
        self.assertLess(short["source_signal_span_ms"], short["declared_ms"])
        self.assertIsNotNone(short["ack"])
        self.assertIsNone(_playout(PCM(b"\0\0" * 16000, 16000))["ack"])

    def test_no_cached_rebilling_and_interrupted_steps_get_fresh_reservations(self):
        from agent.voice.calibration import ProbeJournal
        from runner.budget import Bound, Ledger

        async def check(root):
            ledger = Ledger(root / "ledger", calibration=True)
            out = root / "probe"
            out.mkdir()
            plan, bounds = {"batch":"probe"}, {"asset":Bound(caller_tts=10), "listen":Bound(deepgram=1000)}
            journal = ProbeJournal(out, plan, bounds, ledger)
            for step in bounds:
                with self.assertRaises(TimeoutError):
                    await journal.step(step, AsyncMock(side_effect=TimeoutError))
            resume = ProbeJournal(out, plan, bounds, ledger)
            operation = AsyncMock(side_effect=AssertionError)
            await resume.step("asset", operation, recover=lambda: {"caller_speech":{"key":"saved"}})
            operation.assert_not_awaited()
            observation = {"outcome":"no_endpoint", "stt_connection_samples":[160], "meter_uncertain":False}
            await resume.step("listen", AsyncMock(return_value=observation))
            await resume.step("listen", operation)
            self.assertEqual(len(resume.attempts), 3)
            self.assertTrue(resume.last["asset"]["recovered_from_cache"])
            self.assertEqual(resume.last["listen"]["attempt"], 2)
            self.assertEqual(resume.last["listen"]["meter"]["rounded_stt_seconds"], 1)
            self.assertEqual(sum(row["deepgram_nusd"] for row in ledger.exposure()), 2000)
            self.assertEqual(sum(row["caller_tts_nusd"] for row in ledger.exposure()), 10)

        with TemporaryDirectory() as td:
            asyncio.run(check(Path(td)))

    def test_recognition_requires_acoustic_onset_and_streamed_endpoint(self):
        from agent.voice import calibration as probe
        from agent.voice.core import VoiceEvent
        from battery.audio.pcm import PCM

        async def analyze(onset, endpoint_ms):
            queue = asyncio.Queue()
            if onset:
                queue.put_nowait(VoiceEvent("speech_started", 320))
            queue.put_nowait(VoiceEvent("speech_ended", endpoint_ms - 700))
            queue.put_nowait(VoiceEvent("caller_final", endpoint_ms + 35, text="Yes.", model_version="test"))
            voice = Mock(events=queue)
            voice.elapsed.side_effect = [0, 1500]
            stt = Mock(fake=False, samples_per_connection={}, uncertain=False)
            with patch.object(probe, "_feed", new_callable=AsyncMock) as feed:
                waveform = PCM(b"\0\0" * 8000, 16000)
                result = await probe._listen(voice, stt, waveform, "yes")
                feed.assert_awaited_once_with(voice, waveform, live=True, pace=True)
                return result

        self.assertTrue(asyncio.run(analyze(True, 1300))["onset_and_endpoint"])
        self.assertFalse(asyncio.run(analyze(False, 1300))["onset_and_endpoint"])
        self.assertFalse(asyncio.run(analyze(True, 2500))["onset_and_endpoint"])
