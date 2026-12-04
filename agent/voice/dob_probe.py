"""Paired regional Nova smart-format diagnostic on two observed DOB WAVs and two numeric controls."""

import argparse
import asyncio
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from agent import Agent, ModelReply, ScriptedModel
from bank import Bank
from battery.audio.cache import NUSD_PER_CHARACTER, OpenAICallerSpeech, SpeechCache, SpeechRequest
from battery.audio.pcm import PCM, resample
from runner.budget import Bound, Caps, atomic_lines, speech_cost_nusd
from runner.journal import run_lock
from runner.prepare_audio import CachedOpenAIVoice, JobReservation
from .calibration import ProbeJournal, QUIET, _listen, _load_wav, _request_id, _rows, _write_wav
from .core import INPUT_RATE, VoicePipeline
from .mobile_replay import _segment
from .providers import DEEPGRAM_REGION, STT_MODEL, FakeTTS, deepgram_services

ROOT = Path(__file__).resolve().parents[2]
CALL = "067f35affa6840cbb39bc988d7121a76-91"
TRANSPORT_SHA = "2dbe01264cb9391732a024c71eaa4540e1db4053687a52bc583c35d2f1638e09"
F4_SHA = "4795a1100f828d1647597c95ac89e83deca31ec99b819ed1ea441e0461afff32"
CONTROLS = {
    "numeric-12-04": "My date of birth is one two slash zero four slash one nine eight eight.",
    "numeric-04-12": "My date of birth is zero four slash one two slash one nine eight eight.",
}
CAPS = {"spoken-month-first":6, "spoken-day-first":16, "numeric-12-04":12, "numeric-04-12":12}


def source_plan(root):
    area = root / "results/local"
    f4_dir = area / "voice-calibration-v2-01"
    f4, = [r for r in _rows(f4_dir/"checks.jsonl") if r.get("check")=="caller-fallback-dob" and r.get("condition")=="clean"]
    if f4["mode"] != "live" or f4["wav_sha256"] != F4_SHA:
        raise ValueError("Unexpected F4 DOB source")
    first = _load_wav(f4_dir, f4)
    audio_dir = area / "calibration-v2/audio"
    call, = [r for r in _rows(audio_dir/"calls.jsonl") if r.get("call_id")==CALL and r.get("condition")=="clean"]
    source = call["audio_sources"][0]
    if source["node"]!="t1" or source["transport_pcm_sha256"]!=TRANSPORT_SHA:
        raise ValueError("Unexpected original conversational DOB source")
    captured = PCM.from_wav((audio_dir/call["audio_path"]).read_bytes())
    samples = round(source["samples"] * INPUT_RATE / source["sample_rate"])
    second = PCM(captured.data[:2*samples], captured.rate)
    if second.rate!=INPUT_RATE or second.digest!=TRANSPORT_SHA or first.rate!=INPUT_RATE:
        raise ValueError("Saved transport PCM differs from the two original inputs")
    waves = {"spoken-month-first":first, "spoken-day-first":second}
    inputs = {"spoken-month-first":{"wav_sha256":F4_SHA, "pcm_sha256":first.digest, "samples": first.samples,
                                     "source_request_ids":f4["stt_request_ids"], "text":f4["expected_text"]},
              "spoken-day-first":{"call_id":CALL, "node":"t1","pcm_sha256":second.digest, "samples":second.samples,
                                  "source_wav_sha256":source["source_wav_sha256"],"text":source["speech_request"]["input"]}}
    bounds = {}
    for label, text in CONTROLS.items():
        request = SpeechRequest(text).identity(CachedOpenAIVoice())
        inputs[label] = {"request":request}
        bounds[label] = Bound(caller_tts=len(request["input"]) * NUSD_PER_CHARACTER)
    for label, seconds in CAPS.items():
        for mode in ("on","off"):
            bounds[f"{label}-{mode}"] = Bound(deepgram=speech_cost_nusd(seconds, 0, margin=True))
    plan = {"schema":1, "batch":"dob-format-ab-v1-"+CALL, "mode":"live", "region":DEEPGRAM_REGION,
            "stt_model":STT_MODEL,"language":"multi", "hints":[], "punctuate":True, "quiet_prefix_ms":1000,
            "quiet_tail_ms":1000, "caps_seconds":CAPS, "smart_format":[True,False], "inputs":inputs,
            "live_bound_nusd":{k:sum(asdict(b)[k] for b in bounds.values()) for k in asdict(Bound())}}
    return plan, waves, bounds


async def observe(wave, seconds, key, smart):
    caps = Caps(audio_seconds=seconds)
    stt, _ = deepgram_services(key, caps, smart_format=smart)
    segments = []
    bank = Bank()
    model = ScriptedModel([ModelReply("Okay.") for _ in range(12)])
    model.caps = caps
    voice = VoicePipeline(Agent(model,bank),stt,FakeTTS(),vad=True)
    @stt.event_handler("on_before_push_frame")
    async def capture(_, frame):
        segment = _segment(frame)
        if segment is not None:
            segments.append({**segment,"received_ms":voice.elapsed(),"finalized":bool(frame.finalized),
                             "from_finalize":bool(getattr(frame.result,"from_finalize",False))})
    try:
        await voice.start()
        if stt._connection is None:
            raise RuntimeError("Regional STT did not connect")
        request_id = _request_id(getattr(stt._connection,"_websocket",None))
        if not request_id:
            raise RuntimeError("Regional STT handshake has no request ID")
        result = await _listen(voice,stt,PCM(QUIET+wave.data,INPUT_RATE),"")
        # A long input can generate several endpoints. Keep trailing raw finals
        # even if _listen has already returned its first local endpoint.
        await asyncio.sleep(2)
        later = []
        while not voice.events.empty():
            event = voice.events.get_nowait()
            if event.kind in ("caller_final","caller_empty","speech_started","speech_ended","error"):
                later.append({"event":event.kind,"t_ms":event.t_ms,"text":event.text,"reason":event.reason})
                if event.kind=="error":
                    raise RuntimeError("Speech pipeline error during final drain")
    finally:
        try:
            await asyncio.wait_for(voice.close(),15)
        finally:
            bank.close()
    return {**result,"segments":segments,"later_events":later,"stt_request_id":request_id,
            "meter_uncertain":stt.uncertain,"stt_connection_samples":list(stt.samples_per_connection.values())}


async def run(out, plan, waves, bounds, ledger, caller_key, speech_key, *, recognize=observe, provider=OpenAICallerSpeech):
    journal = ProbeJournal(out,plan,bounds,ledger)
    for label, text in CONTROLS.items():
        req = SpeechRequest(text)
        cache = SpeechCache(out/"cache",provider(api_key=caller_key,ledger=JobReservation(bounds[label])))
        def recover():
            asset=cache.find(req)
            return {"caller_speech":asset.manifest} if asset else None
        async def create():
            asset=await asyncio.to_thread(cache.get_or_create, req)
            return {"caller_speech":asset.manifest}
        saved = await journal.step(label,create,recover=recover)
        asset = cache.find(req)
        if not asset or asset.manifest != saved["caller_speech"]:
            raise ValueError("Numeric control source receipt changed")
        waves[label]=resample(asset.pcm,INPUT_RATE)
    records = []
    for label, seconds in CAPS.items():
        wave=waves[label]
        if not wave.samples or wave.samples + 2 * INPUT_RATE > seconds*INPUT_RATE:
            raise ValueError(f"{label} does not fit the reserved input duration")
        wav = _write_wav(out,label,wave)
        for smart, suffix in ((True,"on"),(False,"off")):
            async def listen():
                return await recognize(wave,seconds,speech_key,smart)
            observation = await journal.step(f"{label}-{suffix}",listen)
            records.append({"input":label,"smart_format":smart,"submitted_pcm_sha256":sha256(QUIET+wave.data+QUIET).hexdigest(),
                            **wav, **observation})
            atomic_lines(out/"checks.jsonl",records)
    return records


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root",type=Path,default=ROOT,help="Override for offline plan inspection")
    parser.add_argument("--out",type=Path,default=ROOT/"results/local/dob-format-ab-01")
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--resume",action="store_true")
    args=parser.parse_args()
    plan,waves,bounds=source_plan(args.source_root)
    if not args.live:
        print(json.dumps(plan,ensure_ascii=True))
        return 0
    if args.source_root.resolve()!=ROOT or args.out.resolve()!=(ROOT/"results/local/dob-format-ab-01").resolve():
        parser.error("The paid diagnostic uses its single canonical source and output directory")
    if args.resume != args.out.exists():
        parser.error("Resume requires the existing run, and fresh dispatch requires a new output directory")
    from runner.__main__ import key_from_local,project_ledger
    with run_lock(args.out):
        path=args.out/"plan.jsonl"
        original = _rows(path)
        if args.resume and len(original)!=1:
            raise ValueError("Resume requires the original diagnostic plan")
        plan["batch"] = original[0]["batch"] if args.resume else f'{plan["batch"]}-{uuid4().hex}'
        if args.resume and original!=[plan]:
            raise ValueError("The diagnostic plan or sources changed")
        atomic_lines(path,[plan])
        ledger=project_ledger(calibration=True)
        try:
            records=asyncio.run(run(args.out,plan,waves,bounds,ledger,key_from_local("OPENAI_API_KEY"),
                                    key_from_local("DEEPGRAM_API_KEY")))
        finally:
            ledger.export()
    print(json.dumps({"observations":len(records),"regional_finals":[len(r["segments"]) for r in records]}))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
