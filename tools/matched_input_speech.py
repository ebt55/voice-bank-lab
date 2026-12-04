"""Seal public caller WAVs, obtain one Nova transcript per unique clean recording, and settle that isolated window."""

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import shutil
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from battery.audio.cache import NUSD_PER_CHARACTER, OpenAICallerSpeech, SpeechCache, _json_bytes
from battery.audio.conditions import Condition, apply_condition
from battery.audio.pcm import resample
from battery.scenario import audio_nodes
from runner import deepgram_billing as billing
from runner.budget import Bound, Caps, Ledger, ceiling, dollars, speech_cost_nusd
from runner.calibration import select_cases
from runner.journal import run_lock
from runner.prepare_audio import CachedOpenAIVoice, JobReservation, request_for
from runner.speech_lease import project_lock, provider_lease
from runner.waves import balance_amount
from tools.live_receipt_funding import plan_sha256, read, save


ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "docs/evidence/matched-input"
PROTOCOL = PUBLIC / "protocol.json"
REGISTERED = ROOT / "docs/evidence/paired-luna-sizing-review/acoustic/caller-wavs.json"
BATCH = "matched-input-speech-13-v1"
TICKET = BATCH + "/nova"
ALLOCATION = 250_000_000
TOTAL = 2_500_000_000
RATE = 16_000
ENDPOINT = "https://api.in.deepgram.com/v1/listen?model=nova-3&language=multi&smart_format=true&punctuate=true"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def enrolled():
    smoke, dev = select_cases(ROOT)
    cases = smoke + dev
    if len(cases) != 13 or {s["id"] for s in cases} != set(read(REGISTERED)):
        raise ValueError("Expected exactly the thirteen public sizing scenarios")
    return cases


def private_ledger(owner):
    directory = owner / "results"
    local = directory / "local/limits.json"
    if not (directory / ".spend.sqlite").is_file() or not local.is_file():
        raise ValueError("An existing installed credit-only ledger is required")
    limits = read(local)
    permitted = {"llm_cap", "dg_cap", "openai_cap", "caller_cap", "dg_source_cap"}
    if limits.pop("credit_only", False) is not True or set(limits) - permitted or not {"openai_cap","dg_source_cap"} <= set(limits):
        raise ValueError("Installed source decisions must be credit-only")
    return Ledger(directory, calibration=True, **{k: dollars(v) for k, v in limits.items()})


def secret(owner, name):
    for line in (owner / ".env").read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == name and value.strip():
            return value.strip().strip("'\u0022")
    raise ValueError(f"Missing local {name}")


def cache_plan(owner):
    # Only these three public rehearsal caches are candidates for reuse.
    caches = [SpeechCache(owner / ".work" / name, CachedOpenAIVoice())
              for name in ("natural-v2-caller-audio", "canary-caller-audio", "calibration-caller-audio")]
    nodes, requests, paths = {}, {}, {}
    historic = read(REGISTERED)
    for s in enrolled():
        case = nodes[s["id"]] = {}
        for name, node in audio_nodes(s).items():
            req = request_for(s, node)
            key = sha256(_json_bytes(req.identity(CachedOpenAIVoice()))).hexdigest()
            prior = historic[s["id"]][name]
            if key not in requests:
                available = [(c, a) for c in caches if (a := c.find(req)) is not None]
                chosen = next(((c,a) for c,a in available if a.manifest["wav_sha256"] == prior),
                              available[0] if available else None)
                paths[key] = (chosen[0].root / (key+".zip")) if chosen else None
                requests[key] = {"req": req, "existing_wav": chosen[1].manifest["wav_sha256"] if chosen else None}
            case[name] = {"cache_key": key, "authored_text_sha256": sha256(node["say"].encode()).hexdigest(),
                          "historical_wav_sha256": prior, "existing_wav_sha256": requests[key]["existing_wav"]}
    return nodes, requests, paths


def protocol(owner):
    nodes, requests, _ = cache_plan(owner)
    profile = read(ROOT / "agent/paired_luna_profile.json")
    table = profile["type_cap_policy"]["caps_by_type"]
    bounds = [ceiling(True, caps=Caps(**table[s["type"]]), model_id="gpt-6-luna") for s in enrolled()]
    llm, speech = 6*sum(b.llm for b in bounds), 2*sum(b.deepgram for b in bounds)
    caller = sum(len(v["req"].text)*NUSD_PER_CHARACTER for v in requests.values() if not v["existing_wav"])
    if (llm, speech) != (408_186_000, 1_400_750_024) or caller >= ALLOCATION:
        raise ValueError("Prospective resource envelope differs from owner approval")
    result = {"schema": 1, "study": BATCH, "population": "All ten public smoke scripts and three long public dev "
              "scripts from the supported-model sizing cohort. One repeat. No external callers.",
              "comparators": ["v0-frozen","v1-frozen"], "frozen_commit": "f4f8eb3a5c0ffe69a2976c20078e6d8a8d0c0e6c",
              "conditions": ["authored text", "prerecorded Nova clean transcript", "live clean direct PCM"],
              "cases": [s["id"] for s in enrolled()], "nodes": nodes, "unique_wavs": len(requests),
              "pre_recognition": "Identical mono 16 kHz clean PCM sent once per distinct WAV to India Nova-3, multi, "
              "smart_format and punctuate enabled. Streaming conversation STT may produce a different transcription.",
              "outcomes": "Database task grade on all assigned cases, terminal reason, and first differing "
              "tool action or caller branch. Paired diagnostic on familiar public scripts. No hidden generalization claim.",
              "model": "gpt-6-luna", "repeats": 1, "assignments": 78, "llm_first_attempts_nusd": llm,
              "speech_first_attempts_nusd": speech, "source_preparation_limit_nusd": ALLOCATION,
              "new_caller_bound_nusd": caller, "all_in_limit_nusd": TOTAL,
              "conversation_retry_limit_nusd": TOTAL-llm-speech-ALLOCATION}
    result["protocol_sha256"] = plan_sha256(result)
    return result


def verified_protocol():
    doc = read(PROTOCOL)
    bare = {k:v for k,v in doc.items() if k != "protocol_sha256"}
    if doc["protocol_sha256"] != plan_sha256(bare) or doc["all_in_limit_nusd"] != TOTAL:
        raise ValueError("Public enrollment checksum differs")
    return doc


def load_manifest(path):
    doc = read(Path(path))
    plan = verified_protocol()
    if (doc.get("manifest_sha256") != plan_sha256({k:v for k,v in doc.items() if k != "manifest_sha256"})
            or doc.get("protocol_sha256") != plan["protocol_sha256"] or set(doc.get("nodes", {})) != set(plan["nodes"])):
        raise ValueError("Recognized-text manifest is not bound to the signed public enrollment")
    for case, nodes in plan["nodes"].items():
        if set(doc["nodes"][case]) != set(nodes):
            raise ValueError("Incomplete public node coverage")
        for key, registered in nodes.items():
            row = doc["nodes"][case][key]
            if (not isinstance(row.get("transcript"), str) or row["cache_key"] != registered["cache_key"]
                    or row["authored_text_sha256"] != registered["authored_text_sha256"]
                    or any(len(row[k]) != 64 for k in ("source_wav_sha256","transport_pcm_sha256"))):
                raise ValueError("Invalid recognized node")
    return doc


def prepare_cache(owner, plan, ledger, directory):
    nodes, requests, paths = cache_plan(owner)
    if nodes != plan["nodes"]:
        raise ValueError("Source cache changed since enrollment")
    target = owner / ".work/matched-input-public-cache"
    target.mkdir(parents=True, exist_ok=True)
    # The original enrollment counted authored characters. Speech normalization
    # spells out digits before transmission. Preserve the enrolled tickets and
    # reserve the expansion separately before any HTTP request.
    tickets, base, extra = {}, {}, {}
    for k, item in requests.items():
        if item["existing_wav"]:
            continue
        req = item["req"]
        normalized = req.identity(CachedOpenAIVoice())["input"]
        base[k] = Bound(caller_tts=len(req.text) * NUSD_PER_CHARACTER)
        tickets[k] = Bound(caller_tts=len(normalized) * NUSD_PER_CHARACTER)
        extra[k] = Bound(caller_tts=max(0, tickets[k].caller_tts - base[k].caller_tts))
    caller_total = sum(t.caller_tts for t in tickets.values())
    if caller_total >= ALLOCATION:
        raise ValueError("Caller normalization exceeds the source acquisition allocation")
    ledger.reserve(BATCH, [(BATCH+"/caller/"+k,v) for k,v in base.items()]
                   + [(BATCH+"/expansion/"+k,v) for k,v in extra.items() if v.caller_tts])
    admitted = SpeechCache(target, CachedOpenAIVoice())
    assets = {}
    for k, item in requests.items():
        req = item["req"]
        if paths[k] is not None:
            if not (target / (k+".zip")).is_file():
                shutil.copyfile(paths[k], target/(k+".zip"))
        elif not admitted.find(req):
            marker = directory / ("caller-started-"+k+".json")
            if marker.exists():
                prior = read(marker)
                # Under the first implementation a different bound always
                # raised in JobReservation.reserve before opening HTTP.
                if set(prior) != {"utc"} or tickets[k] == base[k]:
                    raise ValueError("Prior uncertain caller synthesis needs receipt reconciliation")
            save(marker, {"utc": now(), "reservation_basis": "normalized"})
            prepaid = JobReservation(tickets[k])
            provider = OpenAICallerSpeech(api_key=secret(owner, "OPENAI_API_KEY"), ledger=prepaid)
            SpeechCache(target, provider).get_or_create(req)
        asset = admitted.find(req)
        if not asset or (item["existing_wav"] and asset.manifest["wav_sha256"] != item["existing_wav"]):
            raise ValueError("Caller asset differs from enrollment")
        if k in tickets:
            if not (directory / ("caller-started-"+k+".json")).exists() or not asset.manifest.get("provider_receipt"):
                raise ValueError("New caller source has no admitted provider receipt")
            ledger.settle(BATCH+"/caller/"+k, Bound(caller_tts=min(base[k].caller_tts, tickets[k].caller_tts)))
            if extra[k].caller_tts:
                ledger.settle(BATCH+"/expansion/"+k, extra[k])
        pcm = resample(apply_condition(asset.pcm, Condition.CLEAN).pcm, RATE)
        assets[k] = (pcm, asset.manifest["wav_sha256"])
    ledger.export()
    return assets, caller_total


def acquire(owner, plan, ledger, directory):
    from battery.audio.cache import _RejectRedirects
    assets, caller_total = prepare_cache(owner, plan, ledger, directory)
    estimate = sum(speech_cost_nusd(ceil(pcm.samples / RATE)+1,0,margin=True) for pcm,_ in assets.values())
    if estimate + caller_total > ALLOCATION:
        raise ValueError("Source acquisition exceeds its ring-fenced reservation")
    ledger.reserve(BATCH, [(TICKET, Bound(deepgram=estimate))])
    opening = directory / "opening.json"
    with project_lock(ledger, exclusive=True):
        if not opening.exists():
            obs = billing.observe_balance(owner)
            if balance_amount(obs)[0] < estimate:
                raise ValueError("The source window cannot fit its full reservation")
            save(opening, obs)
    opener = build_opener(_RejectRedirects())
    for k,(pcm,wav) in assets.items():
        receipt = directory / ("nova-"+k+".json")
        if receipt.exists():
            continue
        marker = directory / ("nova-started-"+k+".json")
        if marker.exists():
            raise ValueError("A previous recognition has uncertain attribution. Reconcile before resubmitting.")
        request = Request(ENDPOINT, data=pcm.wav(), method="POST",
                          headers={"Authorization":"Token "+secret(owner,"DEEPGRAM_API_KEY"),"Content-Type":"audio/wav"})
        with provider_lease(ledger,TICKET):
            save(marker, {"utc": now()})
            try:
                with opener.open(request, timeout=45) as response:
                    payload = json.load(response)
            except HTTPError as exc:
                raise RuntimeError(f"Deepgram source recognition returned HTTP {exc.code}") from None
        meta = payload["metadata"]
        prediction = payload["results"]["channels"][0]["alternatives"][0]["transcript"]
        if not meta.get("request_id") or not isinstance(prediction,str):
            raise ValueError("Incomplete Deepgram recognition receipt")
        save(receipt, {"source_wav_sha256": wav, "transport_pcm_sha256": pcm.digest, "samples":pcm.samples,
                       "transcript": prediction, "provider_seconds":meta["duration"],
                       "request_fingerprint":sha256(meta["request_id"].encode()).hexdigest()})
    if not (directory/"ended.json").exists():
        save(directory/"ended.json", {"utc":now()})
    save(directory/"caller-meter.json", {"authored_estimate_nusd":plan["new_caller_bound_nusd"],
                                         "normalized_synthesis_nusd":caller_total})
    print(json.dumps({"recognized_distinct_wavs":len(assets),"source_bound_nusd":estimate,
                      "new_caller_nusd":caller_total}))


def settle(owner, plan, ledger, directory):
    opening, end = read(directory/"opening.json"), read(directory/"ended.json")["utc"]
    unique = {t["cache_key"] for case in plan["nodes"].values() for t in case.values()}
    receipts = {k:read(directory/("nova-"+k+".json")) for k in unique}
    saved = directory/"settlement.json"
    if saved.is_file():
        record = read(saved)
        if load_manifest(PUBLIC/"recognized.json")["manifest_sha256"] != record["recognition_manifest_sha256"]:
            raise ValueError("Recognition manifest differs from settled source window")
        return record
    with project_lock(ledger, exclusive=True):
        closing = billing.observe_balance(owner)
        usage = billing.observe_usage(owner, opening["utc"], end, include_request_meters=True)
        expected = {r["request_fingerprint"]:r for r in receipts.values()}
        observed = {r["fingerprint"]:r for r in usage.get("request_meters",())}
        reported_padding_seconds = 0
        if observed.keys() < expected.keys():
            # The service timestamps requests on its own clock. Reconcile the
            # widened interval only when the complete set of IDs agrees exactly.
            # Any other request makes the window ineligible for settlement.
            reported_padding_seconds = 90
            margin = timedelta(seconds=reported_padding_seconds)
            start_query = (datetime.fromisoformat(opening["utc"]) - margin).isoformat()
            end_query = (datetime.fromisoformat(end) + margin).isoformat()
            usage = billing.observe_usage(owner, start_query, end_query, include_request_meters=True)
            observed = {r["fingerprint"]:r for r in usage.get("request_meters",())}
        save(directory/"closing.json",closing)
        save(directory/"usage.json",usage)
        actual = balance_amount(opening)[0] - balance_amount(closing)[0]
        if (usage["status"] != "complete" or usage["unexpected_endpoints"] or expected.keys() != observed.keys()
                or len(expected) != len(receipts) or len(observed) != usage.get("requests")
                or usage.get("project_fingerprint") != opening["project_fingerprint"]
                or any(r["endpoint"] != "listen" or r.get("processed_seconds") is None for r in observed.values())):
            raise ValueError("Provider usage has not matched every source request. Reservations remain held.")
        for k,row in observed.items():
            if abs(float(row["processed_seconds"]) - expected[k]["samples"]/RATE) > .12:
                raise ValueError("Recognition duration differs from submitted source samples")
        charged = dollars(Decimal(usage["provider_cost_usd"]))
        tolerance = max(100, len(unique)*10_000)
        if actual <= 0 or abs(actual - charged) > tolerance or opening["project_fingerprint"] != closing["project_fingerprint"]:
            raise ValueError("Posted source billing differs from attributed usage. Reservations remain held.")
        ledger.settle(TICKET,Bound(deepgram=actual))
    ledger.export()
    nodes = {}
    for case, values in plan["nodes"].items():
        nodes[case] = {}
        for name, source in values.items():
            receipt = receipts[source["cache_key"]]
            nodes[case][name] = {"cache_key":source["cache_key"],"authored_text_sha256":source["authored_text_sha256"],
                                 **{key:receipt[key] for key in ("transcript","source_wav_sha256","transport_pcm_sha256")},
                                 "matches_historical_wav":receipt["source_wav_sha256"]==source["historical_wav_sha256"]}
    public = {"schema":1,"protocol_sha256":plan["protocol_sha256"],"nodes":nodes}
    public["manifest_sha256"] = plan_sha256(public)
    save(PUBLIC/"recognized.json", public)
    load_manifest(PUBLIC/"recognized.json")
    record = {"status":"posted","start_utc":opening["utc"],"end_utc":end,"observed_closing_utc":closing["utc"],
              "protocol_sha256":plan["protocol_sha256"],"recognition_manifest_sha256":public["manifest_sha256"],
              "asr_nusd":actual,"caller_synthesis_nusd":read(directory/"caller-meter.json")["normalized_synthesis_nusd"],
              "requests":len(unique),
              "provider_query_padding_seconds":reported_padding_seconds,
              "processed_seconds":usage["actual_processed_seconds"]}
    save(saved,record)
    return record


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("operation",choices=("enroll","acquire","settle","check"))
    p.add_argument("--owner-root",type=Path,default=ROOT)
    p.add_argument("--expect-plan")
    args=p.parse_args()
    if args.operation == "check":
        manifest=load_manifest(PUBLIC/"recognized.json")
        print(json.dumps({"scenarios":len(manifest["nodes"]),"manifest_sha256":manifest["manifest_sha256"]}))
        return
    owner=args.owner_root.resolve(strict=True)
    if args.operation == "enroll":
        PUBLIC.mkdir(parents=True,exist_ok=True)
        doc=protocol(owner)
        if PROTOCOL.exists() and read(PROTOCOL)!=doc:
            raise ValueError("Existing matched-input enrollment differs")
        save(PROTOCOL,doc)
        print(json.dumps({k:doc[k] for k in ("protocol_sha256","unique_wavs","new_caller_bound_nusd","all_in_limit_nusd")}))
        return
    plan=verified_protocol()
    if args.expect_plan!=plan["protocol_sha256"]:
        p.error("Funded operations require the exact enrolled --expect-plan checksum")
    ledger=private_ledger(owner)
    directory=owner/"results/local/matched-input-speech"
    with run_lock(owner/".work/measured-run"), run_lock(directory):
        if args.operation == "acquire":
            acquire(owner,plan,ledger,directory)
        else:
            print(json.dumps(settle(owner,plan,ledger,directory)))


if __name__ == "__main__":
    main()
