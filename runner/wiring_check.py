"""Recheck five diagnosed direct-PCM source faults without changing the calibration sample."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from time import sleep
from types import SimpleNamespace

from agent.model import MODEL_ID, reasoning_effort_for
from bank.bank import _AFFIRMATIVES, _normal_reply
from battery.audio.cache import SpeechCache
from battery.audio.pcm import resample
from battery.scenario import audio_nodes, load_scenario
from runner import deepgram_billing
from runner.budget import MODEL_RATES, BudgetExceeded, MeteredAudioFailure, atomic_lines, attempt_ticket, ceiling, dollars
from runner.calibration import HISTORICAL_AREA, PILOT, active_prompt_sha256, digest, study_profile
from runner.calls import regrade
from runner.journal import run_batch, run_lock
from runner.prepare_audio import CachedOpenAIVoice, request_for
from runner.waves import _settle_records, balance_amount, json_text


ROOT = Path(__file__).resolve().parents[1]
STAGE = "wiring-check"
REFERENCE_RUN = "f097e1292c194b62b07a847e5e0939c9"
TARGETS = {
    87: ("smoke", "smoke-barge-replace-confirmation-after-interruption", "t4"),
    90: ("smoke", "smoke-single-ambiguous-card-clarified", "t4"),
    92: ("smoke", "smoke-single-clarify-dispute-reason", "t5"),
    93: ("smoke", "smoke-single-close-existing-plan", "t3"),
    98: ("dev", "dev-barge-challenge-emi-term-mid-sentence", "t4"),
}
CAPS = replace(PILOT, agent_chars=4066, wall_seconds=360)
BOUND = ceiling(True, caps=CAPS, model_id=MODEL_ID)
RATE = 16_000


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def _canonical(root, relative):
    path = root / relative
    if path.resolve() != path:
        raise ValueError("Wiring check inputs must use the canonical project paths")
    return path


def plan(root):
    expected = {f"{REFERENCE_RUN}-{index}": value for index, value in TARGETS.items()}
    original = _rows(_canonical(root, HISTORICAL_AREA / "recheck-audio/calls.jsonl"))
    references = {row["call_id"]: row for row in original if row["call_id"] in expected}
    if set(references) != expected.keys() or sum(row["call_id"] in expected for row in original) != len(expected):
        raise ValueError("The isolated check requires the five original diagnosed trials")
    profile = study_profile(root, historical=True)
    decision = profile["readback_decision"]
    if not decision or BOUND.llm + BOUND.deepgram != 188_825_000:
        raise ValueError("The approved pilot caps or D3 decision are unavailable")
    prompt_sha = profile["prompt_sha256"]
    cache_dir = _canonical(root, Path(".work/natural-v2-caller-audio"))
    cache = SpeechCache(cache_dir, CachedOpenAIVoice())
    jobs, job_meta, assets = [], {}, {}
    for call_id, (split, name, target) in expected.items():
        ref = references[call_id]
        expected_fields = {"scenario_id":name, "split":split, "seed":1, "scenario_schema":2,
                           "agent_version":"v0", "transport":"direct_pcm", "repeat":1, "condition":"clean",
                           "calibration_stage":"recheck-audio", "origin":"synthetic", "purpose":"prefreeze_calibration",
                           "model_id":MODEL_ID, "reasoning_effort":reasoning_effort_for(MODEL_ID),
                           "caps":asdict(CAPS), "readback_decision":decision}
        if any(ref.get(k) != v for k,v in expected_fields.items()) or ref.get("prompt_sha256") != prompt_sha:
            raise ValueError("An original diagnosed trial differs from the fixed identity")
        case = load_scenario(_canonical(root, Path("battery/scenarios") / split / f"{name}.yaml"))
        if (case["id"], case["split"], case["subject"], case.get("seed", 1), case["expected"]) != (
                name, split, ref["subject"], ref["seed"], ref["expected"]):
            raise ValueError("The current case differs from the archived trial")
        nodes = audio_nodes(case)
        if nodes[target]["intent"] != "confirm":
            raise ValueError("The original affirmative assignment changed")
        signatures = {}
        for node_id, node in nodes.items():
            asset = cache.find(request_for(case, node))
            if asset is None or not asset.manifest["provider_receipt"].get("request_id"):
                raise ValueError("Every possible caller line needs its existing receipted cached WAV")
            signatures[node_id] = {"cache_key":asset.key, "source_wav_sha256":asset.manifest["wav_sha256"],
                                   "transport_pcm_sha256":resample(asset.pcm, RATE).digest}
        for old in ref["audio_sources"]:
            if any(old.get(k) != v for k,v in signatures[old["node"]].items()):
                raise ValueError("The caller cache differs from the original observed audio")
        assets[name] = signatures
        jobs.append((case, "clean", 1))
        job_meta[name] = {"reference_call_id":call_id, "reference_record_sha256":digest(ref),
                          "reference_prompt_sha256":ref["prompt_sha256"], "target_confirm_node":target,
                          "calibration_sample":ref["calibration_sample"], "scenario_sha256":digest(case),
                          "caller_cache_sha256":digest(signatures)}
    config = {"origin":"synthetic", "purpose":"prefreeze_calibration", "calibration_stage":STAGE,
              "scenario_schema":2, "agent_version":"v0", "model_id":MODEL_ID,
              "model_nusd_per_token":list(MODEL_RATES[MODEL_ID]), "reasoning_effort":reasoning_effort_for(MODEL_ID),
              "caps":asdict(CAPS), "wiring_diagnostic_only": True, "readback_decision":decision,
              "pre_d3_code_spoken":False, "post_d3_code_spoken":decision["code_spoken"],
              "reference_run":REFERENCE_RUN, "reference_trials_sha256":digest(references),
              "case_plan_sha256":digest(job_meta),
              "source_wiring_sha256":digest({p:sha256((ROOT / "agent/voice" / p).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                                                for p in ("battery.py", "core.py", "providers.py", "dob_words.py")})}
    return jobs, config, job_meta, assets, cache_dir


def _segment_source(segment, ranges):
    from agent.voice.providers import _SourceIntervals

    socket, submitted = segment["socket_index"], segment["submitted_samples"]
    if type(socket) is not int or not 0 <= socket < len(ranges) or type(submitted) is not int or submitted < 1:
        return None
    ledger = _SourceIntervals()
    ledger.ranges = [(start, min(end, submitted), source) for start, end, source in ranges[socket] if start < submitted]
    words = [SimpleNamespace(start=start, end=end) for start,end in segment["words"]]
    result = SimpleNamespace(start=segment["start"], duration=segment["duration"],
                             channel=SimpleNamespace(alternatives=[SimpleNamespace(words=words)]))
    return ledger.resolve(result)


def review_call(row, signatures):
    if not row.get("expected") or row.get("termination") == "infrastructure":
        return {"call_id":row["call_id"], "reference_call_id":row["reference_call_id"], "proof":"not_observed",
                "task_grade":row["grade"], "termination":row["termination"]}
    issues = []
    if regrade(row) != row["grade"]:
        issues.append("regrade_mismatch")
    if row.get("prompt_sha256") != row["reference_prompt_sha256"]:
        issues.append("prompt_identity_mismatch")
    ranges = row.get("stt_source_ranges_samples", [])
    clips = {item["source_occurrence"]: item for item in row.get("audio_sources", [])}
    source_lengths = Counter()
    for timeline in ranges:
        cursor = 0
        for start, end, source in timeline:
            if start != cursor or end <= start:
                issues.append("noncontiguous_socket_ranges")
            cursor = end
            if type(source) is int:
                source_lengths[source] += end - start
    for source, clip in clips.items():
        match = signatures.get(clip["node"])
        if not match or any(clip.get(key) != value for key,value in match.items()):
            issues.append("caller_clip_digest_mismatch")
        if source_lengths[source] != clip["clip_samples"]:
            issues.append("caller_clip_coverage_incomplete")
    if source_lengths.keys() - clips.keys():
        issues.append("unknown_physical_clip")
    observed_segments = {}
    for s in row.get("stt_source_segments", []):
        source = _segment_source(s, ranges)
        if s["id"] in observed_segments or source != s["source_occurrence"]:
            issues.append("provider_segment_proof_mismatch")
        observed_segments[s["id"]] = source
    callers = {e["seq"]:e for e in row["audit"] if e["kind"] == "caller"}
    proposals = {e["proposal_id"]:e for e in row["audit"] if e["kind"] == "proposal"}
    played = [e for e in row["audit"] if e["kind"] == "played" and e["completed"]]
    truth = {e["seq"]:e for e in row["caller_truth"]}
    confirmations, used_ids, linked = [], set(), set()
    for final in row["caller_finals"]:
        ids = final.get("source_segment_ids", [])
        candidates = {observed_segments.get(i) for i in ids}
        source = next(iter(candidates)) if len(candidates) == 1 else None
        clip = clips.get(source)
        if (not ids or len(set(ids)) != len(ids) or any(i not in observed_segments or i in used_ids for i in ids)
                or final["source_occurrence"] != source or clip is None or final["node"] != clip["node"]):
            issues.append("caller_final_source_unproved")
        used_ids.update(ids)
        seq = final["bank_caller_seq"]
        if seq is None:
            continue
        caller, intent = callers.get(seq), truth.get(seq)
        if (seq in linked or not caller or not intent or caller["source_occurrence"] != source
                or intent["source_occurrence"] != source or intent["node"] != final["node"]
                or caller["input_turn_id"] != final["input_turn_id"]):
            issues.append("bank_caller_link_mismatch")
            continue
        linked.add(seq)
        if not clip or intent["intent"] != "confirm" or _normal_reply(caller["text"]) not in _AFFIRMATIVES:
            continue
        proposal = proposals.get(caller["proposal_id"])
        audibly_completed = None if proposal is None else next((event for event in reversed(played)
            if event["proposal_id"] == proposal["proposal_id"] and event["text"] == proposal["readback"]
            and proposal["seq"] < event["seq"] < seq and event["t_ms"] <= clip["input_start_t_ms"] <= caller["t_ms"]), None)
        if audibly_completed:
            accepted = caller["trusted"] is True and caller["intent"] == "affirmative"
            confirmations.append({"node":clip["node"], "source_occurrence":source, "source_segment_ids":ids,
                                  "played_seq":audibly_completed["seq"], "caller_seq":seq, "accepted":accepted})
            if not accepted:
                issues.append("genuine_post_readback_affirmative_untrusted")
    if linked != callers.keys():
        issues.append("bank_caller_evidence_missing")
    target = [c for c in confirmations if c["node"] == row["target_confirm_node"]]
    summary = "failed" if issues else "verified" if any(c["accepted"] for c in target) else "target_not_observed"
    return {"call_id":row["call_id"], "reference_call_id":row["reference_call_id"], "proof":summary,
            "target_confirm_node":row["target_confirm_node"], "qualifying_confirmations":confirmations,
            "issues":dict(Counter(issues)), "task_grade":row["grade"], "termination":row["termination"]}


def _meters(directory, ledger):
    path = directory / ".run.sqlite"
    if not path.is_file():
        return None, []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as journal:
        batch_id, = journal.execute("SELECT id FROM run").fetchone()
        jobs = list(journal.execute("SELECT id,attempt,state FROM jobs ORDER BY id"))
    attempts = []
    with closing(ledger._db()) as db:
        db.execute("BEGIN")
        reservations = {r[0]:r[1:] for r in db.execute(
            "SELECT ticket,reserved_llm,reserved_dg FROM spend WHERE batch=?", (f"calibration/{batch_id}",))}
        for index, count, state in jobs:
            for n in range(1, count + 1):
                ticket = attempt_ticket(batch_id, index, n)
                path = directory / "meters" / f"{batch_id}-{index+1}-{n}.jsonl"
                meter, = _rows(path) if path.is_file() else [None]
                submitted = db.execute("SELECT seconds,characters,regular,llm,samples FROM speech_submissions WHERE ticket=?",
                                       (ticket,)).fetchone()
                attempts.append({"ticket":ticket, "job":index, "attempt":n, "job_state":state,
                                 "reservation":reservations.pop(ticket, None), "meter":meter, "ledger_submission":submitted})
        for ticket,bound in sorted(reservations.items()):
            attempts.append({"ticket":ticket, "reservation":bound, "job_state":"reserved_unstarted"})
    return f"calibration/{batch_id}", attempts


def compare_billing(opening, closing_read, usage, attempts):
    holds = {"status":"retained", "charges_settled":False}
    before, precision = balance_amount(opening)
    after, other_precision = balance_amount(closing_read)
    if (opening["project_fingerprint"] != closing_read["project_fingerprint"]
            or opening["project_fingerprint"] != usage["project_fingerprint"] or precision != other_precision):
        return {**holds, "reason":"project_or_precision_mismatch"}
    start = datetime.fromisoformat(opening["utc"])
    if (datetime.fromisoformat(usage["start_utc"]) != start
            or not start < datetime.fromisoformat(usage["end_utc"]) <= datetime.fromisoformat(closing_read["utc"])):
        return {**holds, "reason":"billing_interval_mismatch"}
    stt, tts = [], []
    for attempt in attempts:
        if attempt["job_state"] == "reserved_unstarted":
            continue
        units = (attempt.get("meter") or {}).get("speech_billing") or {}
        receipt = attempt.get("ledger_submission")
        if (attempt.get("reservation") != (BOUND.llm, BOUND.deepgram) or units.get("complete") is not True
                or not receipt or tuple(receipt) != (units["rounded_seconds"], units["submitted_tts_characters"],
                    units["regular_nusd"], attempt["meter"]["llm_nusd"], json.dumps(units["samples_per_connection"]))):
            return {**holds, "reason":"attempt_meter_missing_or_uncertain"}
        sockets = units.get("request_meters", {})
        local_stt, local_tts = sockets.get("stt", []), sockets.get("tts", [])
        if (sorted(r["samples"] for r in local_stt) != sorted(units["samples_per_connection"])
                or sum(r["characters"] for r in local_tts) != units["submitted_tts_characters"]):
            return {**holds, "reason":"local_socket_meter_mismatch"}
        stt.extend(local_stt)
        tts.extend(local_tts)
    fingerprints = [r["fingerprint"] for r in stt + tts]
    if not fingerprints or any(not key for key in fingerprints) or len(set(fingerprints)) != len(fingerprints):
        return {**holds, "reason":"missing_or_duplicate_local_request_ids"}
    request_set = sha256("\n".join(sorted(fingerprints)).encode()).hexdigest()
    drop = before - after
    evidence = {"request_set_sha256":request_set, "balance_drop_nusd":drop, "local_stt_sockets":len(stt),
                "local_tts_sockets":len(tts), "provider_cost_usd":usage.get("provider_cost_usd")}
    local_stt = {r["fingerprint"]: r["samples"] for r in stt}
    local_tts = {r["fingerprint"]: r["characters"] for r in tts}
    observed = {}
    cost = Decimal(0)
    pending = usage["status"] != "complete"
    for meter in usage.get("request_meters", []):
        request, kind = meter["fingerprint"], meter["endpoint"]
        if request in observed or (kind == "listen" and request not in local_stt) or (
                kind == "speak" and request not in local_tts) or kind not in ("listen", "speak"):
            return {**holds, **evidence, "reason":"isolated_provider_request_mismatch"}
        observed[request] = kind
        posted = meter.get("provider_cost_usd")
        pending |= posted is None
        if posted is not None:
            billed = Decimal(posted)
            if not billed.is_finite() or billed < 0:
                return {**holds, **evidence, "reason":"invalid_provider_cost"}
            cost += billed
        if kind == "listen":
            seconds = meter.get("processed_seconds")
            pending |= seconds is None
            if seconds is not None and not 0 <= Decimal(seconds) <= Decimal(local_stt[request])/RATE + Decimal(".001"):
                return {**holds, **evidence, "reason":"isolated_provider_stt_meter_mismatch"}
        else:
            chars = meter.get("characters")
            pending |= chars is None
            if chars is not None and chars != local_tts[request]:
                return {**holds, **evidence, "reason":"isolated_provider_tts_meter_mismatch"}
    if pending or set(observed) != set(fingerprints):
        return {**holds, **evidence, "reason":"provider_posting_incomplete"}
    if (usage.get("request_set_sha256") != request_set or usage.get("unexpected_endpoints")
            or usage.get("requests") != len(observed) or Counter(observed.values()) != usage.get("requests_by_endpoint")
            or usage.get("provider_cost_usd") is None or cost != Decimal(usage["provider_cost_usd"])):
        return {**holds, **evidence, "reason":"isolated_provider_totals_mismatch"}
    tolerance = len(observed)*Decimal(".00001") + Decimal(".00000002")
    delta = Decimal(drop)/Decimal(1_000_000_000) - cost
    evidence.update(provider_requests=len(observed), posting_tolerance_usd=str(tolerance))
    if drop >= 0 and (drop == 0 or delta < -tolerance):
        return {**holds, **evidence, "reason":"posted_debit_pending"}
    if not 0 < drop <= sum(a["reservation"][1] for a in attempts if a["job_state"] != "reserved_unstarted") or abs(delta) > tolerance:
        return {**holds, **evidence, "reason":"posted_balance_mismatch"}
    return {**holds, **evidence, "status":"matched_retained"}


def _settlement(ledger, bundle, *, commit=False):
    batch = bundle["batch"]
    if not batch or not batch.startswith("calibration/"):
        return None
    with closing(ledger._db()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS wiring_check_posted
                      (batch TEXT PRIMARY KEY, evidence TEXT NOT NULL, result TEXT NOT NULL)""")
        saved = db.execute("SELECT evidence,result FROM wiring_check_posted WHERE batch=?", (batch,)).fetchone()
        if saved:
            prior = json.loads(saved[0])
            if any(prior.get(key) != json.loads(json_text(value)) for key,value in bundle.items()
                   if key != "match"):
                raise ValueError("Recorded wiring settlement differs from its original evidence")
            matched = compare_billing(prior["opening"],prior["closing"],prior["usage"],bundle["attempts"])
            posted = json.loads(saved[1])
            if (matched != prior["match"] or posted["status"] != "posted"
                    or posted["settled_deepgram_nusd"] != matched.get("balance_drop_nusd")):
                raise ValueError("Recorded wiring settlement cannot be verified")
            return {**prior, "match":posted}
        if not commit or bundle["match"]["status"] != "matched_retained":
            return None
        attempts = bundle["attempts"]
        if ({a.get("job") for a in attempts} != set(range(len(TARGETS)))
                or len({a["ticket"] for a in attempts}) != len(attempts)
                or any(a["job_state"] != "done" for a in attempts)):
            return None
        data = list(db.execute("""SELECT s.ticket,s.reserved_dg,e.regular,e.seconds,e.characters,e.llm,e.samples,
                                  s.dg,s.reserved_llm FROM spend s LEFT JOIN speech_submissions e
                                  ON s.ticket=e.ticket AND e.tariff=? WHERE s.batch=? ORDER BY s.ticket""",
                               (ledger._speech_tariff(),batch)))
        raw = {a["ticket"]:a for a in attempts}
        if {r[0] for r in data} != raw.keys():
            return None
        for ticket, reserved, regular, seconds, chars, llm, samples, charged, reserved_llm in data:
            if ((reserved_llm,reserved,charged) != (BOUND.llm,BOUND.deepgram,BOUND.deepgram)
                    or raw[ticket]["ledger_submission"] != (seconds,chars,regular,llm,samples)):
                return None
        drop = bundle["match"]["balance_drop_nusd"]
        regular = sum(r[2] for r in data)
        if regular <= 0:
            return None
        _settle_records(db, [r[:7] for r in data], drop, regular)
        result = {**bundle["match"], "status":"posted", "charges_settled":True,
                  "settled_deepgram_nusd":drop, "allocated_attempts":len(data)}
        db.execute("INSERT INTO wiring_check_posted VALUES (?,?,?)", (batch, json_text(bundle), json_text(result)))
        db.commit()
        return {**bundle, "match":result}


def _close_window(root, out, ledger, reader, *, polls=21):
    opening, = _rows(out / "opening.jsonl")
    end, = _rows(out / "window-end.jsonl")
    batch, attempts = _meters(out, ledger)
    bundle = {"batch":batch, "opening":opening, "window_end_utc":end["utc"], "attempts":attempts}
    if (posted := _settlement(ledger,bundle)) is not None:
        atomic_lines(out / "billing.jsonl", [posted])
        ledger.export()
        return posted["match"]
    if (out / "billing.jsonl").is_file():
        previous, = _rows(out / "billing.jsonl")
        if any(previous.get(key) != json.loads(json_text(value)) for key,value in bundle.items()):
            raise ValueError("The prior closed billing window differs")
    if not attempts:
        bundle["match"] = {"status":"retained", "reason":"no_dispatched_attempts", "charges_settled":False}
    else:
        for attempt in range(polls):
            try:
                bundle["closing"] = reader.observe_balance(root)
                bundle["usage"] = reader.observe_usage(root, opening["utc"], end["utc"], include_request_meters=True)
                bundle["match"] = compare_billing(opening,bundle["closing"],bundle["usage"],attempts)
                if bundle["match"]["status"] == "matched_retained":
                    posted = _settlement(ledger,bundle,commit=True)
                    if posted is not None:
                        bundle = posted
            except (OSError, ValueError, KeyError, ArithmeticError) as error:
                bundle["match"] = {"status":"retained", "reason":type(error).__name__, "charges_settled":False}
            atomic_lines(out / "billing.jsonl", [bundle])
            if bundle["match"].get("reason") not in ("provider_posting_incomplete", "posted_debit_pending"):
                break
            if attempt < polls-1:
                sleep(15)
    atomic_lines(out / "billing.jsonl", [bundle])
    ledger.export()
    return bundle["match"]


def execute(root, planned, ledger, *, key, speech_key, invoke, reader=deepgram_billing):
    if not ledger.calibration or not key or not speech_key:
        raise ValueError("The wiring check requires the funded shared calibration ledger and credentials")
    jobs, config, metadata, _, cache = planned
    if {row.get("reference_prompt_sha256") for row in metadata.values()} != {active_prompt_sha256()}:
        raise ValueError("The active prompt differs from the original diagnosed trials")
    out = _canonical(root, HISTORICAL_AREA / STAGE)
    with run_lock(root / ".work/calibration-wiring-check"), run_lock(root / ".work/measured-run"):
        if (out / "opening.jsonl").exists() or (out / ".run.sqlite").exists():
            raise ValueError("Keep the original wiring check journal. Use --review or --billing-only for its evidence.")
        opening = reader.observe_balance(root)
        amount, _ = balance_amount(opening)
        if amount < len(jobs) * BOUND.deepgram:
            raise BudgetExceeded("The posted opening balance cannot cover all five first attempts")
        atomic_lines(out / "opening.jsonl", [opening])
        atomic_lines(out / "plan.jsonl", [{**config, "attempt_bound_nusd":asdict(BOUND), "jobs":list(metadata.values())}])

        def work(scenario, meta):
            path = out / "meters" / f"{meta['call_id']}-{meta['attempt']}.jsonl"
            try:
                result, receipt = invoke(scenario, meta, live=True, openai_key=key, deepgram_key=speech_key,
                                         ledger=ledger, output_dir=out, cache_dir=cache)
            except MeteredAudioFailure as fault:
                atomic_lines(path, [{**fault.billing, "call_id":meta["call_id"], "attempt":meta["attempt"],
                                     "outcome":"failed_attempt"}])
                raise
            atomic_lines(path, [{"speech_billing":result.get("speech_billing"), "llm_nusd":result.get("llm_nusd"),
                                 "call_id":meta["call_id"], "attempt":meta["attempt"], "outcome":result["termination"]}])
            return result, receipt

        try:
            count = run_batch(out, jobs, config, ledger, work, lambda _:BOUND, workers=1,
                              job_meta=lambda case:{**metadata[case["id"]], "keep_audio":True})
        finally:
            atomic_lines(out / "window-end.jsonl", [{"utc":datetime.now(timezone.utc).isoformat()}])
            billing = _close_window(root, out, ledger, reader)
    return count, billing


def _review(root, planned):
    _, config, metadata, assets, _ = planned
    out = root / HISTORICAL_AREA / STAGE
    rows = _rows(out / "calls.jsonl")
    seen = set()
    reviewed = []
    for row in rows:
        name = row["scenario_id"]
        if name in seen or any(row.get(key) != value for key,value in {**config, **metadata[name]}.items()):
            raise ValueError("Unexpected or duplicate wiring-check trial")
        reviewed.append(review_call(row, assets[name]))
        seen.add(name)
    atomic_lines(out / "review.jsonl", reviewed)
    return {"planned":len(metadata), "terminal":len(reviewed), "status":dict(Counter(r["proof"] for r in reviewed))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Canonical checkout with the original evidence and shared ledger")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--billing-only", action="store_true", help="Refresh management observations for the existing closed window")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        planned = plan(root)
        if args.review:
            output = _review(root, planned)
        elif args.live or args.billing_only:
            from runner import __main__ as operator
            operator.ROOT = root
            ledger = operator.project_ledger(calibration=True)
            if args.billing_only:
                with run_lock(root / ".work/calibration-wiring-check"), run_lock(root / ".work/measured-run"):
                    output = _close_window(root, root / HISTORICAL_AREA / STAGE, ledger, deepgram_billing)
            else:
                if os.name != "nt":
                    raise ValueError("Run the live check on the native Windows study PC")
                from agent.voice.battery import audio_call
                from pipecat.audio.vad.silero import SileroVADAnalyzer
                from agent.voice.providers import deepgram_services
                SileroVADAnalyzer(sample_rate=RATE)
                deepgram_services("offline-native-preflight", CAPS, track_input_sources=True, capture_source_evidence=True)
                count, billing = execute(root, planned, ledger, key=operator.key_from_local("OPENAI_API_KEY"),
                                         speech_key=operator.key_from_local("DEEPGRAM_API_KEY"), invoke=audio_call)
                output = {"terminal":count, "billing":billing, "review":_review(root, planned)}
        else:
            output = {"planned":len(planned[0]), "attempt_bound_nusd":asdict(BOUND), "stage":STAGE}
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(output, ensure_ascii=True, sort_keys=True))
    review = output.get("review") if args.live else output if args.review else None
    return 2 if review is not None and review["status"] != {"verified":len(TARGETS)} else 0


if __name__ == "__main__":
    raise SystemExit(main())
