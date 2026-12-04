"""Select two synthetic SMS codes per fixture from actual, four-condition Nova-3 observations."""

import argparse
import asyncio
from dataclasses import asdict
from hashlib import sha256
from inspect import getsource
import json
from pathlib import Path
import re
from uuid import uuid4

from bank.fixtures import fixture
from bank.otp import otp_candidate, spoken_digits
from battery.audio.cache import FakeCallerSpeech, NUSD_PER_CHARACTER
from battery.audio.conditions import Condition
from runner.budget import Bound, atomic_lines, speech_cost_nusd
from runner.journal import run_lock
from runner.prepare_audio import CachedOpenAIVoice, request_for

from .calibration import ProbeJournal, ROOT, _load_wav, _rows
from .name_probe import CACHE, SECONDS, WORKERS, run_acoustic_cases
from .providers import DEEPGRAM_REGION, STT_MODEL

DIGITS = {spoken_digits(str(i)):str(i) for i in range(10)}
DIGITS["oh"] = "0"


def digits_from_reply(text):
    reply = re.sub(r"^\s*my\b[\W_]+code\b[\W_]+is\b", "", text, count=1, flags=re.I)
    words = re.findall(r"\w+|[^\w\s.,!?;:()\-–—]", reply.casefold())
    groups = []
    for word in words:
        if re.fullmatch(r"[0-9]+", word):
            groups.append(word)
        elif word in DIGITS:
            groups.append(DIGITS[word])
        else:
            return None
    digits = "".join(groups)
    return digits if len(digits) == 6 else None


def _wave(targets, mode):
    requests, bounds, cases = {}, {}, []
    for subject, issue, attempt in targets:
        code = otp_candidate(subject, issue, attempt)
        asset_key = f"{subject}-{issue}-{attempt}"
        request = request_for({"subject":subject}, {"say":"My code is " + spoken_digits(code) + "."})
        identity = request.identity(CachedOpenAIVoice() if mode == "live" else FakeCallerSpeech())
        requests[asset_key] = request
        bounds[asset_key] = Bound(caller_tts=len(identity["input"]) * NUSD_PER_CHARACTER)
        for condition in Condition:
            step = asset_key + "-" + condition.value
            bounds[step] = Bound(deepgram=speech_cost_nusd(SECONDS, 0, margin=True))
            cases.append({"step":step, "asset_key":asset_key,"subject":subject,"issue":issue,"nomination":attempt,
                          "expected_code":code, "condition":condition.value,"request":identity})
    plan = {"schema":1, "mode":mode, "purpose":"synthetic_otp_recognition","region":DEEPGRAM_REGION,
            "stt_model":STT_MODEL,"smart_format":True,"hints":[],"workers":WORKERS,"noise_seed":3016,
            "prefix_quiet_ms":1000,"suffix_quiet_ms":1000,"vad_onset_ms":300,"vad_endpoint_ms":700,
            "cap_seconds":SECONDS,"nomination_sha256":sha256(getsource(otp_candidate).encode()).hexdigest(),
            "scorer_sha256":sha256(getsource(digits_from_reply).encode()).hexdigest(),
            "pipeline_sha256":{p:sha256((ROOT / p).read_bytes()).hexdigest() for p in
                               ("agent/voice/name_probe.py","agent/voice/calibration.py","agent/voice/core.py","agent/voice/providers.py")},
            "cases":sorted(cases,key=lambda c:list(Condition).index(Condition(c["condition"]))),
            "bounds_nusd":{k:sum(getattr(b,k) for b in bounds.values()) for k in asdict(Bound())}}
    return plan, requests, bounds


def _selected(targets, rows):
    by_key = {(r["subject"],r["issue"],r["nomination"],r["condition"]):r for r in rows}
    if len(by_key) != 4*len(targets) or len(rows) != len(by_key):
        raise ValueError("A code's selection requires one actual observation in each of the four conditions")
    accepted = {}
    remaining = []
    for subject, issue, attempt in targets:
        records = [by_key[(subject,issue,attempt,c.value)] for c in Condition]
        if all(r["passed"] for r in records):
            accepted[(subject,issue)] = {"code":otp_candidate(subject,issue,attempt), "nomination":attempt,
                "stt_request_ids":{r["condition"]:r.get("stt_request_ids") for r in records},
                "wavs":{r["condition"]:r["wav_sha256"] for r in records}}
        else:
            remaining.append((subject,issue,attempt+1))
    return accepted, remaining


async def score_code(case, result, _lane):
    digits = digits_from_reply(result["recognized_text"])
    return {"normalized_digits":digits, "value_matches":digits == case["expected_code"]}


def run(out, cache, ledger=None, caller_key=None, speech_key=None, *, resume=False):
    mode = "live" if ledger else "fixture"
    if ledger and (not ledger.calibration or not caller_key or not speech_key):
        raise ValueError("Live codes require the canonical calibration ledger and both speech credentials")
    targets = [(k,i,1) for k in sorted(fixture()["accounts"]) for i in (1,2)]
    accepted = {}
    with run_lock(out):
        if (out / "wave-01/plan.jsonl").exists() and not resume:
            raise ValueError("Resume the existing code run with --resume")
        wave = 0
        while targets:
            wave += 1
            directory = out / f"wave-{wave:02}"
            plan, requests, bounds = _wave(targets, mode)
            plan["cache"] = str(cache.resolve())
            prior = _rows(directory / "plan.jsonl")
            if prior:
                if len(prior) != 1 or {k:v for k,v in prior[0].items() if k != "batch"} != plan:
                    raise ValueError("Existing code plan differs from the source, enrollment or mode")
                plan = prior[0]
            else:
                plan["batch"] = f"v2-otp-probe-{uuid4().hex}"
                atomic_lines(directory / "plan.jsonl", [plan])
            print(json.dumps({"wave":wave,"candidates":len(targets),"cases":len(plan["cases"]),
                              "maximum_nusd":plan["bounds_nusd"],"plan_sha256":sha256((directory/"plan.jsonl").read_bytes()).hexdigest()}),flush=True)
            try:
                journal = ProbeJournal(directory, plan, bounds, ledger)
                rows = asyncio.run(run_acoustic_cases(journal, plan, requests, cache, caller_key, speech_key, score_code))
            finally:
                if ledger:
                    ledger.export()
            for row in rows:
                _load_wav(directory, row)
            newly_accepted, targets = _selected(targets, rows)
            accepted.update(newly_accepted)
            atomic_lines(out / "progress.jsonl", [{"mode":mode, "wave":wave,"accepted":len(accepted),
                                                  "remaining":len(targets),"next_candidates":targets}])
        codes = {k:[accepted[(k,i)]["code"] for i in (1,2)] for k in sorted(fixture()["accounts"])}
        if len({v for pair in codes.values() for v in pair}) != 100:
            raise ValueError("Expected one hundred distinct accepted codes")
        atomic_lines(out / "accepted-sources.jsonl", [{"subject":k,"issue":i,**r} for (k,i),r in sorted(accepted.items())])
        atomic_lines(out / "codebook.json", [codes])
        return {"waves":wave, "accepted":len(accepted), "mode":mode}


def main(settings=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True,type=Path)
    parser.add_argument("--cache",default=CACHE,type=Path)
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--resume",action="store_true")
    args = parser.parse_args()
    if args.live:
        if settings is None:
            from runner import __main__ as settings
        result = run(args.out,args.cache,settings.project_ledger(calibration=True),
                     settings.key_from_local("OPENAI_API_KEY"),settings.key_from_local("DEEPGRAM_API_KEY"),resume=args.resume)
    else:
        result = run(args.out,args.out/"fixture-cache",resume=args.resume)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
