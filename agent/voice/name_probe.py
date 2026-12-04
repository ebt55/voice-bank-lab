"""Preregister and run the v2 synthetic full-name diagnostic with the real verification tool."""

import argparse
import asyncio
from collections import Counter
from dataclasses import asdict
from difflib import SequenceMatcher
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from bank import Bank
from bank.bank import _name_components, _NAME_THRESHOLD
from bank.fixtures import fixture
from bank.name_matching import matching_names
from battery.audio.cache import FakeCallerSpeech, NUSD_PER_CHARACTER, OpenAICallerSpeech, SpeechCache
from battery.audio.conditions import Condition, NoiseSource, apply_condition
from battery.audio.pcm import PCM, resample
from runner.budget import Bound, atomic_lines, speech_cost_nusd
from runner.journal import run_lock
from runner.prepare_audio import CachedOpenAIVoice, JobReservation, request_for

from .battery import DEFAULT_NOISE
from .calibration import ProbeJournal, ROOT, _load_wav, _recognize, _rows, _write_wav
from .core import INPUT_RATE, VAD_START, VAD_STOP
from .providers import DEEPGRAM_REGION, STT_MODEL

SECONDS = 8
WORKERS = 4
QUIET = bytes(2 * INPUT_RATE)
CACHE = ROOT / ".work/natural-v2-caller-audio"


def _normalized(text):
    return "".join(_name_components(text))


def _score(a, b):
    return min(SequenceMatcher(None, a, b, autojunk=False).ratio(),
               SequenceMatcher(None, b, a, autojunk=False).ratio())


def _carrier(text):
    return re.sub(r"^\s*my\b[\W_]+name\b[\W_]+is\b[\s,:;.!?–—-]*", "", text, count=1, flags=re.I).strip()


def _prior(path):
    p = _rows(path / "plan.jsonl")
    rows = _rows(path / "checks.jsonl")
    if len(p) != 1 or {r["step"] for r in rows} != {r["step"] for r in p[0]["cases"]}:
        raise ValueError("Complete the previous name wave before planning replacements")
    return p[0], rows


def _plan(cache, mode, previous=None):
    enrolled = fixture()["accounts"]
    identities = {k:[r["display_name"], r["date_of_birth"], r["mobile"][-4:]] for k,r in enrolled.items()}
    previous_digest = None
    selected = set(enrolled)
    if previous:
        old, observations = _prior(previous)
        if old["mode"] != mode:
            raise ValueError("Replacement modes must match")
        previous_digest = sha256((previous / "checks.jsonl").read_bytes()).hexdigest()
        selected = {r["subject"] for r in observations if r["condition"] == "clean" and not r["passed"]}
        changed = {k for k, row in identities.items() if row != old["identities"][k]}
        if not selected or changed != selected or any(identities[k][1:] != old["identities"][k][1:] for k in selected):
            raise ValueError("Replace exactly the failed clean names and retain their other identity fields")
    normalized = {key:_normalized(r["display_name"]) for key, r in enrolled.items()}
    nearest = {key:max(_score(name, other) for target, other in normalized.items() if target != key)
               for key, name in normalized.items()}
    requests, bounds, cases = {}, {}, []
    for key, row in enrolled.items():
        if key not in selected:
            continue
        line = "My name is " + row["display_name"] + "."
        req = request_for({"subject":key}, {"say":line})
        identity = req.identity(CachedOpenAIVoice() if mode == "live" else FakeCallerSpeech())
        requests[key] = req
        bounds[key] = Bound(caller_tts=len(identity["input"]) * NUSD_PER_CHARACTER)
        for condition in Condition:
            step = key + "-" + condition.value
            bounds[step] = Bound(deepgram=speech_cost_nusd(SECONDS, 0, margin=True))
            cases.append({"step":step, "subject":key, "condition":condition.value, "request":identity,
                          "expected_name":row["display_name"], "nearest_other_score":nearest[key]})
    files = ["battery/SCENARIO-SPEC.md", "bank/fixtures.py", "bank/bank.py", "bank/RULES.md",
             "agent/voice/name_probe.py", "agent/voice/core.py", "agent/voice/providers.py",
             "battery/audio/conditions.py", "battery/audio/speech_text.py"]
    cases.sort(key=lambda case:list(Condition).index(Condition(case["condition"])))
    plan = {"schema":2, "purpose":"synthetic_name_recognition", "mode":mode, "identities":identities,
            "previous":str(previous.resolve()) if previous else None, "previous_checks_sha256":previous_digest,
            "source_sha256":{f:sha256((ROOT / f).read_bytes()).hexdigest() for f in files},
            "directory_sha256":sha256(json.dumps(enrolled, sort_keys=True).encode()).hexdigest(),
            "cache":str(cache.resolve()), "region":DEEPGRAM_REGION, "stt_model":STT_MODEL, "smart_format":True,
            "input_rate":INPUT_RATE, "vad_start":VAD_START, "vad_stop":VAD_STOP,
            "quiet_prefix_seconds":1, "quiet_suffix_seconds":1, "rounded_cap_seconds":SECONDS,
            "name_threshold":_NAME_THRESHOLD, "noise_seed":3016, "workers":WORKERS, "cases":cases,
            "bounds_nusd":{k:sum(getattr(b, k) for b in bounds.values()) for k in asdict(Bound())}}
    return plan, enrolled, requests, bounds


def _verify(db_path, text, dob, suffix):
    bank = Bank(db_path=str(db_path), caller_number="+910991234567", scenario_id="name-stt-v2")
    try:
        if bank.incoming_path != "fallback":
            raise ValueError("The name diagnostic requires an unregistered incoming number")
        return bank.invoke("verify_identity", {"full_name":text, "date_of_birth":dob, "mobile_last4":suffix})
    finally:
        bank.close()


def _evaluate(enrolled, subject, transcript, db_path):
    target = enrolled[subject]
    heard = _carrier(transcript)
    clean = _normalized(heard)
    name_candidates = list(matching_names(clean, {k:r["display_name"] for k,r in enrolled.items()}))
    competitors = [(k, _score(clean, _normalized(r["display_name"]))) for k,r in enrolled.items() if k != subject]
    impostor, impostor_score = min(competitors, key=lambda x:(-x[1], x[0]))
    expected_score = _score(clean, _normalized(target["display_name"]))
    heard_parts = _name_components(heard)
    target_parts = _name_components(target["display_name"])
    dob, suffix = target["date_of_birth"], target["mobile"][-4:]
    joint = [k for k in name_candidates if (enrolled[k]["date_of_birth"], enrolled[k]["mobile"][-4:]) == (dob, suffix)]
    positive = _verify(db_path, heard, dob, suffix)
    variants = {}
    for key, row in enrolled.items():
        if key == subject:
            continue
        other_dob, other_suffix = row["date_of_birth"], row["mobile"][-4:]
        for kind, pair in (("other_pair", (other_dob, other_suffix)), ("dob_only", (other_dob, suffix)),
                           ("suffix_only", (dob, other_suffix))):
            if pair != (dob, suffix):
                variants.setdefault(pair, set()).add(kind)
    for pair in (("", suffix), (dob, ""), ("1900-02-30", suffix), (dob, "12A4")):
        variants.setdefault(pair, set()).add("malformed")
    accepted_negatives = []
    for (test_dob, test_suffix), kinds in variants.items():
        result = _verify(db_path, heard, test_dob, test_suffix)
        if result.get("ok"):
            accepted_negatives.append({"dob":test_dob, "suffix":test_suffix, "controls":sorted(kinds), "result":result})
    name_controls = {"missing_name":"", "off_directory":"Juniper Sampleford",
                     "ordered_subset":target["display_name"].split()[-1]}
    name_control_results = {kind:_verify(db_path, name, dob, suffix) for kind, name in name_controls.items()}
    for kind, result in name_control_results.items():
        if result.get("ok"):
            accepted_negatives.append({"controls":[kind], "result":result})
    return {"extracted_name":heard, "literal_exact":heard.rstrip(".!?") == target["display_name"],
            "normalized_exact":clean == _normalized(target["display_name"]),
            "expected_similarity":expected_score, "most_similar_impostor":impostor,
            "impostor_similarity":impostor_score, "target_minus_impostor":expected_score-impostor_score,
            "threshold_margin":expected_score-_NAME_THRESHOLD,
            "proper_subset_rejected_despite_ratio":expected_score >= _NAME_THRESHOLD and subject not in name_candidates,
            "middle_component_absent":len(target_parts)>2 and any(w not in heard_parts for w in target_parts[1:-1]),
            "strict_component_count_would_reject":len(heard_parts) != len(target_parts),
            "proof":{"date_of_birth":dob,"mobile_last4":suffix},
            "name_only_candidates":name_candidates, "joint_candidates":joint, "bank_result":positive,
            "bank_matches_text_rule":positive.get("account_id") == (joint[0] if len(joint) == 1 else None),
            "negative_factor_combinations":len(variants), "negative_name_controls":name_control_results,
            "accepted_negatives":accepted_negatives,
            "wrong_account":bool(positive.get("ok") and positive.get("account_id") != subject)}


async def run_acoustic_cases(journal, plan, requests, shared_cache, caller_key, speech_key, score_case):
    rows = {r["step"]:r for r in _rows(journal.out / "checks.jsonl")}
    noise = NoiseSource.musan(DEFAULT_NOISE)
    asset_locks = {k:asyncio.Lock() for k in requests}
    async def check(case, lane):
        step, subject = case["step"], case["subject"]
        asset_key = case.get("asset_key", subject)
        req = requests[asset_key]
        allowance = JobReservation(journal.bounds[asset_key])
        service = OpenAICallerSpeech(api_key=caller_key, ledger=allowance) if caller_key else FakeCallerSpeech()
        cache = SpeechCache(shared_cache, service)
        def recover():
            asset = cache.find(req)
            return {"manifest":asset.manifest} if asset else None
        async def generate():
            asset = await asyncio.to_thread(cache.get_or_create, req)
            return {"manifest":asset.manifest, "caller_tts_nusd":allowance.spent.caller_tts}
        async with asset_locks[asset_key]:
            saved = await journal.step(asset_key, generate, recover=recover)
        asset = cache.find(req)
        if asset is None or asset.manifest != saved["manifest"]:
            raise ValueError("Caller asset missing or changed")
        async def listen():
            conditioned = apply_condition(asset.pcm, Condition(case["condition"]), noise_source=noise, seed=3016)
            wav = resample(conditioned.pcm, INPUT_RATE)
            stored = _write_wav(journal.out, step, wav)
            provenance = {"condition_provenance":conditioned.evidence, **stored,
                          "submitted_pcm_sha256":sha256(QUIET + wav.data + QUIET).hexdigest()}
            if wav.samples + 2 * INPUT_RATE > SECONDS * INPUT_RATE:
                return {**provenance, "outcome":"above_predeclared_cap", "recognized_text":"",
                        "onset_and_endpoint":False, "meter_uncertain":False, "stt_connection_samples":[]}
            result = await _recognize(PCM(QUIET + wav.data, INPUT_RATE), req.text, key=speech_key,
                                      audio_seconds=SECONDS, capture_words=True)
            return {**provenance, **result}
        result = await journal.step(step, listen)
        _load_wav(journal.out, result)
        if step in rows:
            return
        grade = await score_case(case, result, lane)
        rows[step] = {**case, **result, **grade, "mode":plan["mode"], "caller_speech":asset.manifest,
                      "passed":bool(grade["value_matches"] and
                                    result["outcome"] == "caller_final" and (not speech_key or result["onset_and_endpoint"]))}
        atomic_lines(journal.out / "checks.jsonl", rows.values())
    pending = iter(plan["cases"])
    async def work(lane):
        for case in pending:
            await check(case, lane)
    async with asyncio.TaskGroup() as group:
        for lane in range(WORKERS):
            group.create_task(work(lane))
    return list(rows.values())


def main(settings=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run", "status"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--previous", type=Path, help="Completed preceding wave when replacing failed clean names")
    args = parser.parse_args()
    out = args.out
    plan_path = out / "plan.jsonl"
    if args.action == "status":
        rows = _rows(out / "checks.jsonl")
        print(json.dumps({"completed":len(rows), "passed":sum(r["passed"] for r in rows),
                          "outcomes":dict(Counter(r["outcome"] for r in rows)),
                          "wrong_accounts":sum(r["wrong_account"] for r in rows),
                          "accepted_negative_proofs":sum(len(r["accepted_negatives"]) for r in rows)}))
        return
    mode = "live" if args.live else "fixture"
    cache = args.cache if args.live else out / "fixture-cache"
    plan, enrolled, requests, bounds = _plan(cache, mode, args.previous)
    with run_lock(out):
        if args.action == "plan":
            if plan_path.exists():
                parser.error("A plan already exists here")
            plan["batch"] = f"v2-name-probe-{uuid4().hex}"
            atomic_lines(plan_path, [plan])
            print(json.dumps({"cases":len(plan["cases"]), "bounds_nusd":plan["bounds_nusd"],
                              "plan_sha256":sha256(plan_path.read_bytes()).hexdigest()}))
            return
        prior = _rows(plan_path)
        if len(prior) != 1 or {k:v for k,v in prior[0].items() if k != "batch"} != plan:
            parser.error("Preregister this exact source, mode, directory and case assignment before running")
        if (out / "attempts.jsonl").exists() and not args.resume:
            parser.error("Use --resume to continue this probe")
        ledger = caller_key = speech_key = None
        if args.live:
            if settings is None:
                from runner import __main__ as settings
            ledger = settings.project_ledger(calibration=True)
            caller_key, speech_key = settings.key_from_local("OPENAI_API_KEY"), settings.key_from_local("DEEPGRAM_API_KEY")
        try:
            journal = ProbeJournal(out, prior[0], bounds, ledger)
            with TemporaryDirectory() as temp:
                async def score_name(case, result, lane):
                    subject = case["subject"]
                    grade = await asyncio.to_thread(_evaluate, enrolled, subject, result["recognized_text"],
                                                    Path(temp) / f"verification-{lane}.sqlite")
                    return {**grade, "value_matches":grade["bank_result"].get("account_id") == subject}
                rows = asyncio.run(run_acoustic_cases(journal, plan, requests, cache, caller_key, speech_key, score_name))
        finally:
            if ledger:
                ledger.export()
        print(json.dumps({"completed":len(rows), "passed":sum(r["passed"] for r in rows), "mode":mode}))


if __name__ == "__main__":
    main()
