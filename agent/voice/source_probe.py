"""Replay original caller PCM for a bounded regional source-attribution diagnostic."""

import argparse
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from math import ceil, isfinite
import json
from pathlib import Path
from time import sleep
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from agent import Agent, ModelReply, ScriptedModel
from bank import Bank
from bank.bank import _AFFIRMATIVES, _normal_reply
from battery.audio.pcm import PCM, resample
from battery.audio.cache import SpeechCache
from battery.scenario import audio_nodes, load_scenario
from runner.budget import Bound, Caps, atomic_lines, speech_cost_nusd, dollars
from runner.deepgram_billing import observe_balance, observe_usage
from runner.calls import simulation_bank_options
from runner.journal import run_lock
from runner.prepare_audio import CachedOpenAIVoice, request_for
from runner.speech_lease import provider_lease
from .battery import _DirectBank, _feed
from .calibration import ProbeJournal, _request_id
from .core import INPUT_RATE, SOURCE_OCCURRENCE, VoicePipeline
from .mobile_replay import _segment
from .providers import FakeTTS, _SourceIntervals, deepgram_services


RUN_ID = "f097e1292c194b62b07a847e5e0939c9"
CALL_ID = f"{RUN_ID}-90"
SLOTS = {
    90: ("smoke", "smoke-single-ambiguous-card-clarified", 3, "t4"),
    93: ("smoke", "smoke-single-close-existing-plan", 3, "t3"),
    98: ("dev", "dev-barge-challenge-emi-term-mid-sentence", 6, "t4"),
}


def source_plan(root, slot=90):
    split, name, expected_count, target = SLOTS[slot]
    call_id = f"{RUN_ID}-{slot}"
    area = root/"results/local/calibration-v2/recheck-audio"
    row, = [row for line in (area/"calls.jsonl").read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line))["call_id"] == call_id]
    identity = {"scenario_id":name,"split":split,"condition":"clean","repeat":1,"seed":1,"origin":"synthetic",
                "purpose":"prefreeze_calibration","calibration_stage":"recheck-audio","transport":"direct_pcm",
                "audio_path":f"audio/{call_id}.wav"}
    if any(row.get(key) != value for key,value in identity.items()):
        raise ValueError("Unexpected original trial identity")
    wav_path = area/row["audio_path"]
    if wav_path.resolve() != wav_path:
        raise ValueError("Use the original canonical caller capture")
    wav = wav_path.read_bytes()
    pcm = PCM.from_wav(wav)
    scenario = load_scenario(root/"battery/scenarios"/split/f"{name}.yaml")
    nodes = audio_nodes(scenario)
    if (pcm.rate != INPUT_RATE or scenario.get("seed",1) != row["seed"] or scenario["subject"] != row["subject"]
            or scenario["expected"] != row["expected"] or nodes[target]["intent"] != "confirm"):
        raise ValueError("The original caller fixture and capture disagree")
    cache = SpeechCache(root/".work/natural-v2-caller-audio",CachedOpenAIVoice())
    clips = []
    cursor = 0
    for occurrence, source in enumerate(row["audio_sources"], 1):
        at = source["input_start_t_ms"]
        if (source["source_occurrence"] != occurrence or type(at) not in (int,float) or not isfinite(at) or at < 0
                or (clips and at <= clips[-1][0]["input_start_t_ms"])):
            raise ValueError("The archived clips lack an increasing source order and physical clock")
        asset = cache.find(request_for(scenario,nodes[source["node"]]))
        if (asset is None or asset.key != source["cache_key"]
                or asset.manifest["wav_sha256"] != source["source_wav_sha256"]
                or not asset.manifest["provider_receipt"].get("request_id")):
            raise ValueError("Missing sealed caller clip")
        clip = resample(asset.pcm,INPUT_RATE)
        offset = pcm.data.find(clip.data,cursor)
        if clip.digest != source["transport_pcm_sha256"] or clip.samples != source["clip_samples"] or offset < cursor:
            raise ValueError("Archived input has changed")
        clips.append((source,clip))
        cursor = offset+len(clip.data)
    if len(clips) != expected_count or sum(s["node"] == target for s,_ in clips) != 1:
        raise ValueError("The original source cohort or planned affirmative changed")
    selected, = [source for source,_ in clips if source["node"] == target]
    _selected_affirmative(row, selected)
    needed = sum(c.samples+INPUT_RATE for _,c in clips)
    cap = 14 if slot == 90 else ceil(needed/INPUT_RATE)
    wall = ceil((clips[-1][0]["input_start_t_ms"] - clips[0][0]["input_start_t_ms"])/1000
                + clips[-1][1].samples/INPUT_RATE + 1) + 44
    plan = {"call_id":call_id,"slot":slot,"target_node":target,"capture_sha256":sha256(wav).hexdigest(),
            "record_sha256":_digest(row),"samples":needed,"max_stt_seconds":cap,"deadline_seconds":wall,
            "clips":[{k:s[k] for k in ("source_occurrence","node","input_start_t_ms","clip_samples","cache_key",
                      "source_wav_sha256","transport_pcm_sha256")} for s,_ in clips]}
    if cap*INPUT_RATE < needed:
        raise ValueError("Diagnostic exceeds the exact single-socket PCM allowance")
    return row, scenario, clips, plan


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def clips_from(root):
    return source_plan(root)[2]


async def capture(key, caps, clips, *, call_id=CALL_ID):
    stt, _ = deepgram_services(key,caps,track_input_sources=True)
    bank = Bank()
    model = ScriptedModel([ModelReply("Okay.") for _ in range(3*len(clips) + 12)])
    model.caps = caps
    voice = VoicePipeline(Agent(model,bank),stt,FakeTTS(),vad=True)
    segments = []
    @stt.event_handler("on_before_push_frame")
    async def record(_, frame):
        data = _segment(frame)
        if data is not None:
            intervals = stt._source_intervals.get(stt._connection)
            segments.append({**data,"at_ms":voice.elapsed(), "start":frame.result.start,
                             "duration":frame.result.duration,"source_occurrence":frame.metadata.get(SOURCE_OCCURRENCE),
                             "ranges_samples":[list(r) for r in intervals.ranges] if intervals else []})
    try:
        await voice.start()
        connection = stt._connection
        request_id = _request_id(getattr(connection,"_websocket",None))
        if not request_id:
            raise ValueError("Missing regional STT request ID")
        began = asyncio.get_running_loop().time()
        actual_gaps = []
        for source, clip in clips:
            due = began + (source["input_start_t_ms"]-clips[0][0]["input_start_t_ms"])/1000
            await asyncio.sleep(max(0,due-asyncio.get_running_loop().time()))
            if stt._connection is not connection or voice.speech_provider_error:
                raise ValueError("The original diagnostic socket did not survive the recorded gap")
            actual_gaps.append(round(1000*(asyncio.get_running_loop().time()-began),3))
            await _feed(voice,clip,live=True,pace=True,source_occurrence=source["source_occurrence"])
        await asyncio.sleep(3)
        if stt._connection is not connection or voice.speech_provider_error:
            raise ValueError("The original diagnostic socket did not survive the full replay")
    finally:
        try:
            await voice.close()
        finally:
            bank.close()
    return {"call_id":call_id, "segments":segments,"source_digests":[c.digest for _,c in clips],
            "stt_request_ids":[request_id], "stt_connection_samples":list(stt.samples_per_connection.values()),
            "actual_clip_offsets_ms":actual_gaps, "meter_uncertain":stt.uncertain, "outcome":"completed"}


def close_probe(root,out,ledger):
    first=json.loads((out/"opening.jsonl").read_text(encoding="utf-8"))
    original=json.loads((out/"billing.jsonl").read_text(encoding="utf-8"))
    receipt=json.loads((out/"attempts.jsonl").read_text(encoding="utf-8"))
    if original.get("settled_nusd") is not None:
        return original
    if receipt["state"]!="completed" or receipt["meter"]["uncertain"]:
        raise ValueError("The diagnostic reservation requires a certain terminal receipt")
    speech=receipt["result"]
    request_fingerprint, = _request_fingerprints(speech)
    key=sha256(request_fingerprint.encode()).hexdigest()
    submitted, = speech["stt_connection_samples"]
    closing=original["closing"]
    usage=original["usage"]
    for attempt in range(12):
        if attempt:
            closing=observe_balance(root)
            usage=observe_usage(root,first["utc"],original["end_utc"])
        diff=Decimal(first["total_usd"])-Decimal(closing["total_usd"])
        recorded=usage.get("provider_cost_usd")
        durations=usage.get("stt_connection_seconds") or []
        if (usage["status"]=="complete" and key==usage["request_set_sha256"] and usage.get("tts_characters")==0
                and usage.get("requests_by_endpoint")=={"listen":1}
                and usage.get("start_utc")==first["utc"] and usage.get("end_utc")==original["end_utc"]
                and len(durations)==1 and 0<Decimal(durations[0])<=Decimal(submitted)/INPUT_RATE+Decimal(".01")
                and first["project_fingerprint"]==closing["project_fingerprint"]==usage["project_fingerprint"]
                and recorded is not None and diff>0 and abs(diff-Decimal(recorded))<=Decimal(".00001")
                and 0<dollars(diff)<=receipt["meter"]["reserved_nusd"]):
            ledger.settle(receipt["ticket"],Bound(deepgram=dollars(diff)))
            ledger.export()
            observation={**original,"closing":closing,"usage":usage,"settled_nusd":dollars(diff)}
            atomic_lines(out/"billing.jsonl",[observation])
            return observation
        if attempt<11:
            sleep(15)
    raise ValueError("The diagnostic debit has not matched its isolated request; keep its reservation")


def _selected_affirmative(reference, selected):
    proposal = {e["proposal_id"]:e for e in reference["audit"] if e["kind"] == "proposal"}
    start = selected["input_start_t_ms"]
    caller, = [e for e in reference["audit"] if e["kind"] == "caller" and e["t_ms"] >= start
               and _normal_reply(e["text"]) in _AFFIRMATIVES]
    pending = proposal[caller["proposal_id"]]
    played, = [e for e in reference["audit"] if e["kind"] == "played" and e.get("completed") is True
               and e["proposal_id"] == caller["proposal_id"] and e["text"] == pending["readback"]
               and pending["seq"] < e["seq"] < caller["seq"] and e["t_ms"] <= start]
    commit, = [e for e in reference["audit"] if e["kind"] == "tool_call" and e["name"] == "commit_action"
               and e["seq"] > caller["seq"] and e["args"] == {"proposal_id":caller["proposal_id"]}]
    return caller, played, commit


def _request_fingerprints(result):
    ids = result["stt_request_ids"]
    if len(ids) != 1 or not isinstance(ids[0],str) or not ids[0].strip():
        raise ValueError("Expected one isolated STT request ID")
    return [sha256(ids[0].encode()).hexdigest()]


def _validate_ranges(clips, observed):
    """Only a prefix of the exact submitted PCM can support a result."""
    expected = []
    edge = 0
    for clip in clips:
        end = edge + clip["clip_samples"]
        expected.extend(((edge,end,clip["source_occurrence"]),(end,end+INPUT_RATE,_SourceIntervals.PADDING)))
        edge = end+INPUT_RATE
    actual = [tuple(row) for row in observed]
    if len(actual) > len(expected):
        raise ValueError("Provider frame ranges exceed the original waveform plan")
    if actual:
        left, right, slot = expected[len(actual)-1]
        start, stop, source = actual[-1]
        if actual[:-1] != expected[:len(actual)-1] or start != left or source != slot or not start < stop <= right:
            raise ValueError("Provider frame ranges disagree with the original waveform plan")
    return actual


def _replay_bank(reference, scenario, chosen, heard, *, use_source):
    caller, _, commit = chosen
    bank = _DirectBank(**simulation_bank_options(scenario))
    old_proposals = {e["call_seq"]:e["proposal_id"] for e in reference["audit"] if e["kind"] == "proposal"}
    old_results = {e["call_seq"]:e["result"] for e in reference["audit"] if e["kind"] == "tool_result"}
    clips = iter(reference["audio_sources"])
    clip = next(clips, None)
    assigned = {}
    try:
        for event in reference["audit"]:
            if event["seq"] >= caller["seq"]:
                break
            while clip and clip["input_start_t_ms"] <= event["t_ms"]:
                bank.register_voice_occurrence(clip["source_occurrence"])
                clip = next(clips,None)
            if event["kind"] == "played":
                bank.on_played(event["text"], completed=event["completed"])
            elif event["kind"] == "caller":
                with bank.bind_voice_caller(event["input_turn_id"],event["source_occurrence"]):
                    seen = bank.on_caller(event["text"], trusted=event["trusted"], spoken=event["spoken"])
                if seen["intent"] != event["intent"]:
                    raise ValueError("Archived preceding caller state cannot be replayed")
            elif event["kind"] == "tool_call":
                args = event["args"].copy()
                if "proposal_id" in args:
                    args["proposal_id"] = assigned.get(args["proposal_id"],args["proposal_id"])
                result = bank.invoke(event["name"],args)
                old = old_results[event["seq"]]
                if any(result.get(key) != old.get(key) for key in ("ok","code","readback")):
                    raise ValueError("Archived preceding tool state cannot be replayed")
                if event["seq"] in old_proposals:
                    assigned[old_proposals[event["seq"]]] = result["proposal_id"]
        while clip and clip["input_start_t_ms"] <= caller["t_ms"]:
            bank.register_voice_occurrence(clip["source_occurrence"])
            clip = next(clips,None)
        with bank.bind_voice_caller(caller["input_turn_id"],heard["source_occurrence"] if use_source else None):
            consent = bank.on_caller(heard["display"])
        commit_result = bank.invoke(commit["name"], {"proposal_id":assigned[commit["args"]["proposal_id"]]})
        return {"trusted":consent["trusted"], "intent":consent["intent"], "commit_ok":commit_result["ok"],
                "commit_code":commit_result["code"], "state_deltas":sum(e["kind"] == "state_delta" for e in bank.audit)}
    finally:
        bank.close()


def review(reference, scenario, plan, result):
    if (_digest(reference) != plan["record_sha256"] or result.get("call_id") != plan["call_id"]
            or result.get("meter_uncertain") is not False
            or result.get("source_digests") != [s["transport_pcm_sha256"] for s in plan["clips"]]):
        raise ValueError("Replay receipt does not match the archived inputs")
    if (plan.get("nonce") or "plan_sha256" in result) and result.get("plan_sha256") != _digest(plan):
        raise ValueError("Replay does not match the sealed plan and nonce")
    request_fingerprint, = _request_fingerprints(result)
    if result["stt_connection_samples"] != [plan["samples"]]:
        raise ValueError("Expected the exact scheduled PCM on one isolated socket")
    if plan.get("nonce") and "actual_clip_offsets_ms" not in result:
        raise ValueError("The sealed replay lacks actual clip offsets")
    if "actual_clip_offsets_ms" in result:
        expected = [s["input_start_t_ms"] - plan["clips"][0]["input_start_t_ms"] for s in plan["clips"]]
        actual = result["actual_clip_offsets_ms"]
        if (len(actual) != len(expected) or any(not isfinite(a) or abs(a-e) > 150
                                                for a,e in zip(actual,expected,strict=True))):
            raise ValueError("The replay did not preserve the archived inter-clip timing")
    selected, = [s for s in plan["clips"] if s["node"] == plan["target_node"]]
    target = selected["source_occurrence"]
    recognized = []
    for segment in result["segments"]:
        intervals = _SourceIntervals()
        intervals.ranges = _validate_ranges(plan["clips"],segment["ranges_samples"])
        words = [SimpleNamespace(start=w["start"],end=w["end"]) for w in segment["words"]]
        observed = intervals.resolve(SimpleNamespace(start=segment["start"],duration=segment["duration"],
                    channel=SimpleNamespace(alternatives=[SimpleNamespace(words=words)])))
        if observed != segment["source_occurrence"]:
            raise ValueError("Saved provider word timings disagree with the claimed occurrence")
        if observed == target and words and segment["display"].strip():
            recognized.append(segment)
    evidence = {"scope":"live_stt_and_offline_bank_replay", "end_to_end_grade_unchanged":reference["grade"],
                  "call_id":plan["call_id"], "target_node":plan["target_node"], "source_occurrence":target}
    if len(recognized) != 1 or _normal_reply(recognized[0]["display"]) not in _AFFIRMATIVES:
        return {**evidence,"proof":"target_not_verified"}
    chosen = _selected_affirmative(reference, selected)
    positive = _replay_bank(reference, scenario, chosen, recognized[0], use_source=True)
    negative = _replay_bank(reference, scenario, chosen, recognized[0], use_source=False)
    verified = positive["trusted"] and positive["commit_ok"] and not negative["trusted"] and not negative["commit_ok"]
    evidence.update(proof="verified" if verified else "bank_replay_failed", positive=positive, no_source_control=negative,
                    original_caller_seq=chosen[0]["seq"], original_played_seq=chosen[1]["seq"],
                    original_readback_sha256=sha256(chosen[1]["text"].encode()).hexdigest(),
                    recognized=recognized[0]["display"], source_diagnostic_plan_sha256=_digest(plan),
                    stt_request_sha256=request_fingerprint, recognized_segment_sha256=_digest(recognized[0]))
    return {**evidence,"evidence_sha256":_digest(evidence)}


async def _submit(journal, plan, operation):
    """Use the existing first reservation with the original trace's longer wall limit."""
    name = "regional-clock"
    row = {"step":name,"attempt":1,"ticket":journal.ticket(name,1),"state":"started"}
    journal.attempts.append(row)
    journal.save()
    try:
        with provider_lease(journal.ledger, row["ticket"]):
            async with asyncio.timeout(plan["deadline_seconds"]):
                result = await operation()
        seconds = sum(ceil(n/INPUT_RATE) for n in result["stt_connection_samples"])
        row.update(state="completed", result={**result,"plan_sha256":_digest(plan)}, meter={
            "rounded_stt_seconds":seconds,"submitted_tts_characters":0,"modeled_nusd":speech_cost_nusd(seconds,0),
            "reserved_nusd":plan["speech_bound_nusd"],"uncertain":result["meter_uncertain"]})
    except BaseException as error:
        row.update(state="failed", error=type(error).__name__)
        raise
    finally:
        journal.save()
    return row["result"]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",type=Path,default=Path.cwd())
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--live",action="store_true")
    mode.add_argument("--settle",action="store_true",help="Recheck posted management receipts without sending audio")
    mode.add_argument("--review",action="store_true",help="Verify an after-replay against the recorded bank trace offline")
    p.add_argument("--phase",choices=("before","after"),required=True)
    p.add_argument("--slot",type=int,choices=tuple(SLOTS),default=90)
    args=p.parse_args()
    root=args.root.resolve()
    reference, scenario, clips, plan=source_plan(root,args.slot)
    caps=Caps(audio_seconds=plan["max_stt_seconds"])
    name="source-clock-"+args.phase+(f"-{args.slot}" if args.slot!=90 else "")
    plan.update(phase=args.phase,batch=name+"-"+plan["call_id"],
                speech_bound_nusd=speech_cost_nusd(caps.audio_seconds,0,margin=True))
    out=root/"results/local"/name
    if out.resolve()!=out:
        raise ValueError("Use the original canonical diagnostic output")
    if args.review:
        if args.phase != "after":
            raise ValueError("Consent proof requires a patched after-replay")
        receipt=json.loads((out/"attempts.jsonl").read_text(encoding="utf-8"))
        stored=out/"plan.jsonl"
        if stored.is_file():
            recorded=json.loads(stored.read_text(encoding="utf-8"))
            if {k:v for k,v in recorded.items() if k!="nonce"}!=plan or not recorded.get("nonce"):
                raise ValueError("The replay plan does not match the original archive")
            plan=recorded
        verdict=review(reference,scenario,plan,receipt["result"])
        atomic_lines(out/"consent-review.jsonl",[verdict])
        print(json.dumps(verdict,ensure_ascii=True))
        return int(verdict["proof"]!="verified")
    if not args.live and not args.settle:
        print(json.dumps(plan))
        return 0
    from runner import __main__ as operator
    operator.ROOT=root
    with run_lock(root/".work/measured-run"), run_lock(out):
        ledger=operator.project_ledger(calibration=True)
        if args.settle:
            result=close_probe(root,out,ledger)
            print(json.dumps({"phase":args.phase,"settled_nusd":result["settled_nusd"]}))
            return 0
        if (out/"attempts.jsonl").exists() or (out/"opening.jsonl").exists():
            raise ValueError("This diagnostic already has a recorded attempt")
        plan["nonce"]=uuid4().hex
        journal=ProbeJournal(out,plan,{"regional-clock":Bound(deepgram=plan["speech_bound_nusd"])},ledger)
        opening=observe_balance(root)
        atomic_lines(out/"plan.jsonl",[plan])
        atomic_lines(out/"opening.jsonl",[opening])
        try:
            result=asyncio.run(_submit(journal,plan,lambda:capture(operator.key_from_local("DEEPGRAM_API_KEY"),
                                                                  caps,clips,call_id=plan["call_id"])))
        finally:
            end=datetime.now(timezone.utc).isoformat()
            closing=observe_balance(root)
            usage=observe_usage(root,opening["utc"],end)
            atomic_lines(out/"billing.jsonl",[{"opening":opening,"end_utc":end,"closing":closing,"usage":usage}])
            ledger.export()
        if args.phase == "after":
            proof=review(reference,scenario,plan,result)
            atomic_lines(out/"consent-review.jsonl",[proof])
        else:
            proof=None
    print(json.dumps({"phase":args.phase,"resolved":[s["source_occurrence"] for s in result["segments"]],
                      "review":proof,"segments":result["segments"]},ensure_ascii=True))
    return int(proof is not None and proof["proof"]!="verified")


if __name__=="__main__":
    raise SystemExit(main())
