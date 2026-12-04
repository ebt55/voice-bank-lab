"""Exercise the prepaid dispatch boundary with public caller fixtures and local provider doubles."""

from contextlib import closing, nullcontext
from dataclasses import asdict
from hashlib import sha256
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent.model import openai_model
from agent.v0 import Agent as AgentV0
from battery.audio.cache import FakeCallerSpeech, SpeechCache
from battery.scenario import audio_nodes, load_scenario
from fresh_study import custody, enrollment, funding, waves
from runner import v2_eval
from runner.budget import Ledger
from runner.heldout_binding import NOISE_FILE
from runner.journal import atomic_lines
from runner.prepare_audio import CachedOpenAIVoice, request_for
from tools.live_receipt_funding import plan_sha256
from tx_voice.adapters.bank_v2 import AgentV2
from tx_voice.bank_guard import TxVoiceBank


VOICE_READY = all(find_spec(name) is not None for name in ("pipecat", "webrtcvad")) and (waves.ROOT / NOISE_FILE).is_file()
RUNTIME = {"cap_proposal_sha256": custody.CAP_PROPOSAL_SHA256, "controller_sha256": "3" * 64,
           "worker_runtime_sha256": "4" * 64, "worker_enrollment_sha256": "5" * 64}


def _snapshot(template):
    kinds = [kind for kind, count in custody.PACK_COUNTS.items() for _ in range(count)]
    first = custody.SCHEDULE[0][2] - 1
    policy = kinds.index(template["type"])
    kinds[first], kinds[policy] = kinds[policy], kinds[first]
    packs = tuple(tuple({**template, "id": f"dispatch-fixture-{pack}-{ordinal}", "type": kind, "split": "heldout"}
                        for ordinal, kind in enumerate(kinds)) for pack in range(4))
    requests = custody.caller_requests(packs)
    assets = tuple((key, len(req.identity(CachedOpenAIVoice())["input"])) for key, req in requests.items())
    return custody.PackSnapshot(packs, tuple(plan_sha256(pack) for pack in packs), ((60, 1, 0),) * 4, assets)


def _receipt(snapshot, purpose, audio_sha, wavs=()):
    slots, _, study = custody._study(snapshot, RUNTIME)
    validation = "6" * 64
    seal = custody._seal_digest(study, purpose, audio_sha, validation, wavs)
    restart = custody._restart_digest(seal, custody._wave_digests(slots))
    return custody.CustodyReceipt(purpose, study, seal, restart, audio_sha, validation, **RUNTIME,
                                  pack_sha256=snapshot.pack_sha256, controls=snapshot.controls,
                                  caller_assets=snapshot.caller_assets, caller_wav_sha256=wavs, slots=slots)


def _run_without_sockets(coroutine):
    # All awaited operations in this boundary probe are local doubles.
    with closing(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as result:
            return result.value
    raise AssertionError("The dispatch probe attempted asynchronous I/O")


@unittest.skipUnless(VOICE_READY, "requires the installed voice worker and pinned MUSAN fixture")
class FreshDispatchContractTest(unittest.TestCase):
    def setUp(self):
        from agent.voice import battery, providers

        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="fresh-dispatch-contract-"))).resolve()
        self.operator = self.directory / "operator"
        ledger = Ledger(self.operator / "results")
        atomic_lines(ledger.directory / "local/limits.json", [{"credit_only": True, "openai_cap": 72, "dg_source_cap": 190}])
        self.enterContext(patch.object(funding, "CANONICAL_ROOT", self.operator))
        self.enterContext(patch.object(funding.billing, "observe_balance", return_value={
            "total_usd": "100", "precision_usd": "0.01", "utc": "2026-12-04T00:00:00+00:00",
            "project_fingerprint": "disposable-project"}))
        self.enterContext(patch.object(custody, "_runtime", return_value=RUNTIME))
        self.enterContext(patch.object(v2_eval.asyncio, "run", side_effect=_run_without_sockets))
        self.enterContext(patch.object(v2_eval.asyncio, "timeout", return_value=nullcontext()))
        self.speech = self.enterContext(patch.object(providers, "deepgram_services"))
        self.model = self.enterContext(patch("runner.paired_profile.openai_model"))

        template = load_scenario(waves.ROOT / "battery/scenarios/dev/dev-policy-policy-then-balance.yaml")
        self.snapshot = _snapshot(template)
        self.cache = self.directory / "final-cache"
        gate = funding.open_funding(_receipt(self.snapshot, "caller_synthesis", "7" * 64))
        gate.reserve_caller_assets()
        provider = CachedOpenAIVoice()
        cache = SpeechCache(self.cache, provider)
        for number, (key, req) in enumerate(custody.caller_requests(self.snapshot.packs).items(), 1):
            wav, _ = FakeCallerSpeech().synthesize(req.identity(provider))
            with gate.claim_caller_asset(key) as grant:
                receipt = {"request_id": f"disposable-asset-{number}", "reservation_ticket": f"tts-{number:032x}",
                           "returned_model": "tts-1", "fresh_study_ticket": grant.ticket}
                gate.record_caller_wav(grant, sha256(wav).hexdigest(), receipt)
                with patch.object(provider, "synthesize", return_value=(wav, receipt)):
                    asset = cache.get_or_create(req)
            gate.settle_caller_asset(asset)

        audio = custody.inspect_audio(self.snapshot, self.cache, "conversations")
        final = _receipt(self.snapshot, "conversations", audio.sha256, audio.caller_wav_sha256)
        receipt_path = self.directory / "receipt.json"
        atomic_lines(receipt_path, [{"schema": custody.SCHEMA, **asdict(final), "receipt_sha256": final.receipt_sha256}])
        args = SimpleNamespace(packs=[self.directory / f"pack-{i}" for i in range(4)], cache=self.cache,
                               out=self.directory / "attempts", receipt=receipt_path, operator_root=self.operator,
                               expect_receipt=final.receipt_sha256)
        with patch.object(custody, "inspect_packs", return_value=self.snapshot):
            self.receipt, _, self.audio, _, self.out, self.fund = waves._load(args)
        self.wave = self.fund.reserve_wave(1)
        self.slots = self.receipt.wave(self.wave.first_slot, 4)
        first = self.slots[0]
        self.case = self.snapshot.packs[first.pack - 1][first.scenario - 1]
        self.feed = self.enterContext(patch.object(battery, "_feed", side_effect=self._receive_pcm))

    @staticmethod
    async def _receive_pcm(voice, waveform, *, live, pace, source_occurrence):
        if not live or not pace:
            raise AssertionError("The funded worker lost its live PCM timing contract")
        voice.received[source_occurrence] = waveform.digest

    def _open_model(self, **options):
        return openai_model(**options, transport=self._model_http)

    def _model_http(self, request, *, timeout):
        self.assertTrue(request.full_url.endswith("/responses"))
        payload = json.loads(request.data)
        self.assertEqual(payload["reasoning"], {"effort": "none"})
        self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})
        self.assertIs(payload["store"], False)
        self.request_count += 1
        response = {"id": f"resp_fixture_{self.request_count}", "model": payload["model"], "status": "completed",
                    "usage": {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105,
                              "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
                    "output": [{"type": "message", "role": "assistant", "content": [
                        {"type": "output_text", "text": "I can explain the verification policy."}]}]}
        stream = BytesIO(("data: " + json.dumps({"type": "response.completed", "response": response}) + "\n\n").encode())
        stream.headers = {"x-request-id": f"disposable-model-{self.request_count}"}
        return stream

    def test_quartet_carries_one_sealed_asset_set_through_both_arms_and_conditions(self):
        from agent.voice import battery
        from agent.voice.core import VoiceEvent

        voices = []

        async def simulate_turn(dialogue):
            start = dialogue.scenario["start"]
            await dialogue._feed_node(start)
            text = dialogue.scenario["nodes"][start]["say"]
            with dialogue.bank.bind_voice_caller(input_turn_id=1, source_occurrence=1):
                answer = dialogue.voice.agent.respond(text)
            dialogue.voice.agent.mark_played(answer, completed=True)
            dialogue.voice.caller_finals.append(VoiceEvent("caller_final", 0, text=text, input_turn_id=1, source_occurrence=1))
            for node in (node for node in dialogue.sources if node != start):
                await dialogue._feed_node(node)
            dialogue.termination = "missing_transcript"

        def voice_probe(version, agent, _stt, _tts, *, live):
            self.assertIs(type(agent), {"v0": AgentV0, "v2": AgentV2}[version])
            self.assertIs(type(agent.bank), {"v0": battery._DirectBank, "v2": TxVoiceBank}[version])
            self.assertTrue(live)
            voice = SimpleNamespace(agent=agent, start=self._noop, close=self._noop, caller_finals=[],
                                    elapsed=lambda: 0, cap_reason=None, usage={}, received={})
            voices.append(voice)
            return voice

        self.request_count = 0
        self.model.side_effect = self._open_model
        self.speech.side_effect = lambda *_args, **_options: (
            SimpleNamespace(samples_per_connection={}, uncertain=False, source_segments=[]),
            SimpleNamespace(submitted_characters=0, uncertain=False, connected_once=False))
        def keys():
            return "fixture-openai", "fixture-deepgram"

        with patch.object(v2_eval, "_build_voice_pipeline", side_effect=voice_probe), patch.object(battery._DirectCall, "run", simulate_turn):
            rows = [waves.paid_attempt(self.fund, self.wave, slot, self.case, self.receipt, self.audio, self.cache,
                                       self.out, 1, keys) for slot in self.slots]
        self.assertEqual(self.model.call_count, 4)
        self.assertEqual(self.speech.call_count, 4)
        self.assertTrue(all(call.kwargs == {"track_input_sources": True, "enable_dob_recovery": True,
                                            "capture_source_evidence": True} for call in self.speech.call_args_list))
        self.assertGreaterEqual(self.request_count, 4)
        self.assertTrue(all(row["provider_receipts"] for row in rows))
        conditions = {}
        self.assertEqual({(row["agent_version"], row["condition"]) for row in rows},
                         {(arm, condition) for arm in ("v0", "v2") for condition in ("clean", "noise_codec")})
        for slot, row, voice in zip(self.slots, rows, voices, strict=True):
            self.assertEqual(self.fund.call_status(self.wave, slot.slot), "recorded")
            self.assertEqual(row["caps"], asdict(self.fund._caps[self.case["type"]]))
            self.assertEqual(row["llm_nusd"], 12_500 * len(row["provider_receipts"]))
            sources = {asset["node"]: asset for asset in row["audio_sources"]}
            self.assertEqual({node: source["source_wav_sha256"] for node, source in sources.items()}, self.audio.wavs[self.case["id"]])
            for identifier, node in audio_nodes(self.case).items():
                identity = request_for(self.case, node).identity(CachedOpenAIVoice())
                self.assertEqual(sources[identifier]["speech_request"], identity)
                self.assertEqual(sources[identifier]["cache_key"], custody._cache_key(identity))
            self.assertEqual(voice.received, {src["source_occurrence"]: src["transport_pcm_sha256"] for src in sources.values()})
            wet = {node: asset["transport_pcm_sha256"] for node, asset in sources.items()}
            self.assertEqual(conditions.setdefault(slot.condition, wet), wet)
        self.assertEqual(set(conditions), {"clean", "noise_codec"})
        self.assertTrue(all(digest != conditions["noise_codec"][node] for node, digest in conditions["clean"].items()))

    @staticmethod
    async def _noop():
        pass

    def test_changed_node_digest_cap_or_luna_profile_cannot_construct_providers(self):
        slot = self.slots[0]
        grant = self.fund._grant(self.wave, slot.slot, 1)
        hashes = self.audio.wavs[self.case["id"]]
        meta = {**grant.metadata, "case_wavs_sha256": hashes}
        altered = {**hashes, self.case["start"]: "0" * 64}
        caps = {**meta["caps"], "agent_chars": meta["caps"]["agent_chars"] + 1}
        for updates, reason in (({"case_wavs_sha256": altered}, "different caller WAVs"),
                                ({"caps": caps}, "matching live reservation"),
                                ({"store": True}, "pinned uncached Luna Responses profile")):
            with self.subTest(field=next(iter(updates))), self.assertRaisesRegex(ValueError, reason):
                v2_eval.v2_audio_call(self.case, {**meta, **updates}, live=True, ledger=grant.ledger_path,
                                      openai_key="fixture-openai", deepgram_key="fixture-deepgram", cache_dir=self.cache)
        self.model.assert_not_called()
        self.speech.assert_not_called()
        self.feed.assert_not_called()


class FreshEnrollmentContractTest(unittest.TestCase):
    def test_changed_enrollment_cannot_be_rehashed_locally(self):
        with TemporaryDirectory(prefix="fresh-enrollment-fixture-") as folder:
            root = Path(folder)
            document = json.loads((enrollment.ROOT / enrollment.ENROLLMENT).read_bytes())
            document.pop("enrollment_sha256")
            document["model_id"] = "disposable-mismatch"
            atomic_lines(root / enrollment.ENROLLMENT, [{**document, "enrollment_sha256": plan_sha256(document)}])
            with patch.object(enrollment, "bind_heldout_worker") as bind:
                with self.assertRaisesRegex(ValueError, "qualified voice-worker enrollment changed"):
                    enrollment.verify_worker(root)
            bind.assert_not_called()

    @unittest.skipUnless(VOICE_READY, "requires the installed voice worker and pinned MUSAN fixture")
    def test_enrollment_refuses_a_different_loaded_audio_entry(self):
        with patch.object(v2_eval, "v2_audio_call", lambda *_args, **_kwargs: None):
            with self.assertRaisesRegex(ValueError, "entry differs.*v2_audio_call"):
                enrollment.verify_worker()
