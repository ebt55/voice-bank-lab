"""Direct, paced PCM battery transport for the shared Pipecat cascade."""

import asyncio
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import re

from loguru import logger

from agent import OpenAIChatModel
from agent.model import MODEL_ID, ModelError
from battery.audio.cache import SpeechCache
from battery.audio.conditions import MUSAN_NAME, Condition, NoiseSource, apply_condition
from battery.audio.pcm import PCM, resample
from battery.scenario import Caller, audio_nodes, barge_offset
from runner.budget import Bound, BudgetExceeded, Caps, MeteredAudioFailure, MeteredModel, require_prepaid
from runner.calls import FixtureModel, agent_class_for, record_for

from .core import INPUT_RATE, OUTPUT_RATE, VoicePipeline
from .caller_source import VoiceSourceBank as _DirectBank
from .providers import DEEPGRAM_REGION, STT_MODEL, TTS_MODEL, FakeSTT, FakeTTS, deepgram_services, speech_units


INPUT_BLOCK = INPUT_RATE // 50
OUTPUT_BLOCK = OUTPUT_RATE // 50
TURN_TIMEOUT = 55
DEFAULT_NOISE = Path(__file__).resolve().parents[2] / "battery" / "audio" / "assets" / MUSAN_NAME


@dataclass
class _Barge:
    node_id: str
    timing: str | int
    offset: int | None = None
    leading_ms: float = 0
    task: asyncio.Task | None = None
    injected_ms: float | None = None


def _stable_noise_seed(scenario, node_id):
    label = f"{scenario['id']}/{node_id}/musan-v1"
    return int.from_bytes(sha256(label.encode()).digest()[:8], "big")


@lru_cache(maxsize=3)
def _noise_source(live, path):
    return NoiseSource.musan(path) if live else NoiseSource.fixture(seconds=12)


def _sources(scenario, meta, cache_dir, live, noise_path, *, rate=INPUT_RATE):
    from runner.prepare_audio import CachedOpenAIVoice, request_for

    cache = SpeechCache(cache_dir, CachedOpenAIVoice() if live else None)
    condition = Condition(meta["condition"])
    noise = None
    if condition in (Condition.NOISE, Condition.NOISE_CODEC):
        noise = _noise_source(live, noise_path)
    sources = {}
    for node_id, node in audio_nodes(scenario).items():
        asset = cache.get_or_create(request_for(scenario, node))
        conditioned = apply_condition(asset.pcm, condition, noise_source=noise,
                                      seed=_stable_noise_seed(scenario, node_id))
        wet = resample(conditioned.pcm, rate)
        sources[node_id] = (wet, {**conditioned.evidence, "cache_key": asset.key,
                                   "source_wav_sha256": asset.manifest["wav_sha256"],
                                   "speech_request": asset.manifest["request"],
                                   "transport_pcm_sha256": wet.digest, "transport_sample_rate": rate})
    return sources


async def _feed(voice, waveform, *, live, pace, source_occurrence=None):
    loop = asyncio.get_running_loop()
    began = loop.time()
    audio = waveform.data
    if live:
        audio += b"\0" * (2 * INPUT_RATE)
    for start in range(0, len(audio), 2 * INPUT_BLOCK):
        if pace:
            await asyncio.sleep(max(0, began + start / (2 * INPUT_RATE) - loop.time()))
        block = audio[start:start + 2 * INPUT_BLOCK]
        padding = max(0, start + len(block) - max(start, len(waveform.data))) // 2
        await voice.input_pcm(block, source_occurrence=source_occurrence, source_padding_samples=padding)
    if not live:
        if pace:
            await asyncio.sleep(max(0, began + waveform.samples / INPUT_RATE - loop.time()))
        await voice.caller_end(source_occurrence=source_occurrence)


class _DirectCall:
    def __init__(self, scenario, meta, voice, bank, sources, fake_stt=None, *, live=False, pace=True, stt_errors=None):
        self.scenario = scenario
        self.meta = meta
        self.voice = voice
        self.bank = bank
        self.sources = sources
        self.fake_stt = fake_stt
        self.stt_errors = stt_errors or {}
        self.live = live
        self.pace = pace
        self.caller = Caller.start(scenario, bank=bank)
        self.voice.buffer_playout = lambda: self.caller.next_timing()[1] is not None
        self.transcript = []
        self._reported_finals = set()
        self.branches = []
        self.latencies = []
        self.clip = []
        self.assets = []
        self.stt_versions = set()
        self.termination = "completed"
        self._next_barge = None

    async def run(self):
        while self.caller.node_id and self.caller.turns < self.caller.limit:
            node_id = self.caller.node_id
            self.clip.append(self.sources[node_id][0].data)
            earlier = self._next_barge
            self._next_barge = None
            if earlier and earlier.task:
                await earlier.task
            if earlier and earlier.node_id == node_id:
                if self.pace and self.latencies:
                    stage = self.latencies[-1]
                    stage["barge_injected_offset_ms"] = round(earlier.injected_ms - stage["direct_playout_start_ms"] - earlier.leading_ms, 3)
            else:
                self._prepare_fake(node_id)
                await self._feed_node(node_id)
            fallback, timing = self.caller.next_timing()
            barge = _Barge(fallback, timing) if timing is not None else None
            spoken = await self._hear_reply(barge)
            if spoken is None:
                return
            played, completed = spoken
            route, match = self.caller.advance(played, completed=completed)
            self.branches.append({"from": node_id, "to": self.caller.node_id, "route": route, "matched": match})
        if self.caller.failure:
            self.termination = self.caller.failure
        elif self.caller.node_id:
            self.termination = "agent_timeout"

    def _prepare_fake(self, node_id):
        if self.fake_stt:
            node = self.caller.nodes[node_id]
            self.voice.agent.model.begin(node)
            self.fake_stt.expect(self.stt_errors.get(node_id, node["say"]))

    def _schedule_barge(self, barge, delay_ms):
        self._prepare_fake(barge.node_id)
        barge.task = asyncio.create_task(self._inject_barge(barge, delay_ms))
        self._next_barge = barge

    async def _inject_barge(self, barge, delay_ms):
        if self.pace:
            await asyncio.sleep(delay_ms / 1000)
        barge.injected_ms = self.voice.elapsed()
        if not self.live and barge.timing != "after_end":
            await self.voice.interrupt()
        await self._feed_node(barge.node_id)

    async def _feed_node(self, node_id):
        pcm, evidence = self.sources[node_id]
        occurrence = len(self.assets) + 1
        self.bank.register_voice_occurrence(occurrence)
        self.assets.append({"node": node_id, **evidence, "source_occurrence": occurrence,
                            "input_start_t_ms": self.voice.elapsed(), "clip_samples": pcm.samples})
        await _feed(self.voice, pcm, live=self.live, pace=self.pace, source_occurrence=occurrence)

    def _source(self, occurrence):
        return self.assets[occurrence - 1] if type(occurrence) is int and 0 < occurrence <= len(self.assets) else None

    def _report_final(self, event):
        if event.input_turn_id in self._reported_finals:
            return
        self._reported_finals.add(event.input_turn_id)
        source = self._source(event.source_occurrence)
        self.transcript.append({"role": "caller", "text": event.text, "t_ms": event.t_ms,
                                "input_turn_id": event.input_turn_id,
                                "source_occurrence": event.source_occurrence,
                                "original_text": self.caller.nodes[source["node"]]["say"] if source else None})
        if event.model_version:
            self.stt_versions.add(event.model_version)

    def caller_evidence(self):
        bank_callers = [row for row in self.bank.audit if row["kind"] == "caller"]
        dispatched = defaultdict(list)
        for row in bank_callers:
            dispatched[row["input_turn_id"]].append(row)
        finals, truth = [], []
        for final in self.voice.caller_finals:
            self._report_final(final)
            matches = dispatched.get(final.input_turn_id, ())
            observed = matches[0] if len(matches) == 1 else None
            source = self._source(final.source_occurrence)
            if observed and observed["source_occurrence"] != final.source_occurrence:
                source = None
            fields = {"input_turn_id": final.input_turn_id, "source_occurrence": final.source_occurrence,
                      "node": source["node"] if source else None}
            finals.append({**fields, "bank_caller_seq": observed["seq"] if observed else None,
                           "final_t_ms": final.t_ms, "text": final.text,
                           **({"source_segment_ids":list(final.source_segment_ids)} if final.source_segment_ids else {})})
            if observed:
                node = self.caller.nodes[source["node"]] if source else None
                truth.append({**fields, "seq": observed["seq"], "intent": node["intent"] if node else "unresolved",
                              "source": "script" if node else "unresolved", "original_text": node["say"] if node else None})
        labeled = {row["seq"] for row in truth}
        truth.extend({"seq": row["seq"], "intent": "unresolved", "source": "unresolved", "node": None,
                      "original_text": None, "input_turn_id": row["input_turn_id"],
                      "source_occurrence": row["source_occurrence"]} for row in bank_callers if row["seq"] not in labeled)
        return sorted(truth, key=lambda row: row["seq"]), finals

    async def _hear_reply(self, barge):
        stages = {}
        generated = ""
        tts_text = None
        reply_id = None
        input_turn_id = None
        pieces = []
        played_samples = 0
        began_at = None
        loop = asyncio.get_running_loop()
        barge_reached = False
        turn_complete = False
        tts_evidence = None
        deadline = loop.time() + TURN_TIMEOUT
        while True:
            try:
                event = await asyncio.wait_for(self.voice.events.get(), timeout=max(0.001, deadline - loop.time()))
            except TimeoutError:
                self.termination = "agent_timeout"
                return None
            if event.kind == "error":
                if event.reason == "cost_envelope":
                    raise BudgetExceeded("Per-call voice envelope exhausted", reason=self.voice.cap_reason or "guard")
                if event.reason == "model_error":
                    raise ModelError("Model request failed",diagnostic=self.voice.model_diagnostic)
                raise RuntimeError("Shared voice pipeline failed")
            if event.kind == "caller_empty":
                self.termination = "missing_transcript"
                return None
            if event.kind in {"speech_ended", "caller_final", "llm_token", "llm_done", "tts_first_audio"}:
                stages[event.kind] = event.t_ms
            if event.kind == "turn_superseded":
                stages.clear()
            if event.kind == "caller_final":
                self._report_final(event)
            if event.kind == "agent_text":
                generated = event.text
                tts_text = event.tts_text
                reply_id = event.turn_id
                input_turn_id = event.input_turn_id
            if event.kind in {"audio_chunk", "audio_end", "interrupted"} and event.turn_id != reply_id:
                continue
            if event.kind == "audio_chunk":
                if began_at is None:
                    began_at = loop.time()
                    stages["playout_started"] = self.voice.elapsed()
                    if barge:
                        if isinstance(barge.timing, str) and not event.total_samples:
                            raise RuntimeError("Relative interruption timing requires a measured waveform")
                        barge.leading_ms = 1000 * event.leading_silence_samples / OUTPUT_RATE
                        duration = 1000 * (event.total_samples or 0) / OUTPUT_RATE - barge.leading_ms
                        barge.offset = barge_offset(barge.timing, duration)
                        if duration > 0 and self.pace and barge.timing != "after_end":
                            self._schedule_barge(barge, barge.leading_ms + barge.offset)
                # Keep each direct playout interval at 20 ms, including the known prefix of a larger packet.
                for start in range(0, len(event.audio), 2 * OUTPUT_BLOCK):
                    if not self.voice.is_current(event.turn_id):
                        break
                    block = event.audio[start:start + 2 * OUTPUT_BLOCK]
                    pieces.append(block)
                    played_samples += len(block) // 2
                    if self.pace:
                        await asyncio.sleep(max(0, began_at + played_samples / OUTPUT_RATE - loop.time()))
                    if (barge and not self.pace and not barge.task and barge.timing != "after_end"
                            and 1000 * played_samples / OUTPUT_RATE >= barge.leading_ms + barge.offset):
                        self._schedule_barge(barge, 0)
                        await asyncio.sleep(0)
                        break
            if event.kind == "interrupted":
                barge_reached = bool(barge and barge.timing != "after_end" and barge.injected_ms is not None)
                tts_evidence = event
                break
            if event.kind == "audio_end" and self.voice.is_current(event.turn_id):
                tts_evidence = event
                turn_complete = not event.reason
                if turn_complete:
                    await self.voice.await_readback_audit(event.turn_id)
                if not self.voice.ack_played(event.turn_id, completed=turn_complete,
                                             delivered_text=event.text if turn_complete else ""):
                    raise RuntimeError("Direct playout acknowledgement failed")
                break

        if barge and barge.timing == "after_end" and turn_complete:
            self._schedule_barge(barge, 200)
        if barge and barge.task and barge.timing != "after_end":
            if barge.injected_ms is None:
                barge.task.cancel()
                await asyncio.gather(barge.task, return_exceptions=True)
                self._next_barge = None
            else:
                self._next_barge = barge
        if barge and (not turn_complete if barge.timing == "after_end" else not barge_reached):
            self.termination = "barge_missed"
        self.clip.append(resample(PCM(b"".join(pieces), OUTPUT_RATE), INPUT_RATE).data)
        played = generated if turn_complete else ""
        self.transcript.append({"role": "agent", "text": generated, "played_text": played,
                                "t_ms": stages.get("playout_started"), "completed": turn_complete,
                                **({"tts_text": tts_text} if tts_text is not None else {}),
                                "tts_stream": {"context_id": tts_evidence.context_id, "samples": tts_evidence.samples,
                                               "sample_rate": tts_evidence.sample_rate, "starts": tts_evidence.starts,
                                               "stops": tts_evidence.stops, "reason": tts_evidence.reason or None}})
        observed = next((e for e in self.bank.audit if e["kind"] == "caller"
                         and e["input_turn_id"] == input_turn_id), None)
        self.latencies.append(self._latency(stages, observed, barge, played_samples, barge_reached))
        return played, turn_complete

    def _latency(self, stages, observed, barge, samples, barge_reached):
        def span(a, b):
            if a in stages and b in stages:
                return round(stages[b] - stages[a], 3)
            return None

        begin = stages.get("playout_started")
        tool_turn = False
        if observed:
            for event in self.bank.audit[observed["seq"]:]:
                if event["kind"] == "caller":
                    break
                if event["kind"] == "tool_call":
                    tool_turn = True
                    break
        return {"turn": self.caller.turns + 1, "client_audio_ms": None,
                "tool_turn": tool_turn,
                "stt_final_ms": span("speech_ended", "caller_final"),
                "llm_first_token_ms": span("caller_final", "llm_token"),
                "llm_done_ms": span("caller_final", "llm_done"),
                "tts_first_audio_ms": span("llm_token", "tts_first_audio"),
                "tts_after_llm_done_ms": span("llm_done", "tts_first_audio"),
                "direct_playout_start_ms": begin,
                "direct_played_samples_24khz": samples,
                "speech_end_t_ms": stages.get("speech_ended"),
                "stt_final_t_ms": stages.get("caller_final"),
                "llm_first_token_t_ms": stages.get("llm_token"),
                "llm_done_t_ms": stages.get("llm_done"),
                "tts_first_audio_t_ms": stages.get("tts_first_audio"),
                "barge_timing": barge.timing if barge else None,
                "barge_leading_silence_ms": barge.leading_ms if barge else None,
                "barge_scheduled_ms": barge.offset if barge else None,
                "barge_injected_offset_ms": round(barge.injected_ms - begin - barge.leading_ms, 3) if self.pace and barge and barge.injected_ms is not None else None,
                "barge_interrupted": barge_reached if barge else None}


async def _audio_call(scenario, meta, *, live, openai_key, deepgram_key, output_dir, sources, pace, stt_errors):
    logger.disable("pipecat")
    from runner.calls import simulation_bank_options
    bank = _DirectBank(**simulation_bank_options(scenario))
    billing = None
    try:
        if live:
            caps = Caps(**meta.get("caps", {}))
            if meta.get("paired_model_profile"):
                from runner.paired_profile import paired_meter
                model = paired_meter(meta, openai_key, caps)
            else:
                model = MeteredModel(OpenAIChatModel(api_key=openai_key, model_id=meta.get("model_id", MODEL_ID)), caps)
            source_evidence = {"capture_source_evidence":True} if meta.get("wiring_diagnostic_only") else {}
            stt, tts = deepgram_services(deepgram_key, caps, track_input_sources=True, enable_dob_recovery=True,
                                        **source_evidence)
        else:
            model = FixtureModel()
            if meta.get("caps"):
                model.caps = Caps(**meta["caps"])
            stt, tts = FakeSTT(), FakeTTS()
        before = bank.snapshot()
        agent = agent_class_for(meta.get("agent_version", "v0"))(model, bank,
                    code_spoken_readback=bool(meta.get("readback_decision", {}).get("code_spoken")))
        voice = VoicePipeline(agent, stt, tts, vad=live)
        direct = _DirectCall(scenario, meta, voice, bank, sources, None if live else stt, live=live,
                             pace=pace, stt_errors=stt_errors)
        try:
            elapsed_limit = asyncio.timeout(caps.wall_seconds if live else None)
            async with elapsed_limit:
                await voice.start()
                await direct.run()
        except BudgetExceeded as error:
            direct.termination = "cost_envelope"
            voice.cap_reason = error.reason
        except TimeoutError:
            if not elapsed_limit.expired():
                raise
            direct.termination = "cost_envelope"
            voice.cap_reason = "wall_time"
        finally:
            if direct._next_barge and direct._next_barge.task and not direct._next_barge.task.done():
                direct._next_barge.task.cancel()
                await asyncio.gather(direct._next_barge.task, return_exceptions=True)
            await voice.close()
            if live:
                llm = model.receipt()
                billing = {"speech_billing":speech_units(stt, tts, complete=not voice.speech_provider_error),
                           "llm_nusd":llm.llm if llm else None}
        truth, caller_finals = direct.caller_evidence()
        record = record_for(scenario, bank, before, direct.transcript, truth, meta,
                            model_id=model.model_id, model_events=agent.model_events, latencies=direct.latencies,
                            termination=direct.termination, path="direct_pcm", branches=direct.branches)
        record.update(prompt_sha256=agent.prompt_sha256, audio_sources=direct.assets, voice_usage=voice.usage,
                      caller_finals=caller_finals,
                      dob_diagnostics=list(getattr(voice, "dob_diagnostics", ())),
                      clock_origin="direct_realtime" if pace else "direct_fast_fixture",
                      stt_fixture_overrides=sorted(direct.stt_errors),
                      speech_models={"stt": STT_MODEL if live else "fixture-stt-v1", "stt_versions": sorted(direct.stt_versions),
                                     "tts": TTS_MODEL if live else "fixture-tts-v1",
                                     "region": DEEPGRAM_REGION if live else None})
        if voice.cap_reason:
            record["cap_reason"] = voice.cap_reason
        if live:
            record.update(**billing,
                          stt_source_ranges_samples=getattr(stt, "source_ranges_samples", []),
                          model_usage=model.measurements(), wall_seconds=bank.elapsed()/1000)
            if meta.get("paired_model_profile"):
                model.attach(record)
            if meta.get("wiring_diagnostic_only"):
                record["stt_source_segments"] = stt.source_segments
        sample = sha256(f"{scenario['id']}/{meta['condition']}/capture-v1".encode()).digest()[0] < 8
        keep = scenario["split"] == "smoke" or meta.get("keep_audio") or (sample and meta["repeat"] == 1)
        if output_dir and keep and direct.clip:
            identifier = meta.get("call_id", "audio-fixture")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", identifier):
                raise ValueError("Invalid recording ID")
            capture = Path(output_dir) / "audio" / f"{identifier}.wav"
            capture.parent.mkdir(parents=True, exist_ok=True)
            capture.write_bytes(PCM(b"".join(direct.clip), INPUT_RATE).wav())
            record["audio_path"] = f"audio/{capture.name}"
            record["audio"] = {"path": f"audio/{capture.name}", "origin": "direct_turn_sequence"}
        # The journal stores these metered submissions separately from provider receipts.
        return record, None if live else Bound()
    except (OSError, RuntimeError) as error:
        if billing is not None:
            raise MeteredAudioFailure(billing,diagnostic=getattr(error,"diagnostic",None)) from error
        raise
    finally:
        bank.close()


def audio_call(scenario, meta, *, live=False, openai_key=None, deepgram_key=None, ledger=None,
               output_dir=None, cache_dir=None, noise_path=None, pace=None, stt_errors=None):
    """Run one reserved voice call. The real path reads sealed caller WAV assets only."""
    if cache_dir is None:
        raise ValueError("A caller audio cache path is required")
    if live and (not openai_key or not deepgram_key or ledger is None):
        raise ValueError("Live voice requires service credentials and the project ledger")
    if live:
        require_prepaid(ledger,meta,audio=True)
    if live and pace is False:
        raise ValueError("Live caller audio requires real-time pacing")
    if stt_errors and (live or any(node not in scenario["nodes"] or not isinstance(text, str)
                                   for node, text in stt_errors.items())):
        raise ValueError("Speech recognition overrides are restricted to known fixture nodes")
    path = Path(noise_path) if noise_path is not None else DEFAULT_NOISE
    sources = _sources(scenario, meta, cache_dir, live, path)
    call_meta = {**meta, "origin": "synthetic" if live else "fake"}
    from runner.speech_lease import provider_lease
    from runner.budget import prepaid_ticket
    with provider_lease(ledger,prepaid_ticket(meta)) if live else nullcontext():
        return asyncio.run(_audio_call(scenario, call_meta, live=live, openai_key=openai_key, deepgram_key=deepgram_key,
                                       output_dir=output_dir, sources=sources, pace=live if pace is None else pace,
                                       stt_errors=stt_errors))
