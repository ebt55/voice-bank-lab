"""Offline resource-cap proposal from public synthetic calibration journals and declared quotas."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
from math import ceil, isfinite
from pathlib import Path
import sqlite3

from agent.model import MODEL_ID, reasoning_effort_for
from battery.schema import DEV_MIX, EXTERNAL_MIX, TYPES
from runner.budget import Caps, MODEL_RATES, ceiling, speech_cost_nusd
from runner.plan import panel


FIELDS = tuple(asdict(Caps()))
TEXT = "text"
AUDIO = "audio"
JUDGE = 3970*(3000*MODEL_RATES[MODEL_ID][0]+32*MODEL_RATES[MODEL_ID][1])
CACHE = 4_500_000_000
G1 = Caps(input_tokens=96000,output_tokens=7000,request_output=2048,agent_chars=1700,audio_seconds=240,wall_seconds=240)


def check(ok, message):
    if not ok:
        raise ValueError(message)


def rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def sample(row, stage, submissions):
    audio = row["condition"]=="clean"
    model = row.get("model_usage",{})
    events = row.get("model_events",[])
    reasons=[]
    ids=[e.get("request_id") for e in events]
    if not (row.get("model_id")==MODEL_ID and model.get("complete") and events and all(ids) and len(set(ids))==len(ids)
            and all(e.get("completed") and e.get("model_id")==e.get("requested_model_id")==MODEL_ID
                    and e.get("reasoning_effort")==reasoning_effort_for(MODEL_ID)
                    and all(type((e.get("usage") or {}).get(k)) is int and e["usage"][k]>=0 for k in ("input_tokens","output_tokens"))
                    for e in events)
            and all(sum(e["usage"][k] for e in events)==model.get(k) for k in ("input_tokens","output_tokens"))
            and max(e["usage"]["output_tokens"] for e in events)==model.get("request_output")
            and isinstance(model.get("input_preflight"),int)):
        reasons.append("incomplete_model_receipts")
    chars=sum(len(t["text"]) for t in row["transcript"] if t["role"]=="agent")
    seconds=None
    if audio:
        billing=row.get("speech_billing",{})
        seconds=billing.get("rounded_seconds")
        ticket=row["call_id"].rsplit("-",1)
        ticket=sha256(f'{ticket[0]}/{int(ticket[1])-1}/{row["attempt"]}'.encode()).hexdigest()
        submitted=submissions.get(ticket)
        samples=billing.get("samples_per_connection",[])
        speech_chars=billing.get("submitted_tts_characters")
        if not (billing.get("complete") and billing.get("sample_rate")==16000 and samples and
                all(type(n) is int and n>=0 for n in samples) and sum((n+15999)//16000 for n in samples)==seconds
                and isinstance(speech_chars,int) and submitted==(seconds,speech_chars,samples)
                and billing.get("regular_nusd")==speech_cost_nusd(seconds,speech_chars)
                and billing.get("buffered_nusd")==speech_cost_nusd(seconds,speech_chars,margin=True)):
            reasons.append("incomplete_speech_submissions")
        chars=max(chars,speech_chars or 0)
    elif row.get("returned_characters")!=chars:
        reasons.append("unverified_generated_characters")
    wall=row.get("wall_seconds")
    if not isinstance(wall,(int,float)) or not isfinite(wall) or wall<=0:
        reasons.append("missing_wall_time")
    result={"id":row["call_id"],"attempt":row["attempt"],"case":row["scenario_id"],"stage":stage,"type":row["type"],
            "mode":AUDIO if audio else TEXT,"termination":row["termination"],"pass":row["grade"]["passed"],"receipt_issues":reasons}
    if not reasons:
        result.update(input_tokens=model["input_tokens"],output_tokens=model["output_tokens"],request_output=model["request_output"],
                      input_preflight=model["input_preflight"],wall_seconds=wall,audio_seconds=seconds,agent_chars=chars)
        if audio:
            result.update(submitted_tts_characters=speech_chars,actual_buffered_nusd=billing["buffered_nusd"])
    return result


def panel_quota(mix,count):
    # The fixture identifiers here are anonymous type counters. The public allocator fixes the quotas.
    virtual=[{"type":t,"id":f"{t}/{i}"} for t,n in mix.items() for i in range(n)]
    return Counter(identity.split("/")[0] for identity in panel(virtual,count))


def assignments():
    extra=panel_quota(DEV_MIX,14)+panel_quota(EXTERNAL_MIX,6)
    combined=Counter(DEV_MIX)+Counter(EXTERNAL_MIX)
    serial=panel_quota(DEV_MIX,20)
    result={"matrix_text":{t:6*combined[t] for t in TYPES},
            "matrix_audio":{t:12*(combined[t]+extra[t]) for t in TYPES},
            "serial":{t:4*serial[t] for t in TYPES},"human":dict(serial),
            "sentinel":dict(panel_quota(DEV_MIX,6)),"canary_untyped":{"unknown":6},"wiring_g1_untyped":{"g1":8}}
    check([sum(x.values()) for x in result.values()]==[1200,2640,80,20,6,6,8],"Declared design inventory changed")
    return result


def estimate(data, *, typed=True):
    universe = {mode:[r for r in data if r["mode"]==mode] for mode in (TEXT,AUDIO)}
    check(all(universe.values()),"At least one eligible observation in each modality is required")
    result={}
    for kind in TYPES if typed else ("pooled",):
        maxima={}
        fallback=[]
        for f in (*FIELDS,"input_preflight"):
            contributions=[]
            for modality in (AUDIO,) if f=="audio_seconds" else (TEXT,AUDIO):
                group=universe[modality]
                local=[r for r in group if not typed or r["type"]==kind]
                if not local:
                    fallback.append(f"{modality}/{f}")
                contributions.append(max(r[f] for r in local or group))
            maxima[f]=max(contributions)
        caps={f:ceil(2*maxima[f]) for f in FIELDS}
        caps["input_tokens"]=max(caps["input_tokens"],maxima["input_preflight"])
        check(all(caps.values()),"A resource has no positive estimate")
        result[kind]={"caps":caps,"observed_or_fallback_maxima":maxima,"pooled_fallback":fallback}
    return result


def worst(caps):
    return {f:max(c[f] for c in caps) for f in FIELDS}


def workload(estimates, mix, *, model_id=MODEL_ID):
    caps={t:estimates[t if t in estimates else "pooled"]["caps"] for t in TYPES}
    caps["unknown"]=worst(caps.values())
    caps["g1"]=worst([caps["unknown"],asdict(G1)])
    segments={}
    for category,counts in mix.items():
        totals=Counter()
        for kind,count in counts.items():
            bound=ceiling(category!="matrix_text",caps=Caps(**caps[kind]),model_id=model_id)
            totals.update(conversations=count,llm_nusd=count*bound.llm,deepgram_nusd=count*bound.deepgram)
        segments[category]=dict(totals)
    ri, ro = MODEL_RATES[model_id]
    judge = 3970 * (3000 * ri + 32 * ro)
    llm=sum(g["llm_nusd"] for g in segments.values())+judge
    dg=sum(g["deepgram_nusd"] for g in segments.values())
    return {"cohorts":segments,"untyped_g1_caps":caps["g1"],"untyped_canary_caps":caps["unknown"],"llm_nusd":llm,
            "openai_nusd":llm+CACHE,"judge_nusd":judge,"caller_cache_nusd":CACHE,"deepgram_nusd":dg}


def wave_bounds(estimates, *, model_id=MODEL_ID):
    # Each dev type contributes 3 noise_codec slots and 3 clean slots per script.
    # After 150 combined-condition slots, wave 2 can use the other 270 plus 230 clean.
    result={}
    for field in ("deepgram","llm"):
        prices={t:getattr(ceiling(True,caps=Caps(**estimates[t]["caps"]),model_id=model_id),field) for t in TYPES}
        slots=sorted(p for t,p in prices.items() for _ in range(3*DEV_MIX[t]))
        result[field]={"nusd_per_type":prices,"first_150_nusd":[sum(slots[:150]),sum(slots[-150:])],
                       "next_500_nusd":[sum(slots[:270])+sum(slots[:230]),sum(slots[-270:])+sum(slots[-230:])]}
    return result


def report(root, *, original_dry_run=False):
    base=root/"results/local/calibration-v2"
    stages=("primary","recheck","audio" if original_dry_run else "recheck-audio")
    hashes={}
    data=[]
    request_ids=set()
    with closing(sqlite3.connect((root/"results/.spend.sqlite").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for stage,expected in zip(stages,(13,10,13),strict=True):
            path=base/stage/"calls.jsonl"
            observed=[r for r in rows(path) if r.get("condition")==("clean" if stage.endswith("audio") else "text")]
            check(len(observed)==expected and len({r["scenario_id"] for r in observed})==expected,
                  f"{stage} requires exactly {expected} authoritative conversation rows")
            with closing(sqlite3.connect((base/stage/".run.sqlite").resolve().as_uri()+"?mode=ro",uri=True)) as journal:
                journal.execute("PRAGMA query_only=ON")
                current={item["call_id"]:(attempt,item) for attempt,raw in journal.execute(
                    "SELECT attempt,record FROM jobs WHERE state='done' AND record IS NOT NULL")
                         if (item:=json.loads(raw)).get("condition") in ("text","clean")}
            check(current=={r["call_id"]:(r["attempt"],r) for r in observed},"Projection differs from terminal journal rows")
            if stage=="recheck-audio":
                retried=[r for r in observed if r["call_id"]=="f097e1292c194b62b07a847e5e0939c9-88"]
                check(len(retried)==1 and retried[0]["attempt"]>=2,"The authoritative repaired -88 retry is still pending")
            hashes[stage]=sha256(b"\n".join(json.dumps(r,sort_keys=True,separators=(",",":")).encode()
                                             for r in observed)+b"\n").hexdigest()
            run_id,=set(r["call_id"].rsplit("-",1)[0] for r in observed)
            submissions={t:(secs,chars,json.loads(samples)) for t,secs,chars,samples in db.execute(
                "SELECT u.ticket,seconds,characters,samples FROM speech_submissions u JOIN spend s USING(ticket) WHERE s.batch=?",
                ("calibration/"+run_id,))}
            for r in observed:
                check(r["origin"]=="synthetic" and r["purpose"]=="prefreeze_calibration" and r["calibration_stage"]==stage
                      and r["type"] in TYPES and r["split"] in ("smoke","dev"),"Unexpected cohort row")
                ids={e.get("request_id") for e in r["model_events"] if e.get("request_id")}
                check(request_ids.isdisjoint(ids),"Duplicate model receipt across rows")
                request_ids.update(ids)
                data.append(sample(r,stage,submissions))
    known=[r for r in data if not r["receipt_issues"]]
    eligible=[r for r in known if r["termination"]=="completed"]
    mix=assignments()
    by_type=estimate(eligible)
    pooled=estimate(eligible,typed=False)
    with_omissions=estimate(known)
    with_all_global=estimate(known,typed=False)
    global_cap=Caps(**with_all_global["pooled"]["caps"])
    global_agent=ceiling(True,caps=global_cap)
    legacy={"caps":asdict(global_cap),"deepgram_nusd":2760*global_agent.deepgram,
            "llm_nusd":3960*global_agent.llm+JUDGE,"openai_nusd":3960*global_agent.llm+JUDGE+CACHE}
    audio_known=[r for r in known if r["mode"]==AUDIO]
    buffered=[r["actual_buffered_nusd"] for r in audio_known]
    return {"paper_only":True,"cohort":"original dry-run" if original_dry_run else "final repaired",
            "inputs_sha256":hashes,"observations":data,"counts":{
                t:{mode:{k:sum(r["type"]==t and r["mode"]==mode for r in dataset) for k,dataset in (
                    ("seen",data),("eligible",eligible),("eligible_passed",[r for r in eligible if r["pass"]]))}
                   for mode in (TEXT,AUDIO)} for t in TYPES},"assignment":mix,
            "typed":by_type,"pooled_same_eligible":pooled,"typed_cost":workload(by_type,mix),
            "pooled_cost":workload(pooled,mix),"existing_global_all_trustworthy_rows":legacy,
            "including_noncompleted_sensitivity":{"typed":with_omissions,"cost":workload(with_omissions,mix)},
            "unweighted_audio_runrate_nusd":(sum(buffered)*2760+len(buffered)-1)//len(buffered),
            "unweighted_audio_runrate_rows":len(buffered),"waves":wave_bounds(by_type)}


def markdown(p):
    def usd(n):
        return f"${n/1_000_000_000:,.2f}"
    parts=[]
    def table(head,lines):
        return "\n".join(["| "+" | ".join(head)+" |","| "+" | ".join("---" for _ in head)+" |",
                          *["| "+" | ".join(map(str,r))+" |" for r in lines]])
    data=p["observations"]
    valid=[r for r in data if r["termination"]=="completed" and not r["receipt_issues"]]
    by=p["typed_cost"]
    pooled=p["pooled_cost"]
    reference=p["existing_global_all_trustworthy_rows"]
    parts.extend(["# Paper proposal for scenario-type caps",
        f'The **{p["cohort"]}** sample yields a full first-attempt reservation of **{usd(by["deepgram_nusd"])} Deepgram** and **{usd(by["openai_nusd"])} OpenAI** across both agent versions. The OpenAI figure includes the caller cache and judge. The type-blind caps on the same eligible rows cost {usd(pooled["deepgram_nusd"])} and {usd(pooled["openai_nusd"])} respectively under the same ancillary assumptions. No profile, assignment, spending limit or ledger entry is changed by this calculation.',
        "## Eligibility and proposed caps",
        f'{len(valid)} of {len(data)} conversations ended with `completed` and had complete verified per-request usage. '
        f'{sum(r["pass"] for r in valid)} of these passed their objective grade. The primary text cohort contains 13 original calls and ten final-wiring recheck calls. The speech cohort contains one authoritative clean call per original case. A completed objective miss supplies workload evidence. Desynchronizations, cap stops and incomplete meters are excluded from the proposal.',
        "Each resource ceiling is twice the maximum eligible observation, rounded upward. Model tokens, maximum single-request output, agent characters and wall time draw on text and audio. The STT limit uses only rounded submitted seconds across every speech socket in each call, including secondary DOB requests. Audio characters use the larger of generated text length and submitted TTS characters. The input token limit also covers the largest observed cumulative preflight requirement (tokens already used plus the byte-based request guard). The guard is a floor applied after doubling actual tokens.",
        "In the sample columns, P/E/S means objective passes among eligible rows, eligible rows, and rows seen. A missing modality uses that modality’s eligible pooled maximum for each dimension it supplies. The label in the final column identifies those substitutions."] )
    gross=[]
    for source,required,limit in (("Deepgram",by["deepgram_nusd"],190),("OpenAI",by["openai_nusd"],72)):
        headroom=limit*1_000_000_000-required
        gross.append(f'{source} is **{usd(abs(headroom))} {"above" if headroom<0 else "below"}** its ${limit} ceiling')
    parts.insert(2," and ".join(gross)+", before existing exposure or retries.")
    table_rows=[]
    for t in TYPES:
        e=p["typed"][t]
        c=e["caps"]
        counts=p["counts"][t]
        sizes=[f'{counts[m]["eligible_passed"]}/{counts[m]["eligible"]}/{counts[m]["seen"]}' for m in (TEXT,AUDIO)]
        table_rows.append([t,*sizes,c["input_tokens"],c["output_tokens"],c["request_output"],c["agent_chars"],c["audio_seconds"],
                           c["wall_seconds"],", ".join(sorted({f.split("/")[0] for f in e["pooled_fallback"]})) or "—"])
    parts.append(table(["Type","Text P/E/S","Audio P/E/S","Input tokens","Output tokens","Single request output","Agent chars","STT s","Wall s","Pooled source"],table_rows))
    differences=[]
    for t in TYPES:
        a=p["typed"][t]["caps"]
        b=p["including_noncompleted_sensitivity"]["typed"][t]["caps"]
        changes=", ".join(f'{k} {a[k]}→{b[k]}' for k in FIELDS if a[k]!=b[k])
        if changes:
            differences.append([t,changes])
    parts.extend(["Shared cases across the text recheck are repeated observations of those same scenarios. Types represented by one or two completed calls cannot establish a population tail. The JSON includes every selected row’s raw dimensions and preflight guard, plus per-type maxima and all fallback dimensions.",
                  "## Full first-attempt reservation",
                  "The public split quotas cover 140 development and 60 independent scenarios. Both versions run three text repeats and three clean plus three noise-and-codec repeats. The stratified 14-dev/6-independent panel also runs three noise-only and three codec-only repeats. The 20-case stratified dev latency panel runs twice per version and the 20-case v1 human panel runs once. Quotas come from the public allocator with anonymous type counters. The proposal reads no scenario scripts."])
    m=p["assignment"]
    parts.append(table(["Type","Matrix text","Matrix audio","Serial","Human","Sentinel"],[
        [t,*[m[k].get(t,0) for k in ("matrix_text","matrix_audio","serial","human","sentinel")]] for t in TYPES]))
    parts.append(table(["Cohort","Calls","Model","Deepgram"],[
        [k.replace("_"," "),x["conversations"],usd(x["llm_nusd"]),usd(x["deepgram_nusd"])] for k,x in by["cohorts"].items()]))
    parts.extend([
        "The six v0 sentinels have a declared dev-panel quota. Each of the six untyped acoustic canary slots uses the component-wise highest type caps. Each of the eight untyped wiring/G1 slots uses the component-wise higher of those caps and the fixed G1 runtime envelope (96,000 input, 7,000 output, 2,048 per request, 1,700 characters, 240 STT seconds and 240 wall seconds). This covers all 20 ancillary audio slots. The ten prefreeze ancillary text calls are outside the 1,200 forward matrix text calls. The established judge allowance still covers all 3,970 classifications.",
        f'At the pinned prices ($0.05 and $0.40 per million model input/output tokens), total model reservations including the {usd(JUDGE)} judge allowance are {usd(by["llm_nusd"])}. Adding the {usd(CACHE)} caller-cache allowance gives {usd(by["openai_nusd"])} gross OpenAI. Speech uses $0.0092 per STT minute and $0.030 per 1,000 submitted characters with upward integer rounding and the 1.25× reservation factor. Compare these totals to the $60 ordinary model cap, $72 gross OpenAI ceiling, $150 ordinary Deepgram cap and $190 gross Deepgram ceiling. Existing exposure draws on these sources too.',
        "## Sensitivity and earlier headlines",
        f'Including the noncompleted cases with valid meters gives {usd(p["including_noncompleted_sensitivity"]["cost"]["deepgram_nusd"])} Deepgram and {usd(p["including_noncompleted_sensitivity"]["cost"]["openai_nusd"])} OpenAI. A desynchronized or capped call can end early, so including it does not resolve the duration of an uninterrupted success.',
        f'The existing all-row global-maximum method on these journals yields {usd(reference["deepgram_nusd"])} Deepgram and {usd(reference["openai_nusd"])} OpenAI using the existing uniform 2,760-audio forecast formula. The original 13-call run previously produced **$568.03** of full Deepgram reservations and a provisional **$95.36** estimate at 1.25× its observed per-call mean. For the {p["unweighted_audio_runrate_rows"]} trustworthy audio meters in this report, applying the same unweighted mean to 2,760 calls gives {usd(p["unweighted_audio_runrate_nusd"])}. This pilot deliberately includes three longer dev cases. The owner’s $80–120 planning range and a full reservation answer different funding questions.',
        "The following rows were omitted from the proposed caps. Counts and measured dimensions for every type remain in the JSON."])
    omitted=[r for r in data if r not in valid]
    parts.append(table(["Stage","Call","Type","Termination","Receipt issue"],[[r["stage"],r["id"],r["type"],r["termination"],", ".join(r["receipt_issues"]) or "—"] for r in omitted]) if omitted else "All rows qualified.")
    if differences:
        parts.append(table(["Type","Cap changes when all receipt-complete omissions are retained"],differences))
    parts.extend(["## First speech waves",
        "Exact type order is unavailable from the quota-only inputs. With no retries and the ordinary dev-v0 schedule, wave 1 takes 150 of 420 combined-condition calls. Wave 2 can take the other 270 plus 230 clean calls. The low/high figures use the cheapest/most expensive legal type counts for each resource separately. For a known wave, sum the per-call resource price times its actual type count. JSON provides these prices in nanodollars. The judge and cache are independent allocations and are excluded from the conversation-wave figures."])
    parts.append(table(["Wave","Deepgram range","Conversation model range"],[[n,*(f'{usd(p["waves"][k][key][0])}–{usd(p["waves"][k][key][1])}' for k in ("deepgram","llm"))] for n,key in [(150,"first_150_nusd"),(500,"next_500_nusd")]]))
    parts.extend(["## Reproduction","From the project root, run the following read-only command. The JSON includes cohort hashes, exact nanodollar totals, observations and assignments.",
                  "```powershell\n.\\.venv\\Scripts\\python.exe -m runner.type_caps --root .\n```"])
    return "\n\n".join(parts)+"\n"


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",required=True,type=Path)
    parser.add_argument("--original-dry-run",action="store_true",help="Use the original thirteen instead of the final repaired thirteen")
    parser.add_argument("--format",choices=("json","markdown"),default="json")
    args=parser.parse_args()
    import sys
    proposal=report(args.root,original_dry_run=args.original_dry_run)
    output=markdown(proposal) if args.format=="markdown" else json.dumps(proposal,indent=2,sort_keys=True)+"\n"
    sys.stdout.buffer.write(output.encode())
