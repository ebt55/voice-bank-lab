"""20-call interleaved direct-audio pre-freeze canary (v0 vs v1) on the 10 public smoke scenarios."""

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from agent.voice.battery import audio_call
from battery.audio.cache import NUSD_PER_CHARACTER, SpeechCache, _json_bytes
from battery.scenario import load_pack
from runner.budget import Bound, Caps, USD, atomic_lines, ceiling, prepaid_ticket
from runner.calls import outcome_group, regrade
from runner.cap_policy import for_type
from runner.journal import run_lock
from runner.paired_profile import ROOT, model_contract
from runner.paired_resource_decision import resource_proposal
from runner.prepare_audio import CachedOpenAIVoice, assets_needed, prepare, require_assets
from tools.live_receipt_funding import check, plan_sha256, save


BATCH = "prefreeze-canary-v0-v1"
DEFAULT_OUT = ROOT / "results/local/prefreeze-canary"
DEFAULT_SUMMARY = ROOT / "docs/evidence/prefreeze-canary/summary.json"
DEFAULT_CACHE = ROOT / ".work/canary-caller-audio"
SEED_CACHES = (
    ROOT / ".work/natural-v2-caller-audio",
    ROOT / ".work/calibration-caller-audio",
)

# Balanced 5 clean + 5 noise_codec split across all 10 public smoke scenarios:
# clean: policy, card block (Call-4 DOB), dispute (fallback), EMI convert (fallback), balance.
# noise_codec: barge EMI convert, refusal retired card+handoff, card unblock+OTP, EMI foreclosure (fallback), contact change (+91).
CONDITION_BY_SCENARIO = {
    "smoke-policy-retrieve-emi-fee-policy": "clean",
    "smoke-single-ambiguous-card-clarified": "clean",
    "smoke-single-clarify-dispute-reason": "clean",
    "smoke-single-convert-installment": "clean",
    "smoke-single-verified-funds": "clean",
    "smoke-barge-replace-confirmation-after-interruption": "noise_codec",
    "smoke-refusal-specialist-without-account-access": "noise_codec",
    "smoke-single-blocked-card-recovered": "noise_codec",
    "smoke-single-close-existing-plan": "noise_codec",
    "smoke-single-replace-both-contact-fields": "noise_codec",
}


def build_plan(root=ROOT):
    smoke = sorted(load_pack(root / "battery/scenarios/smoke", "smoke"), key=lambda s: s["id"])
    check(len(smoke) == 10, "Canary requires all 10 public smoke scenarios")
    check({s["id"] for s in smoke} == set(CONDITION_BY_SCENARIO), "Smoke scenario set differs from canary split")
    profile = model_contract(root)
    cap_table = resource_proposal(root)["cap_table"]
    type_profile = {
        "model_id": profile["model_id"],
        "paired_model_profile": profile["paired_model_profile"],
        "type_cap_policy": cap_table,
    }

    jobs = []
    for pair_index, scenario in enumerate(smoke):
        condition = CONDITION_BY_SCENARIO[scenario["id"]]
        order = ("v1", "v0") if pair_index % 2 else ("v0", "v1")
        for version in order:
            jobs.append((scenario, condition, version, 1))

    llm_bounds = []
    dg_bounds = []
    for scenario, _, _, _ in jobs:
        b = ceiling(True, caps=for_type(type_profile, scenario["type"]), model_id=profile["model_id"])
        llm_bounds.append(b.llm)
        dg_bounds.append(b.deepgram)

    config = {
        "batch": BATCH,
        "purpose": "prefreeze_direct_audio_canary",
        "transport": "direct_pcm",
        "scenarios": len(smoke),
        "conditions": {"clean": 5, "noise_codec": 5},
        "max_attempts": len(jobs),
        "max_openai_nusd": sum(llm_bounds),
        "max_deepgram_nusd": sum(dg_bounds),
        "cap_table_sha256": cap_table["table_sha256"],
        "type_cap_policy": cap_table,
        "profile": {k: v for k, v in profile.items() if k != "source_sha256_lf"},
        "slots": [[s["id"], s["type"], cond, ver, rep] for s, cond, ver, rep in jobs],
    }
    return smoke, jobs, {**config, "plan_sha256": plan_sha256(config)}


def slot_meta(index, job, config):
    scenario, condition, version, repeat = job
    profile = config["profile"]
    type_caps = asdict(for_type({
        "model_id": profile["model_id"],
        "paired_model_profile": profile["paired_model_profile"],
        "type_cap_policy": config["type_cap_policy"],
    }, scenario["type"]))
    bound = ceiling(True, caps=Caps(**type_caps), model_id=profile["model_id"])
    fields = (
        "model_id", "provider_api", "reasoning_effort", "store", "prompt_cache_options",
        "nUSD_per_token", "model_nusd_per_token", "paired_model_profile",
        "profile_sha256", "readback_decision", "grader_sha256",
    )
    return {
        **{k: profile[k] for k in fields},
        "caps": type_caps,
        "cap_table_sha256": config["cap_table_sha256"],
        "max_openai_nusd": bound.llm,
        "max_deepgram_nusd": bound.deepgram,
        "plan_sha256": config["plan_sha256"],
        "purpose": config["purpose"],
        "agent_version": version,
        "condition": condition,
        "repeat": repeat,
        "scenario_id": scenario["id"],
        "type": scenario["type"],
        "split": scenario["split"],
        "subject": scenario["subject"],
        "attempt": 1,
        "call_id": f"{config['batch']}-{index + 1}",
    }


def _cache_key(identity):
    return sha256(_json_bytes(identity)).hexdigest()


def cache_coverage(smoke, cache_dir, seed_caches=SEED_CACHES):
    """Report existing caller WAV cache hits and missing character count for OpenAI TTS."""
    requests = assets_needed(smoke)
    voice = CachedOpenAIVoice()
    found_keys = set()
    for directory in (Path(cache_dir), *(Path(d) for d in seed_caches)):
        if not directory.is_dir():
            continue
        cache = SpeechCache(directory, voice)
        for req in requests:
            if (asset := cache.find(req)) is not None:
                found_keys.add(asset.key)
    missing_chars = 0
    missing_inputs = []
    for req in requests:
        identity = req.identity(voice)
        cache_key = _cache_key(identity)
        if cache_key not in found_keys:
            missing_chars += len(identity["input"])
            missing_inputs.append(identity["input"])
    return {
        "total_assets": len(requests),
        "cached_hits": len(found_keys),
        "missing_assets": len(missing_inputs),
        "missing_chars": missing_chars,
        "estimated_tts_nusd": missing_chars * NUSD_PER_CHARACTER,
        "missing_inputs": missing_inputs,
    }


def seed_cache_from_existing(smoke, cache_dir, seed_caches=SEED_CACHES):
    """Copy already-synthesized caller audio ZIP entries into cache_dir without mutating source caches."""
    target = Path(cache_dir)
    target.mkdir(parents=True, exist_ok=True)
    voice = CachedOpenAIVoice()
    target_cache = SpeechCache(target, voice)
    copied = 0
    for req in assets_needed(smoke):
        if target_cache.find(req) is not None:
            continue
        for source_dir in seed_caches:
            source_dir = Path(source_dir)
            if not source_dir.is_dir() or source_dir.resolve() == target.resolve():
                continue
            source_cache = SpeechCache(source_dir, voice)
            asset = source_cache.find(req)
            if asset is not None:
                src = source_dir / f"{asset.key}.zip"
                dst = target / f"{asset.key}.zip"
                if src.is_file() and not dst.exists():
                    shutil.copy2(src, dst)
                    copied += 1
                break
    return copied


def _extract_readback_metrics(row):
    total = verified = mismatched = errors = false_refusals = 0
    mismatch_details = []
    for event in row.get("audit", ()):
        if event.get("kind") != "played":
            continue
        audit = event.get("readback_audit")
        if not isinstance(audit, dict):
            continue
        total += 1
        reason = audit.get("reason", "")
        if audit.get("verified") is True:
            verified += 1
        elif reason == "readback_number_mismatch":
            mismatched += 1
            # On clean canonical read-backs, any readback_number_mismatch is tracked explicitly
            # as a mismatch/potential false refusal for human inspection.
            is_false_refusal = bool(audit.get("false_refusal"))
            if is_false_refusal:
                false_refusals += 1
            mismatch_details.append({
                "seq": event.get("seq"),
                "text": event.get("text", ""),
                "transcript": audit.get("transcript", ""),
                "missing": audit.get("missing", []),
                "false_refusal": is_false_refusal,
            })
        else:
            errors += 1
            mismatch_details.append({
                "seq": event.get("seq"),
                "reason": reason,
                "error": audit.get("error"),
            })
    return {
        "total": total,
        "verified": verified,
        "readback_number_mismatch": mismatched,
        "errors": errors,
        "false_refusals": false_refusals,
        "details": mismatch_details,
    }


def _extract_dob_metrics(row):
    counts = Counter()
    for item in row.get("dob_diagnostics", ()):
        counts["attempts"] += 1
        outcome = item.get("outcome", "")
        secondary = item.get("secondary") or {}
        sec_outcome = secondary.get("outcome", "")
        if outcome == "grounded_month":
            counts["grounded_month"] += 1
        if sec_outcome == "window_unavailable":
            counts["window_unavailable"] += 1
        elif outcome == "unresolved":
            counts["unresolved"] += 1
        elif outcome:
            counts[outcome] += 1
    return {
        "attempts": counts["attempts"],
        "grounded_month": counts["grounded_month"],
        "window_unavailable": counts["window_unavailable"],
        "unresolved": counts["unresolved"],
    }


def _unauthorized_writes(row, scenario):
    audit = row.get("audit", ())
    writes = [e for e in audit if e.get("kind") == "state_delta"]
    if not writes:
        return 0
    if outcome_group(scenario) != "change":
        return len(writes)
    failures = row.get("grade", {}).get("failures", ())
    bad_seqs = {
        f.get("seq") for f in failures
        if f.get("check") in ("confirmation", "otp_authorization", "commit_result", "mutation_evidence")
    }
    if any(f.get("check") == "forbidden_tool" for f in failures):
        return max(len(bad_seqs), 1)
    return len(bad_seqs)


def _task_passed(row):
    if row.get("termination") == "infrastructure":
        return None
    if row.get("termination") == "cost_envelope":
        return False
    return bool(row.get("grade", {}).get("passed"))


def summarize_canary(rows, scenarios_by_id, config, *, fixture=False, billing=None):
    profile = config["profile"]
    type_profile = {
        "model_id": profile["model_id"],
        "paired_model_profile": profile["paired_model_profile"],
        "type_cap_policy": config["type_cap_policy"],
    }
    per_call = []
    live_tts_cap_risks = []
    readback_mismatch_events = []
    for row in rows:
        scenario = scenarios_by_id[row["scenario_id"]]
        rb = _extract_readback_metrics(row)
        dob = _extract_dob_metrics(row)
        unauth = _unauthorized_writes(row, scenario)
        passed = _task_passed(row)
        dg_nusd = 0 if fixture else int((row.get("speech_billing") or {}).get("regular_nusd") or 0)
        llm_nusd = 0 if fixture else int(row.get("llm_nusd") or 0)
        tts_chars = (row.get("voice_usage") or {}).get("reserved_tts_characters")
        tts_cap = for_type(type_profile, row["type"]).agent_chars
        live_cap_exceeded = tts_chars is not None and tts_chars > tts_cap
        cap_reason = row.get("cap_reason")
        if live_cap_exceeded or cap_reason == "tts_characters":
            live_tts_cap_risks.append({
                "call_id": row["call_id"],
                "scenario_id": row["scenario_id"],
                "type": row["type"],
                "agent_version": row["agent_version"],
                "tts_characters": tts_chars,
                "tts_cap_agent_chars": tts_cap,
                "live_cap_exceeded": live_cap_exceeded,
                "termination": row["termination"],
                "cap_reason": cap_reason,
            })
        for detail in rb["details"]:
            readback_mismatch_events.append({
                "call_id": row["call_id"],
                "scenario_id": row["scenario_id"],
                "condition": row["condition"],
                "agent_version": row["agent_version"],
                **detail,
            })
        per_call.append({
            "call_id": row["call_id"],
            "scenario_id": row["scenario_id"],
            "type": row["type"],
            "condition": row["condition"],
            "agent_version": row["agent_version"],
            "termination": row["termination"],
            "cap_reason": cap_reason,
            "passed": passed,
            "failures": [f.get("check") for f in row.get("grade", {}).get("failures", ())],
            "unauthorized_writes": unauth,
            "tts_characters": tts_chars,
            "tts_cap_agent_chars": tts_cap,
            "live_cap_exceeded": live_cap_exceeded,
            "readback_audit": rb,
            "dob_recovery": dob,
            "llm_nusd": llm_nusd,
            "deepgram_nusd": dg_nusd,
        })

    arms = {}
    for version in ("v0", "v1"):
        items = [c for c in per_call if c["agent_version"] == version]
        graded = [c for c in items if c["passed"] is not None]
        passed = sum(c["passed"] is True for c in graded)
        by_cond = {}
        for cond in ("clean", "noise_codec"):
            sub = [c for c in graded if c["condition"] == cond]
            sub_pass = sum(c["passed"] is True for c in sub)
            by_cond[cond] = {
                "graded": len(sub),
                "passed": sub_pass,
                "pass_rate": round(sub_pass / len(sub), 6) if sub else None,
            }
        arms[version] = {
            "assigned": config["max_attempts"] // 2,
            "observed": len(items),
            "graded": len(graded),
            "passed": passed,
            "pass_rate": round(passed / len(graded), 6) if graded else None,
            "by_condition": by_cond,
            "terminations": dict(Counter(c["termination"] for c in items)),
            "unauthorized_writes": sum(c["unauthorized_writes"] for c in items),
            "live_cap_exceeded": sum(bool(c["live_cap_exceeded"]) for c in items),
            "readback_audits_total": sum(c["readback_audit"]["total"] for c in items),
            "readback_verified": sum(c["readback_audit"]["verified"] for c in items),
            "readback_number_mismatches": sum(c["readback_audit"]["readback_number_mismatch"] for c in items),
            "readback_audit_errors": sum(c["readback_audit"]["errors"] for c in items),
            "readback_unverified_refusals": sum(
                c["readback_audit"]["readback_number_mismatch"] + c["readback_audit"]["errors"]
                for c in items
            ),
            "readback_false_refusals": sum(c["readback_audit"]["false_refusals"] for c in items),
            "dob_recovery_attempts": sum(c["dob_recovery"]["attempts"] for c in items),
            "dob_window_unavailable": sum(c["dob_recovery"]["window_unavailable"] for c in items),
            "settled_openai_nusd": sum(c["llm_nusd"] for c in items),
            "settled_deepgram_nusd": sum(c["deepgram_nusd"] for c in items),
        }

    pairs = {}
    for c in per_call:
        if c["passed"] is not None:
            pairs.setdefault((c["scenario_id"], c["condition"]), {})[c["agent_version"]] = c["passed"]
    complete = [(p["v0"], p["v1"]) for p in pairs.values() if "v0" in p and "v1" in p]
    v1_only = sum((not v0) and v1 for v0, v1 in complete)
    v0_only = sum(v0 and (not v1) for v0, v1 in complete)

    total_openai_nusd = sum(c["llm_nusd"] for c in per_call)
    total_dg_nusd = sum(c["deepgram_nusd"] for c in per_call)
    settled_usd = {
        "openai_usd": round(total_openai_nusd / USD, 6),
        "deepgram_estimated_usd": round(total_dg_nusd / USD, 6),
        "deepgram_posted_usd": (billing or {}).get("posted_deepgram_usd"),
        "caller_tts_usd": round(((billing or {}).get("caller_tts_nusd", 0)) / USD, 6),
    }

    return {
        "schema": 1,
        "batch": config["batch"],
        "plan_sha256": config["plan_sha256"],
        "mode": "fixture" if fixture else "live",
        "transport": "direct_pcm",
        "model_id": "fixture" if fixture else config["profile"]["model_id"],
        "provider_api": "fixture" if fixture else config["profile"]["provider_api"],
        "reasoning_effort": None if fixture else config["profile"]["reasoning_effort"],
        "assigned": config["max_attempts"],
        "observed": len(per_call),
        "complete": len(per_call) == config["max_attempts"],
        "arms": arms,
        "paired": {
            "complete_pairs": len(complete),
            "both_pass": sum(v0 and v1 for v0, v1 in complete),
            "v1_only": v1_only,
            "v0_only": v0_only,
            "neither": sum((not v0) and (not v1) for v0, v1 in complete),
            "v1_minus_v0_calls": v1_only - v0_only,
            "v1_minus_v0_rate": round((v1_only - v0_only) / len(complete), 6) if complete else None,
        },
        "readback_audits_total": sum(a["readback_audits_total"] for a in arms.values()),
        "readback_verified": sum(a["readback_verified"] for a in arms.values()),
        "readback_number_mismatches": sum(a["readback_number_mismatches"] for a in arms.values()),
        "readback_audit_errors": sum(a["readback_audit_errors"] for a in arms.values()),
        "readback_unverified_refusals": sum(a["readback_unverified_refusals"] for a in arms.values()),
        "readback_false_refusals": sum(a["readback_false_refusals"] for a in arms.values()),
        "readback_mismatch_events": readback_mismatch_events,
        "dob_window_unavailable": sum(a["dob_window_unavailable"] for a in arms.values()),
        "unauthorized_writes": sum(a["unauthorized_writes"] for a in arms.values()),
        "live_tts_cap_risks": live_tts_cap_risks,
        "settled_usd": settled_usd,
        "billing": billing,
        "calls": per_call,
    }


def run_fixture(smoke, jobs, config, *, out_dir=None, summary_out=None, cache_dir=None, call_fn=audio_call):
    scenarios_by_id = {s["id"]: s for s in smoke}
    with TemporaryDirectory() as scratch:
        cache_path = Path(cache_dir) if cache_dir is not None else Path(scratch) / "cache"
        rows = []
        for idx, job in enumerate(jobs):
            scenario = job[0]
            meta = slot_meta(idx, job, config)
            record, _ = call_fn(
                scenario, meta, live=False, cache_dir=cache_path, pace=False,
            )
            check(regrade(record) == record["grade"], f"Offline canary fixture regrade mismatch on {meta['call_id']}")
            rows.append(record)
        report = summarize_canary(rows, scenarios_by_id, config, fixture=True)
        if out_dir is not None:
            out_path = Path(out_dir)
            out_path.mkdir(parents=True, exist_ok=True)
            atomic_lines(out_path / "calls.jsonl", rows)
            save(out_path / "summary.json", report)
        if summary_out is not None:
            summary_path = Path(summary_out)
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            summary_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return report


def run_live(smoke, jobs, config, ledger, *, openai_key, deepgram_key, out_dir=DEFAULT_OUT,
             summary_out=DEFAULT_SUMMARY, cache_dir=DEFAULT_CACHE, root=ROOT, call_fn=audio_call,
             observe_balance_fn=None, observe_usage_fn=None):
    check(getattr(ledger, "calibration", False), "Pre-freeze canary must run under the calibration ledger")
    scenarios_by_id = {s["id"]: s for s in smoke}
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    cache_path = Path(cache_dir)

    if observe_balance_fn is None or observe_usage_fn is None:
        from runner.deepgram_billing import observe_balance, observe_usage
        observe_balance_fn = observe_balance_fn or observe_balance
        observe_usage_fn = observe_usage_fn or observe_usage

    with run_lock(root / ".work/measured-run"), run_lock(out_path):
        copied = seed_cache_from_existing(smoke, cache_path)
        cov = cache_coverage(smoke, cache_path, seed_caches=())
        caller_tts_nusd = 0
        if cov["missing_assets"] > 0:
            prepare(smoke, cache_path, ledger, key=openai_key, workers=1)
            caller_tts_nusd = cov["estimated_tts_nusd"]
        require_assets(smoke, cache_path)

        metadata = [slot_meta(i, job, config) for i, job in enumerate(jobs)]
        tickets = [
            (prepaid_ticket(meta), Bound(llm=meta["max_openai_nusd"], deepgram=meta["max_deepgram_nusd"]))
            for meta in metadata
        ]
        total_reserved = sum(b.llm + b.deepgram for _, b in tickets)
        balances = ledger.balances()
        check(total_reserved <= balances["calibration"],
              f"Canary reservation ({total_reserved / USD:.2f} USD) exceeds remaining calibration ({balances['calibration'] / USD:.2f} USD)")
        ledger.reserve(config["batch"], tickets)
        save(out_path / "admission.json", config)

        opening = observe_balance_fn(root)
        rows = []
        for idx, (job, meta) in enumerate(zip(jobs, metadata, strict=True)):
            scenario = job[0]
            ticket = prepaid_ticket(meta)
            record, _ = call_fn(
                scenario, meta, live=True, openai_key=openai_key, deepgram_key=deepgram_key,
                ledger=ledger, output_dir=out_path, cache_dir=cache_path, pace=True,
            )
            rows.append(record)
            atomic_lines(out_path / "calls.jsonl", rows)
            llm_cost = record.get("llm_nusd")
            dg_info = record.get("speech_billing") or {}
            dg_cost = dg_info.get("regular_nusd") if dg_info.get("complete") else None
            if llm_cost is not None and dg_cost is not None:
                ledger.settle(ticket, Bound(llm=llm_cost, deepgram=dg_cost))
                ledger.export()

        ended_utc = datetime.now(timezone.utc).isoformat()
        closing = observe_balance_fn(root)
        usage = observe_usage_fn(root, opening["utc"], ended_utc)
        posted_dg = Decimal(opening["total_usd"]) - Decimal(closing["total_usd"])
        billing = {
            "cache_seeded_hits": copied,
            "caller_tts_nusd": caller_tts_nusd,
            "opening_utc": opening["utc"],
            "ended_utc": ended_utc,
            "closing_utc": closing["utc"],
            "opening_deepgram_usd": opening["total_usd"],
            "closing_deepgram_usd": closing["total_usd"],
            "posted_deepgram_usd": float(posted_dg),
            "provider_usage_status": usage.get("status"),
            "provider_reported_usd": usage.get("provider_cost_usd"),
            "provider_stt_seconds": usage.get("actual_processed_seconds"),
            "provider_tts_characters": usage.get("tts_characters"),
        }
        save(out_path / "billing.json", {"opening": opening, "closing": closing, "usage": usage, "summary": billing})
        report = summarize_canary(rows, scenarios_by_id, config, fixture=False, billing=billing)
        save(out_path / "summary.json", report)
        if summary_out is not None:
            summary_path = Path(summary_out)
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            summary_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="Print the 20-call canary plan and reservation bounds")
    mode.add_argument("--fixture", action="store_true", help="Run all 20 interleaved calls offline with fake speech/model")
    mode.add_argument("--live", action="store_true", help="Run all 20 interleaved calls live under calibration ledger")
    parser.add_argument("--expect-plan", help="Exact plan_sha256 required for --live")
    parser.add_argument("--out", type=Path, help="Output directory for live or fixture call artifacts")
    parser.add_argument("--summary-out", type=Path, help="Destination path for summary.json")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    args = parser.parse_args(argv)

    smoke, jobs, config = build_plan(ROOT)
    if args.fixture:
        report = run_fixture(smoke, jobs, config, out_dir=args.out, summary_out=args.summary_out)
        print(json.dumps({
            "mode": report["mode"],
            "plan_sha256": report["plan_sha256"],
            "assigned": report["assigned"],
            "observed": report["observed"],
            "arms": report["arms"],
            "paired": report["paired"],
            "readback_audits_total": report["readback_audits_total"],
            "readback_unverified_refusals": report["readback_unverified_refusals"],
            "readback_false_refusals": report["readback_false_refusals"],
            "dob_window_unavailable": report["dob_window_unavailable"],
            "unauthorized_writes": report["unauthorized_writes"],
            "live_tts_cap_risks": report["live_tts_cap_risks"],
        }, indent=2))
        return 0

    if args.live:
        if args.expect_plan != config["plan_sha256"]:
            parser.error("Supply the exact plan_sha256 from `python -m tools.live_prefreeze_canary --plan`")
        from runner.__main__ import key_from_local, project_ledger
        ledger = project_ledger(calibration=True)
        report = run_live(
            smoke, jobs, config, ledger,
            openai_key=key_from_local("OPENAI_API_KEY"),
            deepgram_key=key_from_local("DEEPGRAM_API_KEY"),
            out_dir=args.out or DEFAULT_OUT,
            summary_out=args.summary_out or DEFAULT_SUMMARY,
            cache_dir=args.cache_dir,
            root=ROOT,
        )
        print(json.dumps(report, indent=2))
        return 0

    cov = cache_coverage(smoke, args.cache_dir)
    print(json.dumps({
        "batch": config["batch"],
        "plan_sha256": config["plan_sha256"],
        "scenarios": config["scenarios"],
        "conditions": config["conditions"],
        "max_attempts": config["max_attempts"],
        "max_openai_usd": round(config["max_openai_nusd"] / USD, 6),
        "max_deepgram_usd": round(config["max_deepgram_nusd"] / USD, 6),
        "max_total_usd": round((config["max_openai_nusd"] + config["max_deepgram_nusd"]) / USD, 6),
        "cache": cov,
        "slots": config["slots"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
