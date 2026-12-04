"""Pre-freeze calibration, privately journaled outside the measured battery."""

import argparse
from dataclasses import asdict, replace
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from statistics import median

from agent import Agent, ScriptedModel
from agent.model import MODEL_ID, COMPARISON_MODEL, REASONING_EFFORT, reasoning_effort_for
from bank import TOOL_SCHEMAS
from battery.scenario import load_pack
from runner.budget import Bound, Caps, G1_LIFETIME_ATTEMPTS, MODEL_RATES, MAX_SPEECH_CAP, STANDARD_SPEECH_CAP, USD, atomic_lines, ceiling, dollars
from runner.calls import text_call
from runner.journal import run_batch, run_lock


ROOT = Path(__file__).resolve().parents[1]
HISTORICAL_AREA = Path("results/local/calibration-v2")
AREA = Path("results/local/calibration-natural-dob")
PROFILE = Path("agent/study_profile.json")
HISTORICAL_PROFILE = Path("docs/evidence/natural-callers/study-profile-20261120.json")
READBACK_POLICY = Path("docs/evidence/natural-callers/natural-dob/readback-policy.json")
CURRENT_READBACK_POLICY = READBACK_POLICY.with_name("readback-policy-v2.json")
PREVIOUS_READBACK_RECHECK = Path("docs/evidence/natural-callers/bank-readback/recheck-text.jsonl")
READBACK_SCHEMA_DIAGNOSTIC = PREVIOUS_READBACK_RECHECK.with_name("mobile-followup.jsonl")
# Larger starting envelopes allow the pilot to reveal whether the study ceilings truncate.
PILOT = Caps(input_tokens=96_000, output_tokens=7_000, request_output=2048,
             audio_seconds=150, agent_chars=1700, wall_seconds=180)
G1_CAPS = replace(PILOT, audio_seconds=240, wall_seconds=240)
G1_IN_ORIGINAL_FORECAST = 8
STAGES = ("primary", "comparison", "audio")
OPTIONAL_STAGES = ("recheck", "recheck-audio", "fallback-text", "fallback-audio")
RETIREMENT = {MODEL_ID:"2026-12-11", COMPARISON_MODEL:"2027-04-01"}


def select_cases(root):
    smoke = load_pack(root / "battery/scenarios/smoke", "smoke")
    if len(smoke) != 10:
        raise ValueError("Calibration requires all ten smoke fixtures")
    dev = load_pack(root / "battery/scenarios/dev", "dev")
    def length(s):
        return (-len(s["nodes"]), -sum(len(n["say"]) for n in s["nodes"].values()), s["id"])
    chosen = {}
    for s in sorted(dev, key=length):
        chosen.setdefault(s["type"], s)
        if len(chosen) == 3:
            break
    return smoke, list(chosen.values())


class PendingTextSample(ValueError):
    """The acoustic pilot cannot be sized until its candidate has a complete text sample."""


def pilot_caps(root, stage, cases, snapshot):
    if not stage.endswith("audio"):
        return PILOT
    source = "fallback-text" if stage == "fallback-audio" else "primary"
    rows = stage_rows(root, source)
    intended = {(case["id"], case["split"]) for case in cases}
    if len(rows) != len(cases) or {(r.get("scenario_id"), r.get("split")) for r in rows} != intended:
        raise PendingTextSample(f"Acoustic sizing requires all {len(cases)} matching {source} text calls")
    maximum = 0
    for row in rows:
        count = row.get("returned_characters")
        events = row.get("model_events")
        if (type(count) is not int or count < 0 or row.get("scenario_schema") != 2
                or row.get("calibration_stage") != source or row.get("condition") != "text"
                or row.get("purpose") != "prefreeze_calibration" or row.get("origin") != "synthetic"
                or row.get("termination") not in ("completed", "desync", "agent_timeout", "barge_missed")
                or row.get("model_id") != snapshot or not row.get("model_usage", {}).get("complete")
                or not events or not all(e.get("completed") and e.get("request_id") and e.get("model_id") == snapshot
                                         and e.get("reasoning_effort") == reasoning_effort_for(snapshot) for e in events)
                or not isinstance(row.get("transcript"), list)
                or count != sum(len(t["text"]) for t in row["transcript"] if t["role"] == "agent")):
            raise PendingTextSample(f"Acoustic sizing requires measured {source} text and receipts for {row.get('scenario_id')}")
        maximum = max(maximum, count)
    return replace(PILOT, agent_chars=max(PILOT.agent_chars, 2 * maximum), wall_seconds=360)


def stage_plan(root, stage):
    from battery.audio.cache import NUSD_PER_CHARACTER
    from runner.prepare_audio import CachedOpenAIVoice, assets_needed

    smoke, long = select_cases(root)
    snapshot = COMPARISON_MODEL if stage in ("comparison","fallback-text","fallback-audio") else MODEL_ID
    cases = smoke + ([] if stage in ("comparison","recheck") else long)
    caps = pilot_caps(root, stage, cases, snapshot)
    jobs, bounds, assets = [], {}, {}
    if stage.endswith("audio"):
        for i, req in enumerate(assets_needed(cases)):
            identity = req.identity(CachedOpenAIVoice())
            label = f"asset-{i}"
            assets[label] = req
            jobs.append(({"id":label, "type":"asset", "split":"smoke", "subject":"cache",
                          "request":identity}, label, 1))
            bounds[label] = Bound(caller_tts=len(identity["input"])*NUSD_PER_CHARACTER)
    condition = "clean" if stage.endswith("audio") else "text"
    jobs += [(s, condition, 1) for s in cases]
    bounds[condition] = ceiling(stage.endswith("audio"), caps=caps, model_id=snapshot)
    return jobs, bounds, assets, snapshot, caps


def stage_directory(root, stage):
    # The original low-effort comparator journal remains evidence of the rejected requests.
    if stage not in ("primary", "comparison") and (policy := _owner_readback_policy(root)):
        return root / AREA / ("readback-" + digest(policy)) / stage
    return root / AREA / ("comparison-none" if stage == "comparison" else stage)


def active_prompt_sha256():
    return Agent(ScriptedModel([]), None).prompt_sha256


def active_agent_code_sha256(version="v0"):
    """Identify the configured tool loop while preserving the original v0 fingerprint."""
    directory = Path(__file__).resolve().parents[1] / "agent"
    fingerprint = sha256()
    names = ("v0.py", "otp_input.py", "identity_questions.py", "voice/dob_words.py")
    if version == "v1":
        names += ("v1.py", "spoken_input.py", "contact_change.py", "identity_evidence.py", "voice/local_dob.py",
                  "../bank/bank.py", "../bank/receipts.py", "../bank/spoken_session.py")
    elif version != "v0":
        raise ValueError("Unknown agent version")
    for name in names:
        fingerprint.update(name.encode("ascii") + b"\0")
        fingerprint.update((directory / name).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return fingerprint.hexdigest()


def active_tool_schemas_sha256():
    return digest(TOOL_SCHEMAS)


def _owner_readback_policy(root):
    path = root / CURRENT_READBACK_POLICY
    previous_path = root / READBACK_POLICY
    if not path.is_file():
        if previous_path.is_file():
            raise ValueError("The current tool-schema read-back policy is missing")
        return None
    policy = json.loads(path.read_text(encoding="utf-8"))
    deployed = {"model_id": MODEL_ID, "prompt_sha256": active_prompt_sha256(),
                "agent_code_sha256": active_agent_code_sha256()}
    declared = policy.get("deployed", {})
    if any(declared.get(field) != value for field, value in deployed.items()):
        raise ValueError("The owner read-back policy does not match the active model, prompt and agent code")
    if declared.get("tool_schemas_sha256") != active_tool_schemas_sha256():
        raise ValueError("The owner read-back policy does not match the active tool schemas")
    measured = policy.get("measured", {})
    observed = policy.get("observed_d3", {})
    if (policy.get("schema") != 2 or policy.get("code_spoken") is not True
            or observed.get("code_spoken") is not False or observed.get("smokes") != 10
            or observed.get("model_id") != MODEL_ID or measured.get("prompt_sha256") != deployed["prompt_sha256"]
            or not policy.get("owner_authorization") or not policy.get("incident")
            or set(measured.get("stage_sha256", {})) != {"primary", "comparison"}):
        raise ValueError("The owner read-back policy is inconsistent with its measured D3 basis")
    previous = json.loads(previous_path.read_bytes()) if previous_path.is_file() else {}
    provenance = policy.get("predecessor", {})
    if (not previous or provenance.get("source_sha256") != digest(previous) or previous.get("deployed") != deployed
            or any(policy.get(key) != previous.get(key) for key in ("observed_d3", "measured", "owner_authorization", "incident"))):
        raise ValueError("The current read-back policy does not match the recorded predecessor policy")
    for evidence, relative in (("recheck", PREVIOUS_READBACK_RECHECK), ("schema_diagnostic", READBACK_SCHEMA_DIAGNOSTIC)):
        metadata = provenance.get(evidence, {})
        artifact = root / relative
        if (metadata.get("archive") != relative.as_posix() or not artifact.is_file()
                or sha256(artifact.read_bytes()).hexdigest() != metadata.get("sha256")):
            raise ValueError(f"The current read-back policy requires its archived {evidence} evidence")
    return policy


def _applied_readback_decision(policy):
    observed = policy["observed_d3"]
    return {**observed, "code_spoken": policy["code_spoken"], "source_sha256": digest(policy),
            "observed_d3": observed, "owner_override": policy["owner_authorization"],
            "tool_schemas_sha256": policy["deployed"]["tool_schemas_sha256"],
            "predecessor_source_sha256": policy["predecessor"]["source_sha256"]}


def applied_readback_decision(root, measured):
    """Apply the tracked policy to an independently reconstructed D3 measurement."""
    policy = _owner_readback_policy(root)
    if policy is None:
        return measured
    if measured != policy["observed_d3"]:
        raise ValueError("The owner read-back policy does not match the measured D3 decision")
    return _applied_readback_decision(policy)


def run_stage(root, stage, ledger, *, key, speech_key=None):
    from battery.audio.cache import OpenAICallerSpeech, SpeechCache
    from runner.prepare_audio import JobReservation, require_assets

    if stage in ("primary", "comparison") and _owner_readback_policy(root):
        raise ValueError("The owner read-back policy preserves the original text journals. Run the final-wiring recheck.")
    jobs, bounds, assets, snapshot, caps = stage_plan(root, stage)
    out = stage_directory(root,stage)
    cache = root / ".work/natural-v2-caller-audio"
    config = {"origin":"synthetic", "purpose":"prefreeze_calibration", "calibration_stage":stage, "scenario_schema":2,
              "agent_version":"v0", "model_id":snapshot, "reasoning_effort":reasoning_effort_for(snapshot),
              "model_nusd_per_token":list(MODEL_RATES[snapshot]), "caps":asdict(caps),
              "prompt_sha256":active_prompt_sha256(), "agent_code_sha256":active_agent_code_sha256()}
    if stage in ("audio",*OPTIONAL_STAGES):
        decision = recorded_decision(root)
        if not decision:
            raise ValueError("Complete the ten primary text smokes before applying their wiring decision")
        if stage=="recheck" and not decision["code_spoken"]:
            repaired = miss_dispositions(root)
            if not any(repaired.get(r["call_id"],{}).get("kind")=="wiring-fixed"
                       for r in stage_rows(root,"primary") if r.get("split")=="smoke"):
                raise ValueError("A fresh ten-smoke recheck requires a D3 wiring change or a logged wiring repair")
        if stage == "recheck-audio":
            original, repairs = audio_repairs(root)
            cohort = {(scenario['split'], scenario['id']) for scenario, condition, _ in jobs if condition == 'clean'}
            if len(original) != len(cohort) or {(r['split'], r['scenario_id']) for r in original} != cohort or not repairs:
                raise ValueError("The acoustic recheck requires the entire original cohort and a documented wiring repair")
            config['replays_audio_sha256'] = digest(original)
        if stage.startswith("fallback") or stage.endswith("audio"):
            status = candidate_results(root,decision)
            if stage.startswith("fallback"):
                if not status["fallback_eligible"]:
                    raise ValueError("Fallback requires a completed failed primary acceptance and ten passing comparator smokes")
                if stage=="fallback-audio" and not status["fallback"]["operational"]:
                    raise ValueError("Complete the ten final-wiring fallback text smokes before audio calibration")
            elif (not status["primary"]["operational"] or
                  (status["primary"]["requires_recheck"] and status["primary"]["stage"] != "recheck")):
                raise ValueError("Complete the ten final-wiring primary text smokes before audio calibration")
        config["readback_decision"] = decision
    def run(s, meta):
        cond = meta["condition"]
        if cond in assets:
            allowance = JobReservation(bounds[cond])
            service = OpenAICallerSpeech(api_key=key, ledger=allowance)
            asset = SpeechCache(cache, service).get_or_create(assets[cond])
            return {**meta, "purpose":"prefreeze_caller_cache", "key":asset.key, "grade":{"passed":True}}, allowance.spent
        meta["calibration_sample"] = "smoke" if s["split"]=="smoke" else "long_dev_preflight"
        if stage.endswith("audio"):
            from agent.voice.battery import audio_call
            try:
                require_assets([s], cache)
            except ValueError:
                raise RuntimeError("Calibration cache unavailable") from None
            return audio_call(s, meta, live=True, openai_key=key, deepgram_key=speech_key,
                              ledger=ledger, output_dir=out, cache_dir=cache)
        return text_call(s, meta, "live", key, ledger=ledger)
    if not ledger.calibration or not key or (stage.endswith("audio") and not speech_key):
        raise ValueError("Live calibration requires the shared calibration ledger and credentials")
    run_batch(out, jobs, config, ledger, run, bounds.__getitem__, workers=1)
    if stage=="primary":
        save_decision(root)


def readbacks(row):
    """Join proposal -> caller turn -> returned reply and actual playout for that turn."""
    audit = row["audit"]
    agents = [t for t in row["transcript"] if t["role"]=="agent"]
    turn = -1
    matches = []
    for e in audit:
        if e["kind"] == "caller":
            turn += 1
        elif e["kind"] == "proposal":
            answer = agents[turn] if 0 <= turn < len(agents) else None
            played = next((p for p in audit if p["kind"]=="played" and p["seq"]>e["seq"]
                           and p.get("proposal_id")==e["proposal_id"]), None)
            matches.append({"proposal_seq":e["seq"], "returned_exact":None if answer is None else answer["text"]==e["readback"],
                            "played_complete":bool(played and played["completed"]),
                            "played_exact":bool(played and played["completed"] and played["text"]==e["readback"])})
    return matches


def decision_from_rows(rows, smoke_ids):
    rows = [r for r in rows if r["scenario_id"] in smoke_ids and r.get("split")=="smoke"
            and r.get("origin")=="synthetic" and r.get("purpose")=="prefreeze_calibration"
            and r.get("calibration_stage")=="primary" and r.get("scenario_schema")==2 and r.get("model_id")==MODEL_ID
            and r.get("condition")=="text" and r.get("termination") not in (None,"infrastructure","cost_envelope")
            and r.get("model_usage",{}).get("complete") and r.get("model_events")
            and all(e.get("model_id")==MODEL_ID and e.get("reasoning_effort")==REASONING_EFFORT for e in r["model_events"])]
    if len(rows)!=10 or {r["scenario_id"] for r in rows} != smoke_ids:
        return {}
    evidence = [{"call_id":r["call_id"],"scenario_id":r["scenario_id"],"matches":readbacks(r)}
                for r in sorted(rows,key=lambda r:r["scenario_id"])]
    if any(m["returned_exact"] is None for c in evidence for m in c["matches"]):
        return {}
    failed = sum(any(m["returned_exact"] is False for m in c["matches"]) for c in evidence)
    return {"code_spoken":failed>=3, "failed_recitals":failed, "smokes":10,
            "calls_with_proposals":sum(bool(c["matches"]) for c in evidence),
            "source_sha256":sha256(json.dumps(evidence,sort_keys=True).encode()).hexdigest(),
            "model_id":MODEL_ID}


def derive_decision(root):
    rows = stage_rows(root, "primary")
    if not rows:
        return {}
    smoke_ids = {s["id"] for s in load_pack(root/"battery/scenarios/smoke","smoke")}
    return decision_from_rows(rows, smoke_ids)


def save_decision(root):
    decision = derive_decision(root)
    path = root / AREA / "readback-decision.json"
    if decision:
        if path.exists():
            if json.loads(path.read_text(encoding="utf8")) != decision:
                raise ValueError("Recorded readback decision disagrees with primary smoke evidence")
        else:
            atomic_lines(path,[decision])
    return decision


def recorded_decision(root):
    if (root/PROFILE).exists():
        profile = study_profile(root)
        if profile["prompt_sha256"] != active_prompt_sha256():
            raise ValueError("The active prompt does not match the accepted calibration profile")
        if profile.get("agent_code_sha256") != active_agent_code_sha256():
            raise ValueError("The active agent code does not match the accepted calibration profile")
        return profile["readback_decision"]
    path = root / AREA / "readback-decision.json"
    if not path.exists():
        return {}
    raw = path.read_bytes()
    decision = json.loads(raw)
    if not decision or decision!=derive_decision(root):
        raise ValueError("Readback decision no longer matches its observed ten primary calls")
    policy = _owner_readback_policy(root)
    if policy is None:
        return decision
    if decision != policy["observed_d3"] or sha256(raw).hexdigest() != policy["measured"]["decision_file_sha256"]:
        raise ValueError("The owner read-back policy does not match the original D3 decision file")
    if not stage_rows(root, "comparison"):
        raise ValueError("The owner read-back policy requires the original comparator journal")
    return _applied_readback_decision(policy)


def _journal_rows(path, *, expected_sha256=None):
    if not path.is_file():
        return []
    raw = path.read_bytes()
    if expected_sha256 is not None and sha256(raw).hexdigest() != expected_sha256:
        raise ValueError(f"The {path.parent.name} journal does not match the original read-back policy evidence")
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def stage_rows(root, stage):
    policy = _owner_readback_policy(root) if stage in ("primary", "comparison") else None
    measured = policy["measured"] if policy else {}
    rows = _journal_rows(stage_directory(root, stage) / "calls.jsonl",
                         expected_sha256=measured["stage_sha256"][stage] if policy else None)
    conversations = [row for row in rows if row.get("condition") in ("clean", "text")]
    prompt = measured.get("prompt_sha256") if policy else active_prompt_sha256()
    if any(row.get("prompt_sha256") != prompt for row in conversations):
        raise ValueError(f"The {stage} calibration journal does not match the active prompt")
    code = measured.get("agent_code_sha256") if policy else active_agent_code_sha256()
    if any(row.get("agent_code_sha256") != code for row in conversations):
        raise ValueError(f"The {stage} calibration journal does not match the active agent code")
    return rows


def historical_cap_stage_rows(root, stage):
    return _journal_rows(root / HISTORICAL_AREA / stage / "calls.jsonl")


def miss_dispositions(root):
    """Read the two existing evidence tables; each reviewed call needs a class and trace explanation."""
    reviewed = {}
    for name, allowed in (("FAILURES.md", {"agent-behaviour","verification-stage","otp-stage"}),
                          ("V0-CHANGES.md", {"wiring-fixed"})):
        path = root / "docs" / name
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) < 3 or cells[1] not in allowed or not cells[2]:
                continue
            call_id = cells[0].strip("`")
            if call_id in reviewed:
                raise ValueError("A smoke miss has more than one disposition")
            reviewed[call_id] = {"kind":cells[1], "evidence":cells[2]}
    return reviewed


def audio_repairs(root):
    rows = [r for r in stage_rows(root, 'audio') if r.get('condition') == 'clean']
    reviewed = miss_dispositions(root)
    return rows, [r['call_id'] for r in rows if reviewed.get(r['call_id'], {}).get('kind') == 'wiring-fixed']


def _recheck_receipts(rows, prior_rows, model):
    """Bind final-wiring smoke coverage to distinct, reconciled request receipts."""
    prior_ids = {event["request_id"] for row in prior_rows for event in row["model_events"]}
    call_ids = {row["call_id"] for row in prior_rows}
    request_ids = set()
    for row in rows:
        call_id = row.get("call_id")
        if not isinstance(call_id, str) or not call_id or call_id in call_ids:
            return None
        call_ids.add(call_id)
        events = row["model_events"]
        totals = {key: 0 for key in ("input_tokens", "output_tokens")}
        for event in events:
            request = event.get("request_id")
            usage = event.get("usage") or {}
            if (not isinstance(request, str) or not request.strip() or request in prior_ids or request in request_ids
                    or event.get("completed") is not True or event.get("requested_model_id") != model
                    or any(type(usage.get(key)) is not int or usage[key] < 0 for key in totals)):
                return None
            request_ids.add(request)
            for key in totals:
                totals[key] += usage[key]
        measured = row["model_usage"]
        if (measured.get("complete") is not True or any(measured.get(key) != value for key, value in totals.items())
                or measured.get("request_output") != max(event["usage"]["output_tokens"] for event in events)):
            return None
    return {"sample_sha256": digest(rows), "provider_requests": len(request_ids)}


def candidate_results(root, decision):
    ids = {s["id"] for s in load_pack(root/"battery/scenarios/smoke","smoke")}
    reviewed = miss_dispositions(root)
    original = {stage: stage_rows(root, stage) for stage in ("primary", "comparison")}
    def assess(stage, model, wiring):
        rows = original[stage] if stage in original else stage_rows(root, stage)
        samples = [r for r in rows if r.get("scenario_id") in ids and r.get("split")=="smoke"
                   and r.get("origin")=="synthetic" and r.get("purpose")=="prefreeze_calibration"
                   and r.get("condition")=="text" and r.get("calibration_stage")==stage and r.get("model_id")==model
                   and r.get("scenario_schema")==2
                   and r.get("readback_decision",{})==wiring and r.get("model_usage",{}).get("complete")
                   and r.get("model_events") and all(e.get("model_id")==model and e.get("reasoning_effort")==reasoning_effort_for(model)
                                                      for e in r["model_events"])
                   and r.get("termination") in ("completed","desync","agent_timeout","barge_missed")
                   and type(r.get("grade",{}).get("passed")) is bool]
        operational = len(samples)==10 and {r["scenario_id"] for r in samples}==ids
        receipt_evidence = None
        if stage == "recheck" and wiring.get("owner_override") and operational:
            earlier_recheck = _journal_rows(root / PREVIOUS_READBACK_RECHECK)
            receipt_evidence = _recheck_receipts(samples, original["primary"] + original["comparison"] + earlier_recheck, model)
            operational = receipt_evidence is not None
        recorded = {r["call_id"]: r["grade"]["passed"] for r in samples}
        scores, replay = recorded, None
        if operational and stage == "recheck" and any(reviewed.get(cid, {}).get("kind") == "wiring-fixed" for cid in recorded):
            from runner.calls import regrade
            # Replay the entire fixed sample against its original events, consent and DB deltas.
            scores = {r["call_id"]: regrade(r)["passed"] for r in samples}
            changed = {cid: {"recorded": recorded[cid], "regraded": value}
                       for cid, value in scores.items() if value != recorded[cid]}
            replay = {"calls": len(samples), "source_sha256": digest(samples), "changed": changed}
        unreviewed_changes = [cid for cid, value in scores.items() if value and not recorded[cid]
                              and reviewed.get(cid, {}).get("kind") != "wiring-fixed"]
        passes = sum(value is True for value in scores.values())
        misses = [cid for cid, value in scores.items() if not value]
        explained = {cid:reviewed[cid]["evidence"] for cid in misses
                     if reviewed.get(cid,{}).get("kind") == "agent-behaviour"}
        result = {"stage":stage,"operational":operational,"usable_smokes":len(samples),"task_passes":passes,
                "recorded_task_passes":sum(recorded.values()), "grade_replay":replay,
                "unreviewed_changes":unreviewed_changes,
                "passed_ten":operational and passes==10 and not unreviewed_changes,"denominator":10, "miss_ids":misses,
                "agent_misses":explained,"accepted":operational and not unreviewed_changes and len(explained)==len(misses)}
        if stage == "recheck" and wiring.get("owner_override"):
            result["receipt_evidence"] = receipt_evidence
        return result
    repaired_primary = any(reviewed.get(r["call_id"],{}).get("kind")=="wiring-fixed"
                           for r in original["primary"] if r.get("split")=="smoke")
    switched = decision.get("code_spoken") is True or (repaired_primary and bool(stage_rows(root,"recheck")))
    primary = assess("recheck" if switched else "primary",MODEL_ID,decision if switched else {})
    primary["requires_recheck"] = repaired_primary or decision.get("code_spoken") is True
    comparison = assess("comparison",COMPARISON_MODEL,{})
    return {"primary":primary,"comparison":comparison,"fallback":assess("fallback-text",COMPARISON_MODEL,decision),
            "fallback_eligible":primary["operational"] and not primary["accepted"] and comparison["passed_ten"]}


def forecast(caps, balances, observations=None, *, reconciled=False, snapshot=MODEL_ID, g1_booked=0):
    # Remaining two-version plan: 1,200 measured text, 2,640 measured audio, 80 serial,
    # 20 human and 20 ancillary audio. Include judge and complete caller cache allowance.
    booked_in_base = min(G1_IN_ORIGINAL_FORECAST, g1_booked)
    calls, audio = 3960 - booked_in_base, 2760 - booked_in_base
    extra = max(0, G1_LIFETIME_ATTEMPTS - max(G1_IN_ORIGINAL_FORECAST, g1_booked))
    g1 = ceiling(True, caps=G1_CAPS, model_id=MODEL_ID)
    extra_llm, extra_speech = extra*g1.llm, extra*g1.deepgram
    ri,ro = MODEL_RATES[snapshot]
    judge = 3970*(3000*ri+32*ro)
    costs = {"llm":calls*ceiling(caps=caps,model_id=snapshot).llm + judge + extra_llm,
             "deepgram":audio*ceiling(True,caps=caps).deepgram + extra_speech, "caller_tts":dollars("4.50")}
    costs["openai"] = costs["llm"] + costs["caller_tts"]
    costs["deepgram_source"] = costs["deepgram"]
    def fits(estimates):
        return all(balances[k] is None or amount<=balances[k] for k, amount in estimates.items())
    result = {"calls":calls+extra, "audio_calls":audio+extra, "required_nusd":costs, "remaining_nusd":balances,
              "g1_supplement":{"conversations":extra,"llm_nusd":extra_llm,"deepgram_nusd":extra_speech},
              "all_future_at_ceiling_fit":fits(costs), "fits":fits(costs),
              "speech_reconciliation_verified":reconciled}
    if observations:
        # Use the primary smoke + long-dev sample means, including every tool round.
        # Round upward, assume successful sessions and disclose all-ceiling exposure alongside.
        text = [d for d in observations if not d["stage"].endswith("audio")]
        spoken = [d for d in observations if d["stage"].endswith("audio")]
        def mean(rows, key):
            return (sum(i[key] for i in rows)+len(rows)-1)//len(rows)
        llm = 1200*mean(text,"llm_nusd") + audio*mean(spoken,"llm_nusd") + judge + extra_llm
        expected = ({"llm":llm, "deepgram":audio*mean(spoken,"buffered_nusd") + extra_speech,
                     "caller_tts":costs["caller_tts"], "openai":llm+costs["caller_tts"]}
                    if reconciled else dict(costs))
        expected["deepgram_source"] = expected["deepgram"]
        result.update(calibrated_forecast_nusd=expected, fits=fits(expected),
                      text_sample=len(text),audio_sample=len(spoken))
        upper = dollars(120)
        provisional = {"llm":llm,"caller_tts":costs["caller_tts"],"openai":llm+costs["caller_tts"],
                       "deepgram":upper,"deepgram_source":upper}
        result.update(owner_read_forecast_nusd=provisional,owner_read_forecast_fits=fits(provisional),
                      owner_read_speech_range_nusd=[dollars(80),upper])
    return result


def summarize(root, ledger, *, snapshot=MODEL_ID):
    smoke, long = select_cases(root)
    smoke_ids = {s["id"] for s in smoke}
    required = {s["id"] for s in smoke+long}
    stages, comparison, details = {}, {}, []
    maxima = {k:0 for k in asdict(PILOT)}
    readback_calls = {}
    good = True
    decision = recorded_decision(root)
    acceptance = candidate_results(root,decision)
    used_stages = ["primary","comparison"]
    if acceptance["primary"]["stage"]=="recheck":
        used_stages.append("recheck")
    original_audio, repairs = audio_repairs(root)
    original_audio_digest = digest(original_audio) if repairs else None
    final_audio_stage = 'recheck-audio' if repairs else 'audio'
    if snapshot == MODEL_ID:
        used_stages.append('audio')
        if repairs:
            used_stages.append(final_audio_stage)
        measurements = {'primary', 'recheck', final_audio_stage}
    else:
        used_stages.extend(('fallback-text', 'fallback-audio'))
        measurements = {'fallback-text', 'fallback-audio'}
    for stage in used_stages:
        rows = [r for r in stage_rows(root,stage) if r.get("condition") in {"clean","text"}]
        expected = smoke_ids if stage in ("comparison","recheck") else required
        model_id = COMPARISON_MODEL if stage in ("comparison","fallback-text","fallback-audio") else MODEL_ID
        ri,ro = MODEL_RATES[model_id]
        received = {r["scenario_id"] for r in rows}
        complete = len(rows)==len(expected) and received==expected
        for r in rows:
            usage, speech = r.get("model_usage",{}), r.get("speech_billing",{})
            observed = (r.get("origin")=="synthetic" and r.get("purpose")=="prefreeze_calibration"
                        and r.get("termination") not in (None,"infrastructure","cost_envelope")
                        and usage.get("complete") and r.get("model_id")==model_id and r.get("model_events")
                        and all(e.get("model_id")==model_id and e.get("reasoning_effort")==reasoning_effort_for(model_id) for e in r["model_events"])
                        and r.get("readback_decision",{})==({} if stage in ("primary","comparison") else decision)
                        and (not stage.endswith("audio") or speech.get("complete"))
                        and (stage != 'recheck-audio' or r.get('replays_audio_sha256') == original_audio_digest))
            complete = complete and bool(observed)
            if stage in measurements and usage:
                values = {k:usage[k] for k in ("input_tokens","output_tokens","request_output")}
                values.update(wall_seconds=r["wall_seconds"],
                              agent_chars=speech.get("submitted_tts_characters", r.get("returned_characters",0)),
                              audio_seconds=speech.get("rounded_seconds",0))
                for k,v in values.items():
                    maxima[k] = max(maxima[k],v)
                details.append({"stage":stage, "scenario_id":r["scenario_id"], "call_id":r["call_id"],
                                "termination":r["termination"], **values, "input_preflight":usage.get("input_preflight",0),
                                "llm_nusd":usage["input_tokens"]*ri+usage["output_tokens"]*ro,
                                "buffered_nusd":speech.get("buffered_nusd",0)})
            if stage=="primary" and r["scenario_id"] in smoke_ids:
                readback_calls[r["scenario_id"]] = readbacks(r)
        # The comparison is attempted on the same ten calls. A documented unavailable
        # comparator cannot invalidate a passing primary's actual usage measurements.
        historical = snapshot == MODEL_ID and (stage == 'comparison' or (bool(repairs) and stage == 'audio'))
        if stage == "recheck" and decision.get("owner_override"):
            complete = complete and acceptance["primary"]["operational"]
        good = good and (len(rows) == len(expected) and received == expected if historical else complete)
        stages[stage] = {"required":len(expected),"recorded":len(rows),"usable":bool(complete),
                         "task_passes":sum(r["grade"]["passed"] is True for r in rows),
                         "task_grades":{r["scenario_id"]:r["grade"]["passed"] for r in rows}}
        if stage in ("primary","comparison"):
            samples = [r for r in rows if r["scenario_id"] in smoke_ids]
            times = [t["llm_first_token_ms"] for r in samples for t in r.get("latencies",[]) if t.get("llm_first_token_ms") is not None]
            requests = [t for r in samples for t in r.get("model_usage",{}).get("request_first_delta_ms",[])]
            comparison[model_id] = {"passed":sum(r["grade"]["passed"] is True for r in samples), "of":10,
                    "reasoning_effort":reasoning_effort_for(model_id),
                    "recorded":len(samples), "p50_request_first_delta_ms":median(requests) if requests else None,
                    "requests_with_first_delta":len(requests), "p50_turn_first_spoken_token_ms":median(times) if times else None,
                    "turns_with_spoken_token":len(times), "scheduled_retirement":RETIREMENT[model_id],
                    "rates_nusd_per_token":MODEL_RATES[model_id]}
    # A missing proposal provides no evidence of non-verbatim generation. An intentional
    # interruption still has evidence of the returned words and separate incomplete playout.
    failures = sum(any(m["returned_exact"] is False
                       for m in matches) for matches in readback_calls.values())
    caps = Caps(**{k:max(1,ceil(v*2)) for k,v in maxima.items()})
    # API framing guard may exceed the last receipt; ensure that observed request would fit.
    caps = Caps(**{**asdict(caps), "input_tokens":max(caps.input_tokens, max((d["input_preflight"] for d in details), default=0))})
    tariff = ledger.verified_speech_tariff()
    g1_booked = ledger.g1_attempts()
    plan = forecast(caps, ledger.balances(), details, reconciled=bool(tariff),snapshot=snapshot,
                    g1_booked=g1_booked) if good else None
    from runner.cap_policy import PROPOSAL, approved_policy, cost_totals
    if plan and snapshot==MODEL_ID and (root/PROPOSAL).exists():
        policy = approved_policy(root,historical_cap_stage_rows)
        totals = cost_totals(policy, g1_booked=g1_booked)
        plan["global_ceiling_comparison_nusd"] = plan["required_nusd"]
        costs = {"llm":totals["llm_nusd"],"deepgram":totals["deepgram_nusd"],"deepgram_source":totals["deepgram_nusd"],
                 "caller_tts":totals["caller_cache_nusd"],"openai":totals["openai_nusd"]}
        supplement = plan["g1_supplement"]
        for key in ("llm","openai"):
            costs[key] += supplement["llm_nusd"]
        for key in ("deepgram","deepgram_source"):
            costs[key] += supplement["deepgram_nusd"]
        balances = plan["remaining_nusd"]
        fits = all(balances[k] is None or v<=balances[k] for k,v in costs.items())
        plan.update(required_nusd=costs,all_future_at_ceiling_fit=fits,typed_table_sha256=policy["table_sha256"],
                    full_reservation_by_cohort={**totals["cohorts"],"g1_supplement":supplement})
        if not tariff:
            plan.update(calibrated_forecast_nusd=costs,fits=fits)
    return {"schema":1, "selected_long_dev":[s["id"] for s in long], "stages":stages, "primary_model":MODEL_ID,
            "selected_model":snapshot,"candidate_acceptance":acceptance,
            "reasoning_effort":reasoning_effort_for(snapshot), "comparison":comparison, "readback_calls":readback_calls,
            "readback_failures":failures, "readback_smokes_observed":len(readback_calls), "readback_denominator":10,
            "readback_decision":recorded_decision(root), "measurements":details, "maxima":maxima,
            "proposed_caps":asdict(caps) if good else None, "global_forecast":plan,
            "verified_speech_tariff":tariff, "calibration_complete":good,
            "audio_stage_for_caps":final_audio_stage if snapshot==MODEL_ID else 'fallback-audio',
            "original_audio_wiring_repairs":repairs}


def digest(data):
    return sha256(json.dumps(data,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()


def pin_profile(root, ledger, *, wave_size=None, snapshot=MODEL_ID, owner_read_waves=False):
    """Emit a candidate for the owner's clean freeze commit only after observed inputs exist."""
    if (root/PROFILE).exists():
        raise ValueError("A study profile already exists")
    if wave_size is not None and (type(wave_size) is not int or wave_size<1):
        raise ValueError("Reservation wave size must be positive")
    if owner_read_waves and wave_size is not None:
        raise ValueError("Owner-read waves use the 150 and 500 call schedule")
    summary = summarize(root,ledger,snapshot=snapshot)
    accepted = summary["candidate_acceptance"]
    if not (accepted["primary"]["accepted"] if snapshot==MODEL_ID else
            accepted["fallback_eligible"] and accepted["fallback"]["accepted"]):
        raise ValueError("The ten-smoke acceptance requires complete operational evidence and classified agent-behaviour misses")
    gate = "owner_read_forecast_fits" if owner_read_waves else "fits"
    if not (summary["calibration_complete"] and summary["readback_decision"]
            and summary["global_forecast"] and summary["global_forecast"].get(gate)):
        raise ValueError("Complete live calibration and resolve the remaining source/battery forecast before freezing")
    raw = [r for stage in summary["stages"] for r in stage_rows(root,stage)]
    reviews = miss_dispositions(root)
    missed = {r["call_id"] for r in raw if r.get("condition") in ("clean","text")
              and r.get("grade",{}).get("passed") is not True}
    missed.update(accepted["primary" if snapshot==MODEL_ID else "fallback"].get("miss_ids", []))
    if missed - reviews.keys():
        raise ValueError("Classify every prefreeze miss in FAILURES.md or log its repair and rerun in V0-CHANGES.md")
    prompts = {r.get("prompt_sha256") for r in raw if r.get("condition") in ("clean","text")}
    if prompts != {active_prompt_sha256()}:
        raise ValueError("Calibration used inconsistent or missing prompt identities")
    profile = {"schema":1,"scenario_schema":2,"model_id":snapshot,"reasoning_effort":reasoning_effort_for(snapshot),
               "accepted_smokes":accepted["primary" if snapshot==MODEL_ID else "fallback"],
               "miss_dispositions":{cid:reviews[cid] for cid in sorted(missed)},
               "model_nusd_per_token":list(MODEL_RATES[snapshot]),"caps":summary["proposed_caps"],"maxima":summary["maxima"],
               "audio_stage_for_caps":summary['audio_stage_for_caps'],
               "original_audio_wiring_repairs":summary['original_audio_wiring_repairs'],
               "readback_decision":summary["readback_decision"],"calibration_sha256":digest(raw),
               "prompt_sha256":prompts.pop(),"agent_code_sha256":active_agent_code_sha256(),
               "verified_speech_tariff":summary["verified_speech_tariff"],
               "speech_policy":"verified_buffered_estimates" if summary["verified_speech_tariff"] else "retain_all_until_match",
               "reservation_wave_size":wave_size}
    if schema_sha := summary["readback_decision"].get("tool_schemas_sha256"):
        profile["tool_schemas_sha256"] = schema_sha
    if owner_read_waves:
        from runner.waves import POLICY
        from runner.cap_policy import approved_policy
        if ledger.dg_source_cap is None or not 0 < ledger.dg_source_cap <= dollars(190):
            raise ValueError("Verify the authorized credit-only Deepgram source before pinning waves")
        if snapshot!=MODEL_ID:
            raise ValueError("The approved scenario-type caps apply to the primary snapshot")
        table = approved_policy(root,historical_cap_stage_rows)
        profile.update(speech_policy=POLICY,owner_read_speech_range_nusd=[dollars(80),dollars(120)],
                       type_cap_policy=table,posted_pilot=ledger.posted_pilot(table["pilot_batch"]),
                       funding_caps_nusd={"calibration":dollars(8),"llm":ledger.caps[0],"deepgram":ledger.caps[1],
                                          "openai":min(ledger.caps[2],dollars(72)),"deepgram_source":ledger.dg_source_cap})
    profile["profile_sha256"] = digest(profile)
    if owner_read_waves:
        from contextlib import closing
        with closing(ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO owner_policy VALUES(?)",(profile["profile_sha256"],))
            db.execute("INSERT OR IGNORE INTO owner_profile_pilots VALUES(?,?)",(profile["profile_sha256"],table["pilot_batch"]))
            db.commit()
    atomic_lines(root/PROFILE,[profile])
    return profile


def study_profile(root, *, historical=False):
    path = root / (HISTORICAL_PROFILE if historical else PROFILE)
    if not path.is_file():
        raise ValueError("Owner-accepted calibration profile pending")
    data = json.loads(path.read_text(encoding="utf8"))
    if data.get("profile_sha256")!=digest({k:v for k,v in data.items() if k!="profile_sha256"}):
        raise ValueError("Study calibration profile digest mismatch")
    caps = Caps(**data["caps"])
    accepted = data.get("accepted_smokes",{})
    score = accepted.get("task_passes")
    verified_all_pass = score == 10 and accepted.get("passed_ten") is True
    agent_misses = accepted.get("agent_misses",{})
    reviewed = data.get("miss_dispositions",{})
    verified_classified = (type(score) is int and 0 <= score < 10 and accepted.get("operational") is True
            and accepted.get("usable_smokes")==10 and accepted.get("accepted") is True
            and len(agent_misses)==10-score and set(accepted.get("miss_ids",[]))==set(agent_misses)
            and all(evidence and reviewed.get(cid)=={"kind":"agent-behaviour","evidence":evidence}
                    for cid,evidence in agent_misses.items()))
    decision = data["readback_decision"]
    if not historical:
        policy = _owner_readback_policy(root)
        if policy or decision.get("owner_override"):
            receipts = accepted.get("receipt_evidence") or {}
            proof = receipts.get("sample_sha256", "")
            requests = receipts.get("provider_requests")
            if (policy is None or decision != _applied_readback_decision(policy)
                    or any(data.get(field) != value for field, value in policy["deployed"].items())
                    or accepted.get("stage") != "recheck" or accepted.get("accepted") is not True
                    or accepted.get("operational") is not True or accepted.get("usable_smokes") != 10
                    or not isinstance(proof, str) or len(proof) != 64 or any(c not in "0123456789abcdef" for c in proof)
                    or type(requests) is not int or requests < 10):
                raise ValueError("Study profile requires the applied read-back policy and receipted final-wiring smokes")
    from runner.waves import POLICY
    if "type_cap_policy" in data:
        from runner.cap_policy import validate
        validate(data["type_cap_policy"])
        pilot = data.get("posted_pilot")
        if pilot is not None and (not isinstance(pilot,dict) or pilot.get("batch")!=data["type_cap_policy"]["pilot_batch"]
                or pilot.get("status") not in ("posted","deferred_to_first_measured_wave")):
            raise ValueError("Posted pilot does not belong to the approved repaired cohort")
        if data.get("model_id")!=MODEL_ID or data.get("speech_policy")!=POLICY:
            raise ValueError("Typed caps require the approved primary snapshot and posted billing waves")
        ceiling_usd={"calibration":8,"llm":60,"deepgram":190,"openai":72,"deepgram_source":190}
        limits=data.get("funding_caps_nusd",{})
        if set(limits)!=set(ceiling_usd) or any(type(limits[k]) is not int or not 0<limits[k]<=dollars(v)
                                               for k,v in ceiling_usd.items()):
            raise ValueError("Frozen funding caps exceed the approved source or study limits")
    policy_ok = (data.get("speech_policy")==POLICY and data.get("reservation_wave_size") is None
                 and data.get("owner_read_speech_range_nusd")==[dollars(80),dollars(120)])
    if (data.get("schema")!=1 or data.get("scenario_schema")!=2 or data.get("model_id") not in MODEL_RATES
            or data.get("reasoning_effort")!=reasoning_effort_for(data["model_id"])
            or data.get("model_nusd_per_token")!=list(MODEL_RATES[data["model_id"]])
            or not (verified_all_pass or verified_classified) or accepted.get("denominator")!=10
            or not (policy_ok or data.get("speech_policy")==("verified_buffered_estimates" if data.get("verified_speech_tariff") else "retain_all_until_match"))
            or data["readback_decision"]["smokes"]!=10 or set(data["maxima"])!=set(asdict(caps))
            or any(getattr(caps,k)<2*v for k,v in data["maxima"].items())):
        raise ValueError("Study calibration profile is inconsistent")
    return data


def study_caps(root, scenario_type=None):
    from runner.cap_policy import for_type
    return for_type(study_profile(root),scenario_type)


def apply_speech_forecast(root, ledger, summary):
    """Apply Ebin's conditional speech authorization to a complete v2 forecast."""
    projection = summary.get("global_forecast")
    if not summary.get("calibration_complete") or not projection:
        raise ValueError("Complete the natural-caller calibration before applying its speech forecast")
    future = projection.get("calibrated_forecast_nusd", projection["required_nusd"])["deepgram"]
    previous = ledger.caps[1]
    used = previous - ledger.balances()["deepgram"]
    projected = used + future
    result = {"projected_battery_deepgram_nusd":projected, "prior_cap_nusd":previous, "cap_nusd":previous}
    if projected <= STANDARD_SPEECH_CAP or previous >= MAX_SPEECH_CAP:
        return result
    path = root / "results/local/limits.json"
    with run_lock(path.parent / ".source-limits"):
        source = json.loads(path.read_text(encoding="utf-8"))
        ceiling_nusd = min(MAX_SPEECH_CAP, dollars(source.get("dg_source_cap", 0)))
        if source.get("credit_only") is not True or ceiling_nusd <= previous:
            return result
        from decimal import Decimal
        source["dg_cap"] = str(Decimal(ceiling_nusd) / USD)
        atomic_lines(path, [source])
        result["cap_nusd"] = ceiling_nusd
        atomic_lines(root / AREA / "deepgram-cap-amendment.json", [result])
    return result


def main():
    from runner.__main__ import key_from_local, project_ledger
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    sub.add_parser("apply-speech-forecast", help="Apply the owner's conditional Deepgram battery cap after complete calibration")
    plan.add_argument("--stage",choices=STAGES+OPTIONAL_STAGES,help="Budget an individual stage including an optional candidate rerun")
    sources = sub.add_parser("source-credits",help="Record the owner's authorized gross credit-only source budgets in USD")
    sources.add_argument("--openai",required=True)
    sources.add_argument("--deepgram",required=True)
    sources.add_argument("--cash-disabled",action="store_true",required=True)
    run = sub.add_parser("run")
    run.add_argument("stage",choices=STAGES+OPTIONAL_STAGES)
    run.add_argument("--live",action="store_true",required=True)
    sub.add_parser("summarize").add_argument("--fallback",action="store_true")
    pin = sub.add_parser("pin")
    chosen = pin.add_mutually_exclusive_group(required=True)
    chosen.add_argument("--accept-primary",action="store_true")
    chosen.add_argument("--accept-fallback",action="store_true")
    pin.add_argument("--wave-size",type=int,help="Predeclare consecutive full-reservation waves for every measured stage")
    pin.add_argument("--owner-read-waves",action="store_true",help="Pin the approved $80–120 provisional forecast and posted billing windows")
    recon = sub.add_parser("reconcile")
    recon.add_argument("batch", help="Exact calibration/<run-id> in spend.jsonl")
    recon.add_argument("--stage", choices=("audio","recheck-audio","fallback-audio"), default="audio")
    recon.add_argument("--usage-seconds", type=int, help="Isolated usage-page billable STT seconds")
    recon.add_argument("--usage-characters", type=int, help="Isolated usage-page billable TTS characters")
    for field in ("before","after","precision"):
        recon.add_argument("--"+field, required=True)
    recon.add_argument("--isolated-owner-readings",action="store_true",required=True)
    args = parser.parse_args()
    if args.command=="source-credits":
        if any(dollars(x)<0 for x in (args.openai,args.deepgram)):
            parser.error("Source credit amounts must be nonnegative USD")
        path = ROOT/"results/local/limits.json"
        with run_lock(path.parent / ".source-limits"):
            spec = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
            spec.update(openai_cap=args.openai,dg_source_cap=args.deepgram,credit_only=True)
            atomic_lines(path,[spec])
        print("Credit-only source allocations recorded.")
        return
    ledger = project_ledger(calibration=True)
    if args.command=="apply-speech-forecast":
        result = apply_speech_forecast(ROOT, ledger, summarize(ROOT, ledger))
    elif args.command=="plan":
        stages = {}
        for stage in ([args.stage] if args.stage else STAGES):
            try:
                jobs, bounds, _, snapshot, caps = stage_plan(ROOT, stage)
            except PendingTextSample as exc:
                stages[stage] = {"pending":str(exc)}
                continue
            amounts = {k:sum(getattr(bounds[c],k) for _,c,_ in jobs) for k in asdict(Bound())}
            bound = bounds["clean" if stage.endswith("audio") else "text"]
            stages[stage] = {"jobs":len(jobs), "maximum_nusd":amounts, "conversation_maximum_nusd":asdict(bound),
                             "per_conversation_caps":asdict(caps),
                             "model_id":snapshot,"reasoning_effort":reasoning_effort_for(snapshot),
                             "model_nusd_per_token":list(MODEL_RATES[snapshot])}
        ready = [s["maximum_nusd"] for s in stages.values() if "maximum_nusd" in s]
        complete = len(ready) == len(stages)
        total = sum(sum(s.values()) for s in ready)
        balances = ledger.balances()
        oa = sum(s["llm"]+s["caller_tts"] for s in ready)
        dg = sum(s["deepgram"] for s in ready)
        result = {"stages":stages, "total_first_attempts_nusd":total if complete else None, "remaining_nusd":balances,
                  "exposure_nusd":ledger.exposure(), "fits_calibration":total<=balances["calibration"] if complete else None,
                  "fits_authorized_sources":(oa<=balances["openai"] and dg<=balances["deepgram_source"]) if complete else None}
    elif args.command=="run":
        run_stage(ROOT,args.stage,ledger,key=key_from_local("OPENAI_API_KEY"),
                  speech_key=key_from_local("DEEPGRAM_API_KEY") if args.stage.endswith("audio") else None)
        result = {"finished_stage":args.stage,"remaining_nusd":ledger.balances()}
    elif args.command=="pin":
        result = pin_profile(ROOT,ledger,wave_size=args.wave_size,snapshot=COMPARISON_MODEL if args.accept_fallback else MODEL_ID,
                             owner_read_waves=args.owner_read_waves)
    elif args.command=="reconcile":
        result = ledger.reconcile_audio(args.batch,dollars(args.before),dollars(args.after),dollars(args.precision),
                                        journal=stage_directory(ROOT, args.stage), usage_seconds=args.usage_seconds,
                                        usage_characters=args.usage_characters,defer_small=True)
    else:
        result = summarize(ROOT,ledger,snapshot=COMPARISON_MODEL if args.fallback else MODEL_ID)
        atomic_lines(ROOT / AREA / "study.json", [result])
        result = {k:v for k,v in result.items() if k not in ("measurements","readback_calls")}
    print(json.dumps(result,indent=2))


if __name__=="__main__":
    main()
