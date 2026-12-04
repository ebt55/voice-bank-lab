from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(find_spec("pipecat"), "Install requirements-voice.txt")
class WarmReplayTests(unittest.TestCase):
    def test_replays_only_misses_and_controls_under_shared_plan(self):
        from agent.voice import warm_replay
        from agent.voice.calibration import _rows, _write_wav
        from battery.audio.pcm import PCM
        from runner.budget import Ledger, atomic_lines, speech_cost_nusd

        with TemporaryDirectory() as td:
            root = Path(td)
            probe = root / "probe"
            probe.mkdir()
            original = PCM(b"\x01\x02" * 8000, 16000)
            cases = [("i confirm", "noise", "no_endpoint"), ("confirm", "codec", "caller_final"),
                     ("yes i confirm", "clean", "caller_final"), ("yes", "clean", "no_endpoint")]
            rows = []
            for i, (text, condition, outcome) in enumerate(cases):
                name = f"affirmative-{i}"
                wav = _write_wav(probe, f"{name}-{condition}", original)
                rows.append({"mode":"live", "check":name, "condition":condition, **wav, "expected_text":text,
                             "expected_digits":None, "outcome":outcome, "recognized_text":text,
                             "stt_request_ids":[f"test-{i}"], "passed":outcome == "caller_final"})
            atomic_lines(probe / "checks.jsonl", rows)
            atomic_lines(probe / "plan.jsonl", [{"mode":"live", "batch":"original", "count":4, "rules_sha256":"hash",
                                                 "region":warm_replay.DEEPGRAM_REGION, "stt_model":"nova-3"}])
            ledger = Ledger(root / "ledger", calibration=True)
            first_result = {"outcome":"caller_final", "onset_and_endpoint":True, "recognized_text":"Yes.",
                            "stt_connection_samples":[40000], "meter_uncertain":False}
            with patch.object(warm_replay, "_recognize", AsyncMock(side_effect=[first_result, TimeoutError])) as stt:
                with self.assertRaises(TimeoutError):
                    warm_replay.run(probe, ledger, "fixture")
                self.assertEqual([c.args[1] for c in stt.await_args_list], ["yes", "yes i confirm"])
                for call in stt.await_args_list:
                    self.assertEqual(call.args[0].data, bytes(32000) + original.data)
                    self.assertEqual(call.kwargs["audio_seconds"], 3)
            with patch.object(warm_replay, "_recognize", AsyncMock(return_value=first_result)) as stt:
                result = warm_replay.run(probe, ledger, "fixture", resume=True)
                self.assertEqual([c.args[1] for c in stt.await_args_list], ["yes i confirm", "i confirm"])
            self.assertEqual(result["count"], 3)
            attempts = _rows(Path(result["out"]) / "attempts.jsonl")
            self.assertEqual(len(attempts), 4)
            self.assertEqual(ledger.exposure()[0]["deepgram_nusd"], 4 * speech_cost_nusd(3, 0, margin=True))
            seen = _rows(Path(result["out"]) / "checks.jsonl")
            self.assertEqual(seen[0]["source_wav_sha256"], rows[-1]["wav_sha256"])
            self.assertEqual(seen[0]["submitted_pcm_sha256"], sha256(bytes(32000) + original.data + bytes(32000)).hexdigest())
            self.assertEqual(_rows(probe / "checks.jsonl"), rows)
