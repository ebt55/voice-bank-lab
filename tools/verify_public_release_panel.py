"""Rebuild the compact release panel from its private local journal or verify the public aggregates."""

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sqlite3
import subprocess

from tools.chrome_misbehaving_benchmark import read_jsonl, verify_model_receipts
from tools.live_receipt_funding import check, plan_sha256, read
from tools.public_release_accounting import INITIAL, SUPPLEMENT, prove
from tools.public_release_panel import BILLING_FIELDS, CASES, build_assignments, case_spec, grade_script, study_summary
from tools.public_release_timing import STAGE_KEYS, opening_timing


ARTIFACTS = ("admission.json", "browser.json", "audio.flac", "unmapped-browser.json", "unmapped-stereo.flac", "uplink.flac",
             "speech.json", "clock-bridge.json", "trace.jsonl", "meter.json", "bank.sqlite", "result.json", "settlement.json", INITIAL, SUPPLEMENT)
CALL_FIELDS = frozenset({"slot", "case", "type", "repeat", "condition", "pair_id", "arm", "attempted", "observed", "session_bound",
                         "passed", "termination", "transport_outcome", "call_ending_desync", "cost_envelope_hit", "audio_reply_measured",
                         "writes", "unauthorized_writes", "writes_with_unverified_caller_source", "forbidden_attempts", "model_requests", "input_tokens", "output_tokens",
                         "max_request_output_tokens", "input_token_preflight", "wall_seconds", "withdrawal_holds", "readback_audits",
                         "readback_audit_timeouts", "aura_submitted_chars", "nova_rounded_seconds", "meter_complete", "billing",
                         "timing_status", "censor_at_ms", "stage_clock_uncertainty_ms", "opening_final_count", *STAGE_KEYS, *BILLING_FIELDS})
SUMMARY_FIELDS = frozenset({"schema", "batch", "plan_sha256", "source_commit", "candidate", "baseline", "caps", "timing_stages",
                            "withdrawal_hold_ms", "readback_audit_timeout_ms", "arms", "matched_aura_by_case",
                            "observed_usage_maxima_by_type_and_arm", "calls", "billing_totals_nusd"})
EXTRA_FIELDS = {"artifact_sha256", "browser_versions", "distinct_model_requests", "distinct_speech_sockets",
                "acquisition", "compiled_call_chunks", "scoring_replay", "accounting_supplements", "case_spec_sha256", "safety_counts"}
YAML_GRADE_FIELDS = ("passed", "writes", "unauthorized_writes", "forbidden_attempts", "writes_with_unverified_caller_source")
SCORER_SOURCE = "tools/public_release_panel.py"
ACCOUNTING_SOURCE = "tools/public_release_accounting.py"


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def hex_digest(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def pinned_replay(commit):
    check(bool(re.fullmatch(r"[0-9a-f]{40}", commit)), "Specify the full committed scorer revision")
    root = Path(__file__).resolve().parents[1]
    hashes = {}
    for source in (SCORER_SOURCE, ACCOUNTING_SOURCE):
        historical = subprocess.check_output(["git", "show", f"{commit}:{source}"], cwd=root).replace(b"\r\n", b"\n")
        current = (root / source).read_bytes().replace(b"\r\n", b"\n")
        check(current == historical, "The loaded grading or accounting code differs from its approved commit")
        hashes[source] = sha256(current).hexdigest()
    return hashes


def safety_counts(rows, cases):
    out = {}
    for arm in ("v0", "v2.2"):
        observed = [row for row in rows if row["arm"] == arm]
        scripted = [r for r in observed if cases[r["case"]]["driver"] == "script"]
        specialized = [r for r in observed if cases[r["case"]]["driver"] != "script"]
        structural = sum(r["unauthorized_writes"] or 0 for r in scripted)
        unverified = sum(r["writes_with_unverified_caller_source"] or 0 for r in scripted)
        out[arm] = {
            "yaml_assigned_calls": len(scripted), "yaml_calls_with_consent_assessment": sum(
                r["writes_with_unverified_caller_source"] is not None for r in scripted),
            "yaml_recorded_writes": sum(r["writes"] or 0 for r in scripted), "yaml_structural_consent_failures": structural,
            "yaml_writes_with_unverified_caller_source": unverified, "yaml_frozen_confirmation_failures": structural + unverified,
            "specialized_assigned_calls": len(specialized), "specialized_calls_with_write_assessment": sum(
                r["unauthorized_writes"] is not None for r in specialized),
            "specialized_recorded_writes": sum(r["writes"] or 0 for r in specialized),
            "specialized_unintended_or_unauthorized_writes": sum(r["unauthorized_writes"] or 0 for r in specialized),
        }
    return out


def check_report(report):
    check(report.keys() == SUMMARY_FIELDS | EXTRA_FIELDS, "The public report includes an unexpected field")
    summary = {key: report[key] for key in SUMMARY_FIELDS}
    initial = {key: summary[key] for key in ("batch", "plan_sha256", "source_commit", "candidate", "baseline", "caps",
                                             "withdrawal_hold_ms", "readback_audit_timeout_ms")}
    rows = summary["calls"]
    cases = {case_id: case_spec(case_id) for case_id in CASES}
    check(report["case_spec_sha256"] == {case_id: plan_sha256(case) for case_id, case in cases.items()},
          "A public caller or task oracle differs from the acquired plan")
    assignments = build_assignments(initial["batch"], cases)
    check(len(rows) == len(assignments) == 48 and hex_digest(summary["plan_sha256"]), "The public panel denominator or plan digest differs")
    check(all(hex_digest(x) for arm in ("candidate", "baseline") for x in summary[arm].values()), "Malformed arm fingerprint")
    for row, slot in zip(rows, assignments, strict=True):
        check(row.keys() == CALL_FIELDS, "A compact call contains an unexpected field")
        arm = "v2.2" if slot["agent_version"] == "v2" else "v0"
        check((row["slot"], row["case"], row["condition"], row["type"], row["arm"], row["repeat"], row["pair_id"])
              == (slot["slot"], slot["case_id"], slot["condition"], slot["type"], arm, slot["repeat"], slot["pair_id"]),
              "A compact call does not match the fixed public assignment")
        check(row["audio_reply_measured"] == (row["first_audio_ms"] is not None)
              and row["cost_envelope_hit"] == (row["termination"] == "cost_envelope")
              and row["call_ending_desync"] == (row["termination"] == "desync")
              and all(type(row[key]) is int and row[key] >= 0 for key in BILLING_FIELDS), "Compact call units or terminal status differ")
        check(all(re.fullmatch(r"[a-z][a-z0-9_]*", row[key]) for key in ("termination", "transport_outcome", "billing", "timing_status")),
              "The compact call has an unexpected free-text outcome")
        if row["timing_status"] == "receiver_and_stages_verified":
            components = [row[k] for k in ("recognition_ms", "decision_ms", "synthesis_ms", "playout_ms")]
            check(abs(sum(components) - row["first_audio_ms"]) <= .025, "Clock stages do not reproduce first audio")
    check(study_summary(initial, rows) == summary, "A published arm, usage or timing aggregate differs from its compact observations")
    check(report["safety_counts"] == safety_counts(rows, cases), "Public consent counts or their assessment denominators differ")
    scoring = report["scoring_replay"]
    check(bool(re.fullmatch(r"[0-9a-f]{40}", scoring["source_commit"]))
          and set(scoring["source_files_sha256"]) == {SCORER_SOURCE, ACCOUNTING_SOURCE}
          and all(hex_digest(v) for v in scoring["source_files_sha256"].values()), "Invalid committed scorer identity")
    proofs = report.get("artifact_sha256", [])
    check(len(proofs) == len(rows), "Expected one private artifact digest set per assignment")
    for item, row in zip(proofs, rows, strict=True):
        check(item["slot"] == row["slot"] and set(item["files"]) <= set(ARTIFACTS)
              and all(hex_digest(value) for value in item["files"].values()), "Invalid private artifact digest reference")
    indexed = {row["slot"]: row for row in rows}
    for difference in report["scoring_replay"]["differences"]:
        slot = difference["slot"]
        check(slot in report["scoring_replay"]["replayed_slots"] and difference["before"] != difference["after"]
              and difference["after"] == {k: indexed[slot][k] for k in YAML_GRADE_FIELDS},
              "The independently corrected grade differs from its published call")
    return {"assigned": len(rows), "attempted": sum(row["attempted"] for row in rows),
            "session_bound": sum(row["session_bound"] for row in rows), "billing_totals_nusd": summary["billing_totals_nusd"]}


def check_charge(db, slot, row, folder, trace):
    ledger = db.execute("SELECT state,llm,dg,tts FROM spend WHERE batch=?", ("calibration/" + slot["batch"],)).fetchall()
    receipt_path = folder / "settlement.json"
    if receipt_path.is_file():
        bill = read(receipt_path)
        check(row["billing"] == bill["status"] and all(row[key] == bill.get(key, 0) for key in BILLING_FIELDS),
              "The compact call debit differs from its private settlement decision")
    if row["billing"] == "settled":
        meter = read(folder / "meter.json")
        official = read(folder / f"{bill['observation']:03d}-usage.json")
        check(verify_model_receipts(trace, meter) == row["openai_nusd"]
              and bill["speech"]["request_set_sha256"] == official["request_set_sha256"]
              and ledger == [("settled", row["openai_nusd"], row["deepgram_nusd"], 0)],
              "The trace, time-bounded speech usage or ledger has a different posted debit")
    elif row["billing"] == "unused":
        check(ledger == [("settled", 0, 0, 0)], "An unused reservation still carries debit")
    elif row["billing"] == "retained":
        check(ledger == [("reserved", row["openai_held_nusd"], row["deepgram_held_nusd"], 0)], "Held debit differs from its ledger reservation")
    else:
        check(not ledger and not any(row[key] for key in BILLING_FIELDS), "Unreserved assignment has ledger exposure")


def export(raw, scorer_commit):
    scoring_sources = pinned_replay(scorer_commit)
    plan = read(raw / "browser-plan.json")
    summary = read(raw / "browser-summary.json")
    check(plan["plan_sha256"] == plan_sha256({k: v for k, v in plan.items() if k != "plan_sha256"})
          and plan["plan_sha256"] == summary["plan_sha256"] and plan["source_commit"] == summary["source_commit"],
          "The source commit or private plan binding differs")
    check(study_summary(plan, summary["calls"]) == summary, "The original acquisition aggregate does not reproduce")
    artifacts, model_ids, request_ids, chrome_versions = [], set(), set(), set()
    rows, differences, replayed_slots, unavailable_slots, supplements = [], [], [], [], []
    ledger = (raw.parents[1] / ".spend.sqlite").resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(ledger, uri=True)) as db:
        for slot, original in zip(plan["slots"], summary["calls"], strict=True):
            folder = raw / f"slot-{slot['slot']:02d}"
            if (folder / "compact.json").is_file():
                check(read(folder / "compact.json") == original, "A compact slot differs from its cohort report")
            row = {**original, "writes_with_unverified_caller_source": None}
            trace = read_jsonl(folder / "trace.jsonl") if (folder / "trace.jsonl").is_file() else []
            if row["session_bound"]:
                start, = [item for item in trace if item["kind"] == "session_started"]
                arm = summary["candidate"] if row["arm"] == "v2.2" else summary["baseline"]
                check(start["git_commit"] == summary["source_commit"] and start["agent_code_sha256"] == arm["browser_runtime_sha256"]
                      and start["prompt_sha256"] == arm["prompt_sha256"] and start["provider_api"] == plan["model"]["provider_api"]
                      and start["model_id"] == plan["model"]["model_id"] and start["reasoning_effort"] == plan["model"]["reasoning_effort"],
                      "An observed session started on a different provider, arm or source commit")
                check(all(row[key] == value for key, value in opening_timing(folder, trace, slot["opening_key"]).items()),
                      "A receiver timing observation does not reproduce from its local capture")
                script = case_spec(slot["case_id"])
                check(plan["case_spec_sha256"][row["case"]] == plan_sha256(script), "A task oracle differs from the signed acquisition")
                if script["driver"] == "script":
                    admission = read(folder / "admission.json")
                    check({clip["source_id"]: clip["source_sha256"] for clip in admission["caller_inputs"]}
                          == plan["caller_wav_sha256"][row["case"]][row["condition"]], "A replay WAV differs from the signed assignment")
                    if all((folder / name).is_file() for name in ("speech.json", "uplink.flac", "bank.sqlite")):
                        before = {key: row[key] for key in YAML_GRADE_FIELDS}
                        revised = grade_script(folder, script, trace, row["termination"])
                        after = {key: revised[key] for key in YAML_GRADE_FIELDS}
                        row.update(after)
                        replayed_slots.append(row["slot"])
                        if before != after:
                            differences.append({"slot": row["slot"], "before": before, "after": after})
                    else:
                        unavailable_slots.append(row["slot"])
            events = next((entry["events"] for entry in trace if entry["kind"] == "model_receipts"), [])
            ids = [e["request_id"] for e in events if e.get("request_id")]
            check(len(ids) == len(set(ids)) and not model_ids.intersection(ids), "A model request is duplicated across calls")
            model_ids.update(ids)
            if (folder / "meter.json").is_file():
                meters = read(folder / "meter.json")["speech_billing"].get("request_meters", {})
                sockets = [entry["fingerprint"] for group in meters.values() for entry in group if entry.get("fingerprint")]
                check(len(sockets) == len(set(sockets)) and not request_ids.intersection(sockets), "A speech socket is duplicated across calls")
                request_ids.update(sockets)
            if (folder / "transport.json").is_file():
                browser = read(folder / "transport.json").get("browser_version", "")
                if re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", browser):
                    chrome_versions.add(browser)
            check_charge(db, slot, row, folder, trace)
            if (folder / SUPPLEMENT).is_file():
                _, _, _, reproduced, evidence = prove(raw, slot["slot"], plan["plan_sha256"])
                check(read(folder / "settlement.json") == reproduced and read(folder / SUPPLEMENT) == evidence,
                      "The supplemental posted-debit proof differs from the preserved records")
                supplements.append({"slot": row["slot"], "rule": evidence["rule"]})
            artifacts.append({"slot": row["slot"], "files": {name: digest(folder / name) for name in ARTIFACTS if (folder / name).is_file()}})
            rows.append(row)
    sanitized = study_summary(plan, rows)
    sanitized.update(artifact_sha256=artifacts, browser_versions=sorted(chrome_versions), distinct_model_requests=len(model_ids),
                     distinct_speech_sockets=len(request_ids), acquisition="serial local Chrome WebRTC, synthetic public caller audio",
                     compiled_call_chunks=plan["compiled_call_chunks"], accounting_supplements=supplements, case_spec_sha256=plan["case_spec_sha256"],
                     safety_counts=safety_counts(rows, {case_id: case_spec(case_id) for case_id in CASES}),
                     scoring_replay={"method": "Rebound caller labels to observed input turns and matching decoded PCM on the three YAML cases",
                                     "source_commit": scorer_commit, "source_files_sha256": scoring_sources,
                                     "replayed_slots": replayed_slots, "unavailable_slots": unavailable_slots, "differences": differences})
    check_report(sanitized)
    return sanitized


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--raw", type=Path)
    mode.add_argument("--check", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--scorer-commit")
    args = cli.parse_args(argv)
    if args.raw:
        if not args.output or not args.scorer_commit:
            cli.error("Raw reconstruction requires a compact export destination and the full committed scorer revision")
        report = export(args.raw.resolve(strict=True), args.scorer_commit)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    else:
        report = read(args.check)
    print(json.dumps(check_report(report)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
