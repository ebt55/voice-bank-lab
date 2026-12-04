"""Size and pin the Luna release profile from prepaid public v0 text and direct-audio evidence."""

import argparse
from contextlib import closing
from dataclasses import asdict
from math import isfinite
import json
from pathlib import Path
import sqlite3

from runner.budget import Caps, G1_LIFETIME_ATTEMPTS, USD, atomic_lines, attempt_ticket, ceiling, prepaid_ticket, speech_cost_nusd
from runner.calibration import G1_CAPS, PILOT, forecast, miss_dispositions, select_cases
from runner.calls import regrade, text_call
from runner.journal import run_batch, run_lock
from runner.paired_profile import PROFILE, ROOT, file_sha, model_contract
from runner.paired_caps import proposal, validate as validate_luna_caps
from runner.type_caps import assignments, wave_bounds, workload, worst
from runner.paired_public import COHORT, review as review_public
from runner.waves import POLICY
from tools.g1_cards_text import verify_receipts
from tools.live_receipt_funding import check, plan_sha256, read, save
from tools.voice_profile_smokes import observations


AREA = Path("results/local/paired-luna-qualification")
PIN = Path("agent/paired_luna_profile.json")
FIELDS = ("model_id", "reasoning_effort", "provider_api", "store", "prompt_cache_options", "nUSD_per_token",
          "model_nusd_per_token", "paired_model_profile", "readback_decision", "grader_sha256", "baseline_policy_sha256")
SOURCES = ("runner/paired_qualification.py", "runner/paired_frozen.py", "runner/paired_caps.py", "runner/paired.py", "runner/paired_worker.py",
           "runner/__main__.py", "runner/waves.py", "runner/deepgram_billing.py", "runner/speech_lease.py",
           "runner/prepare_audio.py", "runner/postfreeze.py", "runner/type_caps.py", "runner/cap_policy.py",
           "requirements.txt", "requirements-voice.txt")


def shared_runtime(root, contract):
    # The versioned v1 policy is authenticated by its own freeze, independently of baseline sizing.
    sources = {k: v for k, v in contract["source_sha256_lf"].items() if k != "agent/v1.py" and not k.startswith("agent/v1/")}
    sources.update({k: file_sha(root / k) for k in SOURCES})
    from runner.paired_resource_decision import acquisition_controller_hash
    name = "runner/paired_qualification.py"
    sources[name] = acquisition_controller_hash(root / name, sources[name])
    for p in sorted((root / "battery/audio").glob("*.py")):
        sources[p.relative_to(root).as_posix()] = file_sha(p)
    return plan_sha256(sources)


def stage_plan(root, stage, *, waveforms=None):
    smoke, long_dev = select_cases(root)
    contract = model_contract(root)
    cases = long_dev if stage == "long-text" else smoke + long_dev
    condition = "text" if stage == "long-text" else "clean"
    check(stage in ("long-text", "acoustic") and len(smoke) == 10 and len(long_dev) == 3, "Public sizing cases required")
    config = {**{k: contract[k] for k in FIELDS}, "caps": asdict(PILOT), "purpose": "paired_luna_public_calibration",
              "agent_version": "v0", "origin": "synthetic", "stage": stage,
              "shared_runtime_sha256": shared_runtime(root, contract), "case_sha256": plan_sha256(cases),
              "case_ids": [s["id"] for s in cases]}
    if waveforms is not None:
        check(stage == "acoustic" and set(waveforms) == set(config["case_ids"]), "Incorrect public sizing waveform set")
        config["caller_audio_sha256"] = plan_sha256(waveforms)
    return [(s, condition, 1) for s in cases], {**config, "stage_sha256": plan_sha256(config)}


def model_amount(row, seen):
    """Return the LLM debit only for a complete attributable Responses receipt."""
    events, receipts, usage = row.get("model_events", []), row.get("provider_receipts"), row.get("model_usage", {})
    if not isinstance(receipts, list) or len(receipts) != len(events) or usage.get("complete") is not True:
        return None
    if not events:
        return 0 if usage.get("input_tokens") == usage.get("output_tokens") == 0 else None
    raw = {r.get("request_id"): r for r in receipts}
    fields = {"request_id", "response_id", "model_id", "provider_api", "cached_input_tokens", "cache_write_tokens",
              "completed", "usage"}
    ids = [e.get("request_id") for e in events] + [e.get("response_id") for e in events]
    if (len(raw) != len(events) or any(set(r) != fields for r in receipts)
            or any(not isinstance(r, str) or not r for r in ids)
            or any(not r.startswith("resp_") for r in ids[len(events):])
            or len(set(ids)) != len(ids) or seen.intersection(ids)
            or any(e.get("provider_api") != "responses" or type(e.get("cached_input_tokens")) is not int
                   or e["cached_input_tokens"] != 0 or type(e.get("cache_write_tokens")) is not int
                   or e["cache_write_tokens"] != 0 or e["request_id"] not in raw
                   or any(e.get(k) != v for k, v in raw[e["request_id"]].items()) for e in events)):
        return None
    seen.update(ids)
    if (row.get("termination") == "cost_envelope" and events[-1].get("completed") is False
            and events[-1].get("cap_reason") == row.get("cap_reason") in ("completion_length", "wall_time")):
        events = [*events[:-1], {**events[-1], "completed": True}]
    if not verify_receipts(events, usage, model_id="gpt-6-luna", reasoning_effort="none"):
        return None
    return usage["input_tokens"] * 100 + usage["output_tokens"] * 500


def journal_rows(root, stage):
    directory = root / AREA / stage
    path = directory / ".run.sqlite"
    check(path.is_file(), f"Complete the public {stage} qualification")
    waveforms = read(directory / "caller-wavs.json") if stage == "acoustic" else None
    jobs, config = stage_plan(root, stage, waveforms=waveforms)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        saved = db.execute("SELECT id,config FROM run").fetchone()
        check(saved and json.loads(saved[1]) == config, "Luna qualification journal identity differs")
        stored = list(db.execute("SELECT id,plan,state,attempt,record FROM jobs ORDER BY id"))
    check(len(stored) == len(jobs), "Every public sizing case is required")
    rows, tickets = [], set()
    for (i, job_data, state, attempt, record), (case, condition, repeat) in zip(stored, jobs, strict=True):
        check(json.loads(job_data) == [case, condition, repeat] and state == "done" and attempt in (1, 2) and record,
              "Public sizing cohort is incomplete")
        row = json.loads(record)
        check(row.get("scenario_id") == case["id"] and row.get("expected") == case["expected"]
              and row.get("condition") == condition and row.get("agent_version") == "v0"
              and row.get("call_id") == f"{saved[0]}-{i + 1}" and row.get("attempt") == attempt
              and row.get("stage_sha256") == config["stage_sha256"] and regrade(row) == row["grade"],
              "Public qualification row differs from its script, grade or assignment")
        if waveforms:
            check(row.get("caller_audio_sha256") == config["caller_audio_sha256"]
                  and all(waveforms[case["id"]].get(a["node"]) == a["source_wav_sha256"] for a in row["audio_sources"]),
                  "Public acoustic qualification used different caller WAVs")
        rows.append(row)
        tickets.update(attempt_ticket(saved[0], i, n) for n in range(1, attempt + 1))
    return "calibration/" + saved[0], rows, tickets


def collect(root, stage, cache, ledger, keys, *, waveforms=None):
    from runner.speech_lease import project_lock
    from runner import deepgram_billing as billing
    jobs, config = stage_plan(root, stage, waveforms=waveforms)
    out = root / AREA / stage
    out.mkdir(parents=True, exist_ok=True)
    audio = stage == "acoustic"
    if audio:
        from runner.paired_frozen import sealed_wavs
        check(waveforms is not None and sealed_wavs([s for s, _, _ in jobs], cache) == waveforms,
              "The installed public WAV cache differs from its checked plan")
    check(ledger.calibration and 0 < ledger.caps[2] <= 72 * USD, "Existing credit-only calibration ledger required")
    with run_lock(root / ".work/measured-run"):
        if audio:
            manifest = out / "caller-wavs.json"
            check(not manifest.exists() or read(manifest) == waveforms, "Original public acoustic cache changed")
            if not manifest.exists():
                save(manifest, waveforms)
        if audio and not (out / "opening.json").exists():
            check(not (out / ".run.sqlite").is_file(), "The original acoustic opening observation is required")
            with project_lock(ledger, exclusive=True):
                save(out / "opening.json", billing.observe_balance(root))
        def work(case, meta):
            if audio:
                from agent.voice.battery import audio_call
                return audio_call(case, meta, live=True, ledger=ledger, cache_dir=cache, output_dir=out,
                                  openai_key=keys["model"], deepgram_key=keys["speech"])
            return text_call(case, meta, "live", keys["model"], ledger=ledger, provider_api="responses", reasoning_effort="none")
        result = run_batch(out, jobs, config, ledger, work, lambda _: ceiling(audio, caps=PILOT, model_id=config["model_id"]),
                           workers=1)
        if audio and result == len(jobs) and not (out / "ended.json").exists():
            from datetime import datetime, timezone
            save(out / "ended.json", {"utc": datetime.now(timezone.utc).isoformat()})
        return result


def close_acoustic(root, ledger):
    from runner import deepgram_billing as billing
    from runner.speech_lease import project_lock
    from runner.waves import _posted_pilot
    directory = root / AREA / "acoustic"
    batch, _, tickets = journal_rows(root, "acoustic")
    opening = read(directory / "opening.json")
    end = read(directory / "ended.json")["utc"]
    with run_lock(root / ".work/measured-run"), project_lock(ledger, exclusive=True):
        settled = ledger.posted_pilot(batch)
        if settled:
            return settled
        closing_read = billing.observe_balance(root)
        usage = billing.observe_usage(root, opening["utc"], end, include_request_meters=True)
        decision = _posted_pilot(ledger, batch, opening, closing_read, usage, expected=tickets,
                                 window_end_utc=end, api_sources=True)
        save(directory / "billing-decision.json", decision)
        return decision


def metric(row, amount, stage):
    u = row["model_usage"]
    audio = stage == "acoustic"
    meter = row.get("speech_billing", {})
    generated = sum(len(t["text"]) for t in row["transcript"] if t["role"] == "agent")
    check(type(u.get("input_preflight")) is int and u["input_preflight"] >= u["input_tokens"]
          and u.get("request_output") == max(e["usage"]["output_tokens"] for e in row["model_events"]),
          "Model request ceiling observations differ from the provider receipts")
    if audio:
        samples = meter.get("samples_per_connection")
        check(meter.get("complete") and meter.get("sample_rate") == 16000 and isinstance(samples, list) and samples
              and all(type(n) is int and n >= 0 for n in samples), "Complete real speech submissions required")
        seconds = sum((n + 15999) // 16000 for n in samples)
        chars = meter["submitted_tts_characters"]
        check(meter.get("rounded_seconds") == seconds and meter.get("regular_nusd") == speech_cost_nusd(seconds, chars)
              and meter.get("buffered_nusd") == speech_cost_nusd(seconds, chars, margin=True),
              "Acoustic units or tariff differ")
        chars = max(chars, generated)
    else:
        seconds, chars = 0, row["returned_characters"]
        check(chars == generated, "Generated character count differs from the public transcript")
    check(isfinite(row["wall_seconds"]) and row["wall_seconds"] > 0, "Observed duration required")
    return {**{k: u[k] for k in ("input_tokens", "output_tokens", "request_output", "input_preflight")},
            "stage": "paired-audio" if audio else stage, "wall_seconds": row["wall_seconds"],
            "type": row["type"], "mode": "audio" if audio else "text", "id": row["call_id"], "termination": row["termination"],
            "audio_seconds": seconds, "agent_chars": chars, "llm_nusd": amount,
            "buffered_nusd": meter.get("buffered_nusd", 0)}


def checked_smokes(root):
    directory = root / "results/local" / COHORT["smoke"]
    check((directory / "summary.json").is_file(), "Complete the separate public paired Luna smoke qualification")
    report = review_public(directory)
    check(report["complete"] and all(v["held_openai_nusd"] == 0 for v in report["arms"].values()),
          "Complete public same-profile smoke receipts from both arms are required")
    accepted = read(directory / "admission.json")["profile"]["source_sha256_lf"]
    model_sources = model_contract(root)["source_sha256_lf"]
    check(accepted == model_sources, "The paid smoke qualification must use the current common runtime and both policies")
    return directory, report


def luna_forecast(policy, observations, balances, *, reconciled, g1_booked):
    model = policy["model_id"]
    caps = Caps(**worst(policy["caps_by_type"].values()))
    outlook = forecast(caps, balances, observations, reconciled=reconciled, snapshot=model, g1_booked=g1_booked)
    mix = assignments()
    mix["wiring_g1_untyped"]["g1"] = max(0, G1_LIFETIME_ATTEMPTS - g1_booked)
    totals = workload(policy["estimates"], mix, model_id=model)
    # The historical helper priced the supplemental G1 slots on its original snapshot.
    supplement = outlook["g1_supplement"]
    new_g1 = supplement["conversations"] * ceiling(True, caps=G1_CAPS, model_id=model).llm
    delta = new_g1 - supplement["llm_nusd"]
    supplement["llm_nusd"] = new_g1
    def fits(amounts):
        return all(balances[k] is None or amount <= balances[k] for k, amount in amounts.items())
    for name in ("required_nusd", "calibrated_forecast_nusd", "owner_read_forecast_nusd"):
        outlook[name] = {**outlook[name], "llm": outlook[name]["llm"] + delta, "openai": outlook[name]["openai"] + delta}
    outlook["global_ceiling_comparison_nusd"] = outlook["required_nusd"]
    outlook["required_nusd"] = {"llm": totals["llm_nusd"], "openai": totals["openai_nusd"],
                                "deepgram": totals["deepgram_nusd"], "deepgram_source": totals["deepgram_nusd"],
                                "caller_tts": totals["caller_cache_nusd"]}
    outlook["all_future_at_ceiling_fit"] = fits(outlook["required_nusd"])
    outlook["fits"] = fits(outlook["calibrated_forecast_nusd"])
    outlook["owner_read_forecast_fits"] = fits(outlook["owner_read_forecast_nusd"])
    outlook["typed_first_attempts"] = totals
    outlook["typed_dev_wave_bounds"] = wave_bounds(policy["estimates"], model_id=model)
    return outlook


def derive(root, ledger):
    contract = model_contract(root)
    smoke_folder, report = checked_smokes(root)
    smoke = [r for r in observations(smoke_folder / "calls.jsonl") if r["agent_version"] == "v0"]
    batch, acoustic, _ = journal_rows(root, "acoustic")
    _, long_text, _ = journal_rows(root, "long-text")
    posted = ledger.posted_pilot(batch)
    check(posted and posted["status"] in ("posted", "deferred_to_first_measured_wave"), "Reconcile the Luna acoustic sizing bill")
    seen, details = set(), []
    dispositions = miss_dispositions(root)
    selected_dispositions = {}
    with closing(sqlite3.connect(ledger.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for stage, rows in (("smoke", smoke), ("long-text", long_text), ("acoustic", acoustic)):
            for row in rows:
                amount = model_amount(row, seen)
                check(amount is not None and row["model_events"] and row["termination"] not in ("infrastructure", "cost_envelope"),
                      "Operational on-model public v0 sizing evidence required")
                booked = db.execute("SELECT batch,state,llm,reserved_llm FROM spend WHERE ticket=?", (prepaid_ticket(row),)).fetchone()
                if stage == "acoustic":
                    meter = row.get("speech_billing", {})
                    submitted = db.execute("SELECT llm,seconds,characters,samples FROM speech_submissions WHERE ticket=?",
                                           (prepaid_ticket(row),)).fetchone()
                    check(submitted and submitted[:3] == (amount, meter.get("rounded_seconds"), meter.get("submitted_tts_characters"))
                          and json.loads(submitted[3]) == meter.get("samples_per_connection"),
                          "Canonical acoustic submission differs from the observed public row")
                if stage == "acoustic" and posted["status"] == "deferred_to_first_measured_wave":
                    check(booked and booked[0] == batch, "Deferred acoustic model receipt differs")
                else:
                    check(booked and booked[0] == "calibration/" + row["call_id"].rsplit("-", 1)[0]
                          and booked[1] in ("settled", "reconciled") and booked[2] == amount, "Paid public ticket differs")
                if not row["grade"]["passed"]:
                    d = dispositions.get(row["call_id"])
                    check(d and d["kind"] == "agent-behaviour", "Classify each observed v0 sizing miss")
                    selected_dispositions[row["call_id"]] = d
                details.append(metric(row, amount, stage))
    sizing_hash = plan_sha256([*smoke, *long_text, *acoustic])
    cap_policy = proposal(details, batch, sizing_hash)
    limits = worst(cap_policy["caps_by_type"].values())
    outlook = luna_forecast(cap_policy, details, ledger.balances(), reconciled=posted["status"] == "posted",
                            g1_booked=ledger.g1_attempts())
    check(outlook["owner_read_forecast_fits"] and 0 < ledger.caps[2] <= 72 * USD
          and 0 < (ledger.dg_source_cap or 0) <= 190 * USD, "Owner-approved forecast and credit-only limits required")
    config = {**{k: contract[k] for k in FIELDS}, "schema": 1, "caps": limits, "type_cap_policy": cap_policy,
              "speech_policy": POLICY, "reservation_wave_size": None, "paired_luna_acoustic_pilot": batch,
              "shared_runtime_sha256": shared_runtime(root, contract), "smoke_report_sha256": plan_sha256(report),
              "sizing_rows_sha256": sizing_hash,
              "observations": {"v0_smokes": len(smoke), "long_dev_text": len(long_text), "clean_audio": len(acoustic)},
              "miss_dispositions": selected_dispositions, "posted_pilot": posted, "forecast": outlook}
    return {**config, "profile_sha256": plan_sha256(config)}


def frozen_profile(root):
    path = root / PIN
    check(path.is_file(), "Pin the owner-accepted Luna sizing profile before the freezes")
    profile = read(path)
    from runner.paired_resource_decision import require_profile_entitlement
    require_profile_entitlement(root, profile)
    unsigned = dict(profile)
    signature = unsigned.pop("profile_sha256", None)
    contract = model_contract(root)
    check(signature == plan_sha256(unsigned) and profile.get("schema") == 1
          and all(profile.get(k) == contract[k] for k in FIELDS)
          and profile.get("shared_runtime_sha256") == shared_runtime(root, contract)
          and profile.get("observations") == {"v0_smokes": 10, "long_dev_text": 3, "clean_audio": 13}
          and profile.get("speech_policy") == POLICY and profile.get("forecast", {}).get("owner_read_forecast_fits") is True
          and profile["posted_pilot"]["batch"] == profile["paired_luna_acoustic_pilot"]
          and profile["posted_pilot"]["status"] in ("posted", "deferred_to_first_measured_wave"),
          "Frozen Luna profile differs from the accepted on-model qualification")
    policy = profile.get("type_cap_policy")
    check(isinstance(policy, dict), "The seven measured Luna type caps are required")
    validate_luna_caps(policy)
    check(profile["caps"] == worst(policy["caps_by_type"].values()) and
          policy["sizing_rows_sha256"] == profile["sizing_rows_sha256"] and policy["pilot_batch"] == profile["paired_luna_acoustic_pilot"],
          "Frozen Luna type caps do not match the accepted sizing sample")
    return profile


def main(argv=None):
    from runner.paired_resource_decision import reviewed_command
    handled = reviewed_command(ROOT, argv)
    if handled is not None:
        return handled
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "collect", "close", "propose", "approve-caps", "pin", "status"))
    parser.add_argument("--stage", choices=("long-text", "acoustic"), default="acoustic")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--expect-plan")
    parser.add_argument("--owner-accepted", action="store_true")
    args = parser.parse_args(argv)
    if args.live != (args.action == "collect") or args.owner_accepted != (args.action == "pin"):
        parser.error("Collection requires --live. Pinning requires --owner-accepted.")
    jobs, config = stage_plan(ROOT, args.stage)
    waveforms = None
    if args.stage == "acoustic" and args.cache is not None and args.action in ("plan", "collect"):
        from runner.paired_frozen import sealed_wavs
        waveforms = sealed_wavs([s for s, _, _ in jobs], args.cache)
        jobs, config = stage_plan(ROOT, args.stage, waveforms=waveforms)
    if args.action == "status":
        gates = {"public_smoke_summary": (ROOT / "results/local" / COHORT["smoke"] / "summary.json").is_file(),
                 "acoustic_sizing": (ROOT / AREA / "acoustic/.run.sqlite").is_file(),
                 "long_text_sizing": (ROOT / AREA / "long-text/.run.sqlite").is_file(),
                 "frozen_luna_profile": (ROOT / PIN).is_file()}
        if gates["frozen_luna_profile"]:
            gates["profile_sha256"] = frozen_profile(ROOT)["profile_sha256"]
        print(json.dumps(gates))
        return 0
    if args.action == "plan":
        print(json.dumps({"stage": args.stage, "stage_sha256": config["stage_sha256"], "cases": config["case_ids"],
                          "caller_audio_sha256": config.get("caller_audio_sha256"),
                          "requires_cache_for_acquisition_plan": args.stage == "acoustic" and waveforms is None,
                          "bound_nusd_per_attempt": asdict(ceiling(args.stage == "acoustic", caps=PILOT, model_id=config["model_id"]))}))
        return 0
    if args.action == "collect" and (args.expect_plan != config["stage_sha256"] or args.stage == "acoustic" and not args.cache):
        parser.error("Supply the checked stage digest and the sealed public speech cache for acoustic calls")
    if args.action == "collect":
        checked_smokes(ROOT)
        if args.stage == "acoustic":
            journal_rows(ROOT, "long-text")
    from web.check_receipt_model_journey import canonical_ledger
    ledger = canonical_ledger()
    if args.action == "close":
        result = close_acoustic(ROOT, ledger)
    elif args.action == "collect":
        from runner.__main__ import key_from_local
        keys = {"model": key_from_local("OPENAI_API_KEY")}
        if args.stage == "acoustic":
            keys["speech"] = key_from_local("DEEPGRAM_API_KEY")
        result = {"terminal": collect(ROOT, args.stage, args.cache, ledger, keys, waveforms=waveforms), "assigned": len(jobs)}
    elif args.action == "propose":
        profile = derive(ROOT, ledger)
        result = {"profile_sha256": profile["profile_sha256"], "cap_table": profile["type_cap_policy"], "forecast": profile["forecast"]}
    else:
        result = derive(ROOT, ledger)
        check(args.expect_plan == result["profile_sha256"], "Explicitly accept the exact proposed Luna caps and forecast")
        check(not (ROOT / PIN).exists() or read(ROOT / PIN) == result, "Existing signed Luna profile differs")
        atomic_lines(ROOT / PIN, [result])
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
