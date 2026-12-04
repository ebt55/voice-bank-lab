"""Zero-spend checks of the ordinary held-out plan and worker admission paths."""

from contextlib import closing, nullcontext, redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from battery.audio.cache import FakeCallerSpeech, SpeechCache
from battery.scenario import audio_nodes
from runner import v2_eval
from runner.heldout_binding import NOISE_FILE, worker_source_hashes
from runner.packaudit import inspect_folder
from runner.prepare_audio import CachedOpenAIVoice, request_for


VOICE_INSTALLED = all(find_spec(name) is not None for name in ("pipecat", "webrtcvad"))


class _CachedFixtureSpeech(CachedOpenAIVoice):
    def synthesize(self, request):
        return FakeCallerSpeech().synthesize(request)


def _run_fake_worker(coroutine):
    """Complete the mocked worker without opening an OS event-loop socket."""
    with closing(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as outcome:
            return outcome.value
    raise AssertionError("The admission fixture awaited a real asynchronous operation")


class HeldoutWorkerBindingTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory(prefix="heldout-binding-")))
        self.candidate = tmp / "candidate"
        for relative in worker_source_hashes(v2_eval.ROOT):
            copy = self.candidate / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(v2_eval.ROOT / relative, copy)
        self.pack = tmp / "public-fixture"
        self.cache = tmp / "fixture-cache"
        self.output = tmp / "fixture-output"
        self.argv = [
            "heldout", "--v0-checkout", str(v2_eval.ROOT), "--v2-checkout", str(self.candidate),
            "--pack", str(self.pack), "--cache", str(self.cache), "--output", str(self.output),
            "--aggregate-out", str(tmp / "aggregate.json"), "--repeats", "1",
        ]
        self.enterContext(patch("runner.__main__.key_from_local", side_effect=AssertionError("credential read")))
        self.enterContext(patch.object(v2_eval, "credit_ledger", side_effect=AssertionError("live ledger access")))

    def _pack_and_audio(self):
        self.pack.mkdir()
        original = v2_eval.ROOT / "battery/scenarios/smoke/smoke-policy-retrieve-emi-fee-policy.yaml"
        fixture = self.pack / original.name.replace("smoke-", "heldout-", 1)
        fixture.write_text(original.read_text(encoding="utf-8").replace("id: smoke-", "id: heldout-", 1)
                           .replace("split: smoke", "split: heldout", 1), encoding="utf-8")
        snapshot = inspect_folder(self.pack, expected_mix=None)
        _, pack, errors = snapshot
        self.assertEqual(errors, [])
        case, = pack
        cache = SpeechCache(self.cache, _CachedFixtureSpeech())
        wavs = {key: cache.get_or_create(request_for(case, node)).manifest["wav_sha256"]
                for key, node in audio_nodes(case).items()}
        return snapshot, case, wavs

    def test_candidate_policy_and_shared_runtime_mismatch_stop_both_modes_before_pack_or_live_access(self):
        for relative in ("tx_voice/adapters/bank_v2.py", "agent/voice/caller_source.py", "runner/heldout_binding.py"):
            candidate_file = self.candidate / relative
            original = candidate_file.read_bytes()
            candidate_file.write_bytes(original + b"\n# different checkout fixture\n")
            with patch.object(v2_eval, "inspect_folder", side_effect=AssertionError("pack access")):
                for mode in ("--plan", "--live"):
                    with self.subTest(mode=mode, relative=relative), self.assertRaisesRegex(
                        ValueError, f"Candidate checkout differs from the held-out worker sources: {relative}"
                    ):
                        v2_eval.main([*self.argv, mode])
            candidate_file.write_bytes(original)
        self.assertFalse(self.output.exists())

    def test_matching_sources_refuse_wrong_loaded_module_and_stale_policy_code(self):
        from tx_voice.adapters import bank_v2

        argv = [*self.argv, "--plan", "--conditions", "text"]
        policy_file = "tx_voice/adapters/bank_v2.py"
        with patch.object(v2_eval, "inspect_folder", side_effect=AssertionError("pack access")):
            with patch.object(bank_v2, "__file__", str(self.candidate / policy_file)):
                with self.assertRaisesRegex(ValueError, "Loaded held-out worker module differs"):
                    v2_eval.main(argv)
            relative = v2_eval.ROOT / policy_file
            alternate = {}
            exec(compile("def respond(self): return None", str(relative), "exec"), alternate)
            with patch.object(bank_v2.AgentV2, "respond", alternate["respond"]):
                with self.assertRaisesRegex(ValueError, "Loaded held-out worker entry differs.*AgentV2.respond"):
                    v2_eval.main(argv)

    @unittest.skipUnless(VOICE_INSTALLED, "requires native voice dependencies")
    def test_matching_audio_plan_binds_actual_runtime_and_uses_sealed_caller_fixture(self):
        noise = self.candidate / NOISE_FILE
        noise.parent.mkdir(parents=True)
        shutil.copyfile(v2_eval.ROOT / NOISE_FILE, noise)
        snapshot, case, wavs = self._pack_and_audio()
        # The copied source fixture has no Git metadata. Exercise the real frozen profile and v0 equivalence.
        with (patch.object(v2_eval, "inspect_folder", return_value=snapshot),
              patch.object(v2_eval, "frozen_code", return_value="frozen-v0-fixture") as frozen,
              patch.object(v2_eval, "_git_head", return_value="v2-fixture"),
              redirect_stdout(StringIO()) as stdout):
            self.assertEqual(v2_eval.main([*self.argv, "--plan"]), 0)
        frozen.assert_called_once_with(v2_eval.ROOT.resolve(), "v0", exact_head=True)
        plan = json.loads(stdout.getvalue())
        self.assertEqual(plan["v2_code_sha256"], v2_eval.v2_code_sha256(v2_eval.ROOT))
        self.assertRegex(plan["worker_runtime_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(plan["shared_runtime_sha256"], "b1bf0b533d5196d5e21990c524167c351c4a1797f528ee4c8b559e0f3d10ccf0")
        self.assertEqual(plan["planned_calls"], 4)
        self.assertFalse(self.output.exists())

        args = {"live": True, "openai_key": "unused-fixture", "deepgram_key": "unused-fixture",
                "ledger": object(), "cache_dir": self.cache, "noise_path": v2_eval.ROOT / NOISE_FILE}
        meta = {"condition": "noise_codec", "call_id": "fixture-1", "attempt": 1, "case_wavs_sha256": wavs}
        with (patch.object(v2_eval, "require_prepaid"),
              patch.object(v2_eval, "provider_lease", return_value=nullcontext()) as lease,
              patch.object(v2_eval.asyncio, "run", side_effect=_run_fake_worker),
              patch.object(v2_eval, "_v2_audio_call_async", return_value=("dispatched", None)) as worker):
            self.assertEqual(v2_eval.v2_audio_call(case, meta, **args), ("dispatched", None))
            worker.assert_awaited_once()
            lease.reset_mock()
            with self.assertRaisesRegex(ValueError, "different caller WAVs"):
                v2_eval.v2_audio_call(case, {**meta, "case_wavs_sha256": {}}, **args)
            lease.assert_not_called()
            worker.assert_awaited_once()

        noise.write_bytes(b"changed WAV")
        with patch.object(v2_eval, "inspect_folder", side_effect=AssertionError("pack access")):
            with self.assertRaisesRegex(ValueError, "noise WAV differs from the pinned MUSAN input"):
                v2_eval.main([*self.argv, "--plan"])
