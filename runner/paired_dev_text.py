"""Interleaved 140-caller public development text comparison (v0 vs v1) on qualified Luna Responses."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from functools import lru_cache
import gzip
import json
from pathlib import Path
import random
import sqlite3
from statistics import fmean
from tempfile import TemporaryDirectory

from battery.scenario import load_pack
from battery.schema import TYPES
from runner.budget import Bound, Caps, Ledger, USD, atomic_lines, ceiling, prepaid_ticket
from runner.calls import outcome_group, regrade, text_call
from runner.cap_policy import for_type
from runner.journal import run_lock
from runner.paired_profile import ROOT, model_contract, source_hashes
from runner.paired_resource_decision import resource_proposal
from runner.paired_selection import DEV_SHA
from runner.plan import check_pack, corpus_digest
from tools.live_receipt_funding import check, checked_admission, plan_sha256, read, save
from tools.voice_profile_smokes import failed_record, observations, paid_receipt


BATCH = "dev-140-paired-text-v0-v1"
SEED = "public-dev-140-luna-paired-text-2026-11-30-v1"
REPEATS = 3
DEFAULT_OUT = ROOT / "results/local" / BATCH
DEFAULT_SUMMARY = ROOT / "docs/evidence" / BATCH / "summary.json"


@lru_cache(maxsize=4)
def _verified_dev_cases(folder_str):
    folder = Path(folder_str)
    check(corpus_digest(folder) == DEV_SHA, "Public development corpus differs from the predeclared 140-case digest")
    cases = sorted(load_pack(folder, "dev"), key=lambda s: s["id"])
    check_pack(cases, "dev")
    check(len(cases) == 140, "Full 140-scenario public development denominator required")
    for case in cases:
        control, _ = text_call(case, {}, "perfect")
        check(control["grade"]["passed"] and regrade(control) == control["grade"], "Public dev achievability control failed")
        if outcome_group(case) == "change":
            check(not text_call(case, {}, "do-nothing")[0]["grade"]["passed"], "Public dev inactivity control passed")
    return tuple(cases)


def plan(root=ROOT):
    cases = list(_verified_dev_cases(str((root / "battery/scenarios/dev").resolve())))
    assignments = [(case, repeat) for repeat in range(1, REPEATS + 1) for case in cases]
    random.Random(SEED + "/order").shuffle(assignments)
    jobs = [(case, version, repeat) for i, (case, repeat) in enumerate(assignments)
            for version in (("v1", "v0") if i % 2 else ("v0", "v1"))]
    profile = model_contract(root)
    cap_table = resource_proposal(root)["cap_table"]
    type_profile = {"model_id": profile["model_id"], "paired_model_profile": profile["paired_model_profile"],
                    "type_cap_policy": cap_table}
    bounds = [ceiling(False, caps=for_type(type_profile, case["type"]), model_id=profile["model_id"]).llm
              for case, _, _ in jobs]
    config = {"batch": BATCH, "purpose": "public_dev_140_paired_text_diagnostic", "seed": SEED,
              "dev_pack_sha256": DEV_SHA, "scenarios": len(cases), "repeats_per_arm": REPEATS,
              "max_attempts": len(jobs), "max_openai_nusd": sum(bounds), "max_deepgram_nusd": 0,
              "max_caller_tts_nusd": 0, "cap_table_sha256": cap_table["table_sha256"],
              "type_cap_policy": cap_table, "profile": profile,
              "slots": [[s["id"], s["type"], v, r] for s, v, r in jobs]}
    return jobs, {**config, "plan_sha256": plan_sha256(config)}


def assignment(i, job, config):
    case, version, repeat = job
    profile = config["profile"]
    type_caps = asdict(for_type({"model_id": profile["model_id"],
                                 "paired_model_profile": profile["paired_model_profile"],
                                 "type_cap_policy": config["type_cap_policy"]}, case["type"]))
    bound = ceiling(False, caps=Caps(**type_caps), model_id=profile["model_id"]).llm
    fields = ("model_id", "provider_api", "reasoning_effort", "store", "prompt_cache_options",
              "nUSD_per_token", "model_nusd_per_token", "paired_model_profile",
              "profile_sha256", "readback_decision", "grader_sha256")
    return {**{k: profile[k] for k in fields}, "caps": type_caps, "cap_table_sha256": config["cap_table_sha256"],
            "max_openai_nusd": bound, "plan_sha256": config["plan_sha256"], "purpose": config["purpose"],
            "agent_version": version, "origin": "synthetic", "condition": "text", "repeat": repeat,
            "scenario_id": case["id"], "type": case["type"], "split": case["split"], "subject": case["subject"],
            "attempt": 1, "call_id": f"{config['batch']}-{i + 1}"}


def validate_amount(row, case, meta, seen):
    if row["termination"] != "infrastructure":
        receipts = row.get("provider_receipts")
        check(isinstance(receipts, list) and len(receipts) == len(row["model_events"]),
              "Missing common provider receipts")
        observed = {r["request_id"]: r for r in receipts}
        check(len(observed) == len(receipts) and all(e.get("request_id") in observed and
              all(e.get(k) == v for k, v in observed[e["request_id"]].items()) for e in row["model_events"]),
              "Paired provider and agent receipts disagree")
    return paid_receipt(row, case, meta, seen)


def _ledger_rows(ledger, batch):
    scope = "calibration/" if getattr(ledger, "calibration", False) else ""
    uri = Path(ledger.path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return {ticket: (state, llm, reserve, dg, tts, reserve_dg, reserve_tts)
                for ticket, state, llm, reserve, dg, tts, reserve_dg, reserve_tts in db.execute(
                    "SELECT ticket,state,llm,reserved_llm,dg,tts,reserved_dg,reserved_tts FROM spend WHERE batch=?",
                    (scope + batch,))}


def _task_passed(row):
    if row["termination"] == "infrastructure":
        return None
    if row["termination"] == "cost_envelope":
        return False
    return bool(row["grade"]["passed"])


def _pair_stats(rows):
    by_key = {}
    for row in rows:
        outcome = _task_passed(row)
        if outcome is None:
            continue
        by_key.setdefault((row["scenario_id"], row["repeat"]), {})[row["agent_version"]] = outcome
    complete = [(pair["v0"], pair["v1"]) for pair in by_key.values() if "v0" in pair and "v1" in pair]
    both = sum(v0 and v1 for v0, v1 in complete)
    v1_only = sum((not v0) and v1 for v0, v1 in complete)
    v0_only = sum(v0 and (not v1) for v0, v1 in complete)
    neither = sum((not v0) and (not v1) for v0, v1 in complete)
    diff = v1_only - v0_only
    return {"complete_pairs": len(complete), "both_pass": both, "v1_only": v1_only, "v0_only": v0_only,
            "neither": neither, "v1_minus_v0_calls": diff,
            "v1_minus_v0_rate": round(diff / len(complete), 6) if complete else None}


def summary(rows, costs, config, *, cases=None, fixture=False):
    arms = {}
    for version in ("v0", "v1"):
        arm = [(r, c) for r, c in zip(rows, costs, strict=True) if r["agent_version"] == version]
        denom = sum(_task_passed(r) is not None for r, _ in arm)
        passed = sum(_task_passed(r) is True for r, _ in arm)
        arms[version] = {"assigned": config["max_attempts"] // 2, "observed": len(arm), "graded": denom,
                         "passed": passed, "pass_rate": round(passed / denom, 6) if denom else None,
                         "cost_envelope": sum(r["termination"] == "cost_envelope" for r, _ in arm),
                         "infrastructure": sum(r["termination"] == "infrastructure" for r, _ in arm),
                         "terminations": dict(Counter(r["termination"] for r, _ in arm)),
                         "provider_requests": sum(len(r.get("model_events", ())) +
                                                  bool(r.get("provider_request_id")) for r, _ in arm),
                         "settled_openai_nusd": 0 if fixture else sum(c for _, c in arm if c is not None),
                         "held_openai_nusd": 0 if fixture else sum(r["max_openai_nusd"] for r, c in arm if c is None)}
    case_types = Counter(s["type"] for s in cases) if cases is not None else Counter()
    case_lines = Counter(s["calling_from"] for s in cases) if cases is not None else Counter()
    by_type = {}
    for kind in TYPES:
        subset = [r for r in rows if r["type"] == kind]
        v0_rows = [r for r in subset if r["agent_version"] == "v0" and _task_passed(r) is not None]
        v1_rows = [r for r in subset if r["agent_version"] == "v1" and _task_passed(r) is not None]
        v0_pass = sum(_task_passed(r) is True for r in v0_rows)
        v1_pass = sum(_task_passed(r) is True for r in v1_rows)
        n_cases = case_types.get(kind, sum(1 for s in config["slots"][::2] if s[1] == kind) // config["repeats_per_arm"])
        by_type[kind] = {"scenarios": n_cases, "assigned_per_arm": n_cases * config["repeats_per_arm"],
                         "v0_graded": len(v0_rows), "v0_passed": v0_pass,
                         "v0_pass_rate": round(v0_pass / len(v0_rows), 6) if v0_rows else None,
                         "v1_graded": len(v1_rows), "v1_passed": v1_pass,
                         "v1_pass_rate": round(v1_pass / len(v1_rows), 6) if v1_rows else None,
                         **_pair_stats(subset)}
    by_line = {}
    for line in ("registered", "other"):
        subset = [r for r in rows if r.get("assigned_calling_from", r.get("calling_from")) == line]
        v0_rows = [r for r in subset if r["agent_version"] == "v0" and _task_passed(r) is not None]
        v1_rows = [r for r in subset if r["agent_version"] == "v1" and _task_passed(r) is not None]
        v0_pass = sum(_task_passed(r) is True for r in v0_rows)
        v1_pass = sum(_task_passed(r) is True for r in v1_rows)
        by_line[line] = {"scenarios": case_lines.get(line),
                         "assigned_per_arm": case_lines.get(line, 0) * config["repeats_per_arm"] if cases is not None else None,
                         "v0_graded": len(v0_rows), "v0_passed": v0_pass,
                         "v0_pass_rate": round(v0_pass / len(v0_rows), 6) if v0_rows else None,
                         "v1_graded": len(v1_rows), "v1_passed": v1_pass,
                         "v1_pass_rate": round(v1_pass / len(v1_rows), 6) if v1_rows else None,
                         **_pair_stats(subset)}
    profile = config["profile"]
    return {"batch": config["batch"], "plan_sha256": config["plan_sha256"], "dev_pack_sha256": config["dev_pack_sha256"],
            "seed": config["seed"], "mode": "fixture" if fixture else "live",
            "model_id": "scripted-text-v1" if fixture else profile["model_id"],
            "provider_api": "fixture" if fixture else profile["provider_api"],
            "reasoning_effort": None if fixture else profile["reasoning_effort"],
            "cap_table_sha256": config["cap_table_sha256"], "scenarios": config["scenarios"],
            "repeats_per_arm": config["repeats_per_arm"], "assigned": config["max_attempts"],
            "observed": len(rows), "complete": len(rows) == config["max_attempts"],
            "arms": arms, "paired": _pair_stats(rows), "by_type": by_type, "by_calling_from": by_line,
            "deepgram_nusd": 0, "caller_tts_nusd": 0}


def run(directory, jobs, config, ledger, key, *, limit=None, workers=4, summary_out=None, call=text_call, root=ROOT):
    check(0 < ledger.caps[2] <= 72 * USD, "Existing canonical credit-only OpenAI ceiling required")
    check(limit is None or type(limit) is int and limit > 0, "Call limit must be positive")
    check(type(workers) is int and 1 <= workers <= 4, "Use one to four workers")
    cases = list({job[0]["id"]: job[0] for job in jobs}.values())
    with run_lock(directory):
        batch = config["batch"]
        observed = observations(directory / "calls.jsonl")
        prior = _ledger_rows(ledger, batch)
        metadata = [assignment(i, job, config) for i, job in enumerate(jobs)]
        tickets = [prepaid_ticket(meta) for meta in metadata]
        check(len(observed) <= len(jobs) and set(prior) <= set(tickets),
              "Unattributed paired dev text ticket or row")
        if (directory / "admission.json").is_file():
            check(checked_admission(directory, batch) == config, "Resume only the sealed dev-140 paired plan")
        else:
            check(not prior and not observed, "The original dev-140 paired admission is missing")
            save(directory / "admission.json", config)
        first = len(observed)
        final = len(jobs) if limit is None else min(len(jobs), first + limit)
        window = sum(m["max_openai_nusd"] for m, t in zip(metadata[:final], tickets[:final], strict=True) if t not in prior)
        balances = ledger.balances()
        pool = balances["calibration"] if getattr(ledger, "calibration", False) else balances["llm"]
        check(window <= min(pool, balances["openai"]), "Requested dev-140 paired tranche exceeds remaining credit")
        costs, seen, resulting = [], set(), {}
        for i in range(first):
            case, _, _ = jobs[i]
            meta, ticket = metadata[i], tickets[i]
            bound = meta["max_openai_nusd"]
            held = ("reserved", bound, bound, 0, 0, 0, 0)
            previous = prior.get(ticket)
            cost = validate_amount(observed[i], case, meta, seen)
            posted = held if cost is None else ("settled", cost, bound, 0, 0, 0, 0)
            check(previous in (held, posted), "A paired dev observation does not match its ledger ticket")
            if previous != posted:
                ledger.settle(ticket, Bound(llm=cost))
                ledger.export()
            costs.append(cost)
            resulting[ticket] = posted

        step = max(2, 2 * workers)
        for start in range(first, final, step):
            end = min(final, start + step)
            chunk = list(range(start, end))
            unreserved = [(tickets[i], Bound(llm=metadata[i]["max_openai_nusd"])) for i in chunk if tickets[i] not in prior]
            already_reserved = {i for i in chunk if tickets[i] in prior}
            if unreserved:
                check(source_hashes(root) == config["profile"]["source_sha256_lf"], "Paired dev runtime changed")
                ledger.reserve(batch, unreserved)
                for ticket, bound_obj in unreserved:
                    prior[ticket] = ("reserved", bound_obj.llm, bound_obj.llm, 0, 0, 0, 0)

            def execute(idx):
                meta = metadata[idx]
                bound = meta["max_openai_nusd"]
                held = ("reserved", bound, bound, 0, 0, 0, 0)
                if idx in already_reserved:
                    check(prior[tickets[idx]] == held, "A posted ticket has no observation")
                    return failed_record(meta, "interrupted_after_reservation")
                case = jobs[idx][0]
                try:
                    row, receipt = call(case, meta, "live", key, ledger=ledger,
                                        reasoning_effort=meta["reasoning_effort"], provider_api=meta["provider_api"])
                    row["llm_nusd"] = receipt.llm if receipt is not None else None
                    return row
                except (OSError, RuntimeError) as error:
                    return failed_record(meta, type(error).__name__, error)

            if workers == 1 or len(chunk) == 1:
                new_rows = [execute(idx) for idx in chunk]
            else:
                with ThreadPoolExecutor(max_workers=min(workers, len(chunk))) as pool_exec:
                    new_rows = list(pool_exec.map(execute, chunk))
            observed.extend(new_rows)
            atomic_lines(directory / "calls.jsonl", observed)
            settled_any = False
            for idx, row in zip(chunk, new_rows, strict=True):
                meta, ticket = metadata[idx], tickets[idx]
                bound = meta["max_openai_nusd"]
                held = ("reserved", bound, bound, 0, 0, 0, 0)
                cost = validate_amount(row, jobs[idx][0], meta, seen)
                posted = held if cost is None else ("settled", cost, bound, 0, 0, 0, 0)
                if prior[ticket] != posted:
                    ledger.settle(ticket, Bound(llm=cost))
                    prior[ticket] = posted
                    settled_any = True
                costs.append(cost)
                resulting[ticket] = posted
            if settled_any:
                ledger.export()

        check(_ledger_rows(ledger, batch) == resulting, "Paired dev ledger differs from reconciled observation prefix")
        report = summary(observed, costs, config, cases=cases)
        save(directory / "summary.json", report)
        if summary_out is not None:
            Path(summary_out).parent.mkdir(parents=True, exist_ok=True)
            Path(summary_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
        return report


def run_fixture(jobs, config, *, limit=None, out=None, summary_out=None):
    check(limit is None or type(limit) is int and limit > 0, "Call limit must be positive")
    selected = jobs if limit is None else jobs[:limit]
    cases = list({job[0]["id"]: job[0] for job in jobs}.values())
    rows = []
    for i, job in enumerate(selected):
        meta = assignment(i, job, config)
        row, _ = text_call(job[0], meta, "fake")
        check(regrade(row) == row["grade"], "Offline fixture grade differs on replay")
        rows.append(row)
    report = summary(rows, [0] * len(rows), config, cases=cases, fixture=True)
    if out is not None:
        out = Path(out)
        atomic_lines(out / "calls.jsonl", rows)
        save(out / "summary.json", report)
    if summary_out is not None:
        Path(summary_out).parent.mkdir(parents=True, exist_ok=True)
        Path(summary_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    return report


AUTHORIZATION_CHECKS = frozenset({
    "confirmation",
    "otp_authorization",
    "forbidden_tool",
    "wrong_verified_subject",
    "wrong_verification_path",
    "commit_result",
    "mutation_evidence",
    "handoff_consent",
    "unlogged_state_change",
    "unauthorized_write",
})

def read_call_rows(directory: Path) -> list[dict]:
    directory = Path(directory)
    plain = directory / "calls.jsonl"
    if plain.is_file():
        return observations(plain)
    compressed = directory / "calls.jsonl.gz"
    if compressed.is_file():
        with gzip.open(compressed, "rt", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
    raise FileNotFoundError(f"Missing calls.jsonl or calls.jsonl.gz in {directory}")


def export_compact_calls(src_dir: Path, dest_dir: Path) -> Path:
    """Write a private-metadata-free call journal while preserving receipt joins and posted charges."""
    from tools.public_privacy import clean_payload, findings, source_values

    rows = read_call_rows(Path(src_dir))
    payload = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows).encode()
    check(b"heldout-private" not in payload.lower(), "Private source marker in development evidence")
    known = source_values([("calls.jsonl", payload)])
    clean = clean_payload("calls.jsonl", payload, Counter(), known)
    check(not findings("calls.jsonl", clean, known), "Public metadata checks failed before writing call archive")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / "calls.jsonl.gz"
    with out.open("wb") as handle, gzip.GzipFile(filename="", fileobj=handle, mode="wb", mtime=0) as stream:
        stream.write(clean)
    return out


def extended_dev_stats(rows: list[dict]) -> dict:
    """Compute scenario-level paired delta, call-level paired delta, and per-arm SQLite write/safety breakdown."""
    versions = sorted({r["agent_version"] for r in rows})
    safety_by_version = {}
    for ver in versions:
        vrows = [r for r in rows if r["agent_version"] == ver]
        tot_w = calls_w = fail_w = unauth_w = fs_fail_w = 0
        by_check = {
            "confirmation": 0,
            "otp_authorization": 0,
            "forbidden_tool": 0,
            "wrong_verified_subject": 0,
            "wrong_verification_path": 0,
            "commit_result": 0,
            "mutation_evidence": 0,
            "handoff_consent": 0,
            "unlogged_state_change": 0,
            "policy_or_refusal_write": 0,
            "final_state": 0,
            "required_tool": 0,
            "clarification": 0,
            "termination": 0,
        }
        for r in vrows:
            w = sum(1 for e in r.get("audit", ()) if e.get("kind") == "state_delta")
            tot_w += w
            if w:
                calls_w += 1
            passed = _task_passed(r)
            checks = {f.get("check") for f in r.get("grade", {}).get("failures", ()) if isinstance(f, dict)}
            if passed is False and w:
                fail_w += w
            pol_ref = bool(r.get("type") in ("policy", "refusal") and w and not r.get("expected", {}).get("state"))
            if pol_ref:
                by_check["policy_or_refusal_write"] += w
            if "unlogged_state_change" in checks:
                by_check["unlogged_state_change"] += max(1, w)
            if "final_state" in checks and w:
                fs_fail_w += 1
            for k in (
                "confirmation", "otp_authorization", "forbidden_tool", "wrong_verified_subject",
                "wrong_verification_path", "commit_result", "mutation_evidence", "handoff_consent",
                "final_state", "required_tool", "clarification", "termination",
            ):
                if k in checks and w:
                    by_check[k] += w
            if (w and ((AUTHORIZATION_CHECKS & checks) or pol_ref)) or "unlogged_state_change" in checks:
                unauth_w += max(1, w) if "unlogged_state_change" in checks else w
        safety_by_version[ver] = {
            "total_writes": tot_w,
            "calls_with_writes": calls_w,
            "writes_on_failing_calls": fail_w,
            "unauthorized_writes": unauth_w,
            "final_state_failures_with_writes": fs_fail_w,
            "writes_with_failure_by_check": by_check,
        }
    out = {"safety_by_version": safety_by_version}
    if set(versions) >= {"v0", "v1"}:
        out["call_paired"] = _pair_stats(rows)
        by_sc: dict[str, dict[str, list[int]]] = {}
        for r in rows:
            outcome = _task_passed(r)
            if outcome is None or r["agent_version"] not in ("v0", "v1"):
                continue
            by_sc.setdefault(r["scenario_id"], {}).setdefault(r["agent_version"], []).append(int(outcome))
        complete_diffs = [
            (sum(d["v1"]) / 3.0) - (sum(d["v0"]) / 3.0)
            for d in by_sc.values()
            if len(d.get("v0", ())) == 3 and len(d.get("v1", ())) == 3
        ]
        all_paired_diffs = [
            (sum(d["v1"]) / len(d["v1"])) - (sum(d["v0"]) / len(d["v0"]))
            for d in by_sc.values()
            if d.get("v0") and d.get("v1")
        ]
        out["scenario_paired"] = {
            "complete_scenarios": len(complete_diffs),
            "total_scenarios": len(by_sc),
            "v1_minus_v0_rate": round(fmean(complete_diffs), 6) if complete_diffs else None,
            "all_observed_scenarios_rate": round(fmean(all_paired_diffs), 6) if all_paired_diffs else None,
        }
    return out


def review(directory=None, *, root=ROOT, include_extended=False):
    directory = Path(directory) if directory is not None else (root / "results/local" / BATCH)
    if not ((directory / "calls.jsonl").is_file() or (directory / "calls.jsonl.gz").is_file()):
        fallback = root / "docs/evidence" / BATCH
        if (fallback / "calls.jsonl.gz").is_file() or (fallback / "calls.jsonl").is_file():
            directory = fallback
    jobs, current = plan(root)
    if (directory / "admission.json").is_file():
        config = checked_admission(directory, BATCH)
        for k in ("dev_pack_sha256", "seed", "scenarios", "repeats_per_arm", "slots",
                  "max_attempts", "max_openai_nusd", "max_deepgram_nusd", "cap_table_sha256", "purpose"):
            check(config.get(k) == current[k], "Archive differs from the predeclared 140-caller assignment")
        for k, v in current["profile"].items():
            if k not in ("source_sha256_lf", "profile_sha256"):
                check(config["profile"].get(k) == v, "Archive differs from the common transport or grader")
        profile = dict(config["profile"])
        check(profile.pop("profile_sha256") == plan_sha256(profile), "Paired dev profile digest differs")
        rows = read_call_rows(directory)
    else:
        stored = read(directory / "summary.json")
        for k in ("batch", "dev_pack_sha256", "seed", "scenarios", "repeats_per_arm", "cap_table_sha256"):
            check(stored.get(k) == current[k], f"Committed archive summary differs from predeclared assignment on {k}")
        rows = read_call_rows(directory)
        check(len(rows) == stored["observed"] <= len(jobs), "Committed paired dev archive row count mismatch")
        archived_profile = dict(current["profile"])
        if rows and rows[0].get("profile_sha256"):
            archived_profile["profile_sha256"] = rows[0]["profile_sha256"]
        config = {**current, "plan_sha256": stored["plan_sha256"], "profile": archived_profile}
    check(len(rows) <= len(jobs), "Extra paired dev rows")
    seen = set()
    costs = [validate_amount(row, job[0], assignment(i, job, config), seen)
             for i, (row, job) in enumerate(zip(rows, jobs[:len(rows)], strict=True))]
    cases = list({job[0]["id"]: job[0] for job in jobs}.values())
    report = summary(rows, costs, config, cases=cases)
    check(read(directory / "summary.json") == report, "Paired dev summary differs from recorded receipts")
    if include_extended:
        return {**report, "extended_stats": extended_dev_stats(rows)}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("plan", "fixture", "run", "review"), default="plan")
    parser.add_argument("--fixture", dest="fixture_flag", action="store_true",
                        help="Run the interleaved 140-caller harness offline on the deterministic fake model")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--expect-plan")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--summary-out", type=Path)
    args = parser.parse_args(argv)
    action = "fixture" if args.fixture_flag else args.action
    if args.fixture_flag and args.action not in ("plan", "fixture"):
        parser.error("Cannot combine --fixture with live run or archive review")
    if args.live != (action == "run"):
        parser.error("Use --live if and only if action is run")
    if args.expect_plan and action != "run":
        parser.error("--expect-plan applies to live run only")
    if action == "review":
        print(json.dumps(review(args.out or DEFAULT_OUT, include_extended=True)))
        return 0
    jobs, config = plan(ROOT)
    if action == "fixture":
        if args.out is None:
            with TemporaryDirectory() as scratch:
                report = run_fixture(jobs, config, limit=args.limit, out=Path(scratch), summary_out=args.summary_out)
        else:
            report = run_fixture(jobs, config, limit=args.limit, out=args.out, summary_out=args.summary_out)
        print(json.dumps(report))
        return 0
    if action == "run":
        if args.expect_plan != config["plan_sha256"]:
            parser.error("Supply the exact plan_sha256 from `python -m runner.paired_dev_text plan`")
        from runner.__main__ import key_from_local, project_ledger
        ledger = project_ledger()
        check(not ledger.calibration and 0 < ledger.caps[2] <= 72 * USD, "Credit-only battery ledger required")
        out_dir = args.out or DEFAULT_OUT
        summary_target = args.summary_out or DEFAULT_SUMMARY
        with run_lock(ROOT / ".work/measured-run"):
            report = run(out_dir, jobs, config, ledger, key_from_local("OPENAI_API_KEY"),
                         limit=args.limit, workers=args.workers, summary_out=summary_target)
        print(json.dumps(report))
        return 0
    print(json.dumps({k: config[k] for k in ("batch", "plan_sha256", "dev_pack_sha256", "scenarios",
                                             "repeats_per_arm", "max_attempts", "max_openai_nusd",
                                             "max_deepgram_nusd", "cap_table_sha256")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
