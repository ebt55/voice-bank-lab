"""Reconstruct the matched public identity panel from both archives."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from statistics import median

from tools.live_receipt_funding import check, read, save
from tools.voice_study import check_caller_files, provider_ids
from tools.voice_study_report import FOLDERS, summarize
from tools.voice_study_slots import SLOTS


ROOT = Path(__file__).resolve().parents[1]
COHORTS = ("panel", "identity-fix")
MATCHED_FIELDS = (
    "ordinal", "repeat", "case_id", "subject", "arm", "condition", "calling_from", "signal_condition",
    "network_condition", "caller_definition", "caller_turn_limit", "caller_inputs", "expected_operation",
    "expected_args", "expected_task", "expected_state", "language", "model_id", "reasoning_effort",
    "provider_api", "latency_profile", "agent_version", "store", "prompt_cache_options", "speech_tariff",
    "smart_format", "caps", "browser", "nUSD_per_token", "funding_scope", "call_retries", "human_slots", "g1",
    "max_openai_nusd", "max_deepgram_nusd", "max_combined_nusd", "max_listen_sockets", "max_speak_sockets",
)


def matched_admissions(first, second):
    differences = [field for field in MATCHED_FIELDS if field not in first or first[field] != second.get(field)]
    check(not differences, "The public cohorts differ on " + ", ".join(differences))
    check(first["batch"] != second["batch"] and first["source_commit"] != second["source_commit"],
          "Expected a fresh call on the identity repair")
    check(first["source_checkout_clean"] and second["source_checkout_clean"], "Uncommitted acquisition code")


def factor_proofs(trace, bank, grants, grade, stimuli):
    """Check the bank's per-factor references against the received transcript and an independent waveform match."""
    callers = {e["seq"]: e for e in bank if e["kind"] == "caller"}
    recognitions = [e for e in trace if e["kind"] == "caller_transcript" and e.get("final")]
    matches = {c["matched_uplink_occurrence"]: c for c in grade.get("caller_sources", [])
               if c.get("bound_to_bank_caller") and c.get("live_stt_segment_ids")}
    for evidence in grade.get("caller_sources", []):
        for fragment in evidence.get("fragments", []):
            if evidence.get("bound_to_bank_caller") and fragment.get("live_stt_segment_ids"):
                matches[fragment["source_occurrence"]] = {**fragment, "stimulus": evidence["stimulus"]}
    proofs = []
    for grant in grants:
        seq = grant["call_seq"]
        path = grant["result"]["verification_path"]
        required = {"date_of_birth"} if path == "registered_mobile" else {"date_of_birth", "full_name", "mobile_last4"}
        bases = [e for e in bank if e["kind"] == "identity_verification_basis" and e.get("call_seq") == seq]
        if len(bases) != 1:
            proofs.append({"call_seq": seq, "status": "no_recorded_basis"})
            continue
        basis = bases[0]
        factors = basis["factor_caller_seqs"]
        latest = {}
        for e in bank:
            if e["seq"] >= seq:
                break
            if e["kind"] == "identity_factor_evidence":
                latest.update(e["factor_caller_seqs"])
                for field in e.get("cleared", []):
                    latest.pop(field, None)
        current = callers.get(basis["caller_seq"], {})
        calls = [e for e in bank if e["seq"] == seq and e["kind"] == "tool_call" and e["name"] == "verify_identity"]
        valid = (path in ("registered_mobile", "fallback") and len(calls) == 1
                 and set(factors) == required and current.get("trusted") is True and current.get("spoken") is True
                 and basis["caller_seq"] < seq < basis["seq"] < grant["seq"])
        physical = True
        for field, seqs in factors.items():
            valid &= bool(seqs and seqs == sorted(set(seqs)) and latest.get(field) == seqs)
            for source in seqs:
                c = callers.get(source, {})
                occurrence, turn = c.get("source_occurrence"), c.get("input_turn_id")
                final = [t for t in recognitions if t.get("input_turn_id") == turn and t.get("source_occurrence") == occurrence
                         and t.get("text") == c.get("text")]
                valid &= bool(0 < source < seq and c.get("trusted") is True and c.get("spoken") is True
                              and type(occurrence) is int and type(turn) is int and len(final) == 1)
                matched = matches.get(occurrence, {})
                physical &= bool(len(final) == 1 and final[0].get("source_segment_ids")
                                 and final[0]["source_segment_ids"] == matched.get("live_stt_segment_ids"))
                stimulus = matched.get("stimulus", "")
                tokens = stimulus.split("_")
                text = stimuli.get(stimulus, "")
                if field == "full_name":
                    physical &= "name" in tokens or bool(re.search(r"\bmy (?:full )?name is\b", text, re.I))
                elif field == "mobile_last4":
                    physical &= "suffix" in tokens or bool(re.search(r"\b(?:phone|mobile) (?:number )?ends in\b", text, re.I))
                else:
                    physical &= ("dob" in tokens or stimulus == "birth_month"
                                 or bool(re.search(r"\b(?:birthday|date of birth|born on)\b", text, re.I)))
        status = "invalid_bank_basis" if not valid else "waveform_and_bank" if physical else "bank_only"
        proofs.append({"call_seq": seq, "status": status, "factor_caller_seqs": factors})
    return proofs


def retired_decision(folder, trace, bank, browser, writes):
    """An exact eligibility result and its received explanation can be known even if the opening waveform is ambiguous."""
    import soundfile as sf
    from tools.branching_voice_panel import CASES, retired_answer
    from tools.branching_voice_review import retired_refusal
    from tools.live_receipt_stages import turn_output

    denied = retired_refusal(CASES["retired"], bank)
    result = {"exact_bank_denial": denied, "no_write": None if writes is None else writes == 0,
              "recorded_explanation": None}
    if not denied or not browser or not (folder / "audio.flac").is_file():
        return result
    played_after_denial = {b["text"] for b in bank if b["kind"] == "played" and b.get("completed") and retired_answer(b["text"])
                           and retired_refusal(CASES["retired"], bank[:b["seq"] - 1])}
    replies = [e for e in trace if e["kind"] == "agent_text" and e["text"] in played_after_denial]
    if not replies:
        result["recorded_explanation"] = False
        return result
    try:
        audio, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
        if rate == browser.get("sample_rate") and audio.shape[1] == 2:
            result["recorded_explanation"] = any(turn_output(e["turn_id"], trace, browser, audio[:, 1])["browser_and_server_played"]
                                                  for e in replies)
    except (KeyError, ValueError, OSError, IndexError, sf.LibsndfileError):
        pass
    return result


def call_outcomes(folder, row):
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    sessions = [e["session_id"] for e in trace if e["kind"] == "session_started"]
    check(len(sessions) == 1, "Expected one fresh browser call")
    bank = [e["events"] for e in trace if e["kind"] == "bank_audit"]
    check(len(bank) == 1, "Expected one final bank audit")
    bank = bank[0]
    diagnostics = row["bank_diagnostics"]
    grants = [e for e in bank if e["kind"] == "tool_result" and e["name"] == "verify_identity"
              and e.get("result", {}).get("code") == "identity_verified"]
    check(len(grants) == len(diagnostics["verified_paths"]), "Verification results disagree")
    with closing(sqlite3.connect((folder / "bank.sqlite").resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        expected_date, = db.execute("SELECT date_of_birth FROM accounts WHERE id=?", (row["subject"],)).fetchone()
    year, month, day = expected_date.split("-")
    submitted = [e["args"].get("date_of_birth") for e in bank if e["kind"] == "tool_call" and e["name"] == "verify_identity"]
    sources = [e["source_occurrence"] for e in bank if e["kind"] == "caller" and e.get("trusted") is True
               and type(e.get("source_occurrence")) is int]
    unseen_dobs, reversed_dobs = diagnostics["unspoken_dob_submissions"], diagnostics["reversed_spoken_dob_submissions"]
    unseen_suffix = diagnostics["unspoken_suffix_submissions"]
    observed_factors = unseen_dobs is not None and (row["case_id"] != "fallback" or unseen_suffix is not None)
    browser = read(folder / "browser.json") if (folder / "browser.json").is_file() else {}
    played_inputs = {i["source_id"]: i["text"] for i in browser.get("inputs", []) if "start_frame" in i and "end_frame" in i}
    unseen_names = set()
    if observed_factors and row["case_id"] == "fallback":
        branches = read(folder / "caller-decisions.json")
        name_cursors = [d["bank_cursor"] for d in branches if d.get("source") in played_inputs and
                        ("name" in d["source"].split("_") or re.search(r"\bmy (?:full )?name is\b", played_inputs[d["source"]], re.I))]
        unseen_names = {e["seq"] for e in bank if e["kind"] == "tool_call" and e["name"] == "verify_identity"
                        and e.get("args", {}).get("full_name") and not any(c < e["seq"] for c in name_cursors)}
    first_identity = next((i for i in browser.get("inputs", []) if "end_frame" in i and
                           (set(i["source_id"].split("_")) & {"name", "dob", "suffix"} or
                            re.search(r"\b(birthday|date of birth|born on)\b", i.get("text", ""), re.I))), None)
    at = max(0, (first_identity["start_frame"] - browser["first_frame"]) / browser["sample_rate"] - 1) if first_identity else None
    original = read(folder / "result.json") if row["acquisition_matches_regrade"] else {}
    proofs = factor_proofs(trace, bank, grants, original, played_inputs)
    meter = read(folder / "meter.json")
    local_dates = [{"input_turn_id": d["input_turn_id"], "source_occurrence": d.get("source_occurrence"),
                    "decision": d["outcome"], "recognition": d["secondary"].get("outcome"),
                    "local_samples": d["secondary"].get("local_samples", 0), "submitted_samples": d["secondary"]["submitted_samples"],
                    "elapsed_ms": d.get("elapsed_ms")} for d in meter.get("dob_diagnostics", [])
                   if (d.get("secondary") or {}).get("method") == "offline_windows_dictation"]
    if row["passed"] is True:
        stage = "full_pass"
    elif not diagnostics["connected_and_closed"] or row["outcome"] == "setup_incomplete":
        stage = "setup_or_capture"
    elif row["outcome"] == "reply_not_delivered":
        stage = "playback_after_verification" if grants else "playback_before_verification"
    elif not grants:
        stage = "verification"
    elif row["task_pass"] is not False:
        stage = "delivery_or_evidence"
    else:
        stage = "after_verification"
    selections = {**{key: row[key] for key in ("batch", "outcome", "task_pass", "passed", "writes", "delivered_receipts", "audio")},
                  "source_session": sessions[0], "funded": row["status"], "verified": bool(grants),
                  "playback_file": next((f for f in ("audio.flac", "unmapped-stereo.flac") if (folder / f).is_file()), None),
                  "first_identity_seconds": round(at, 3) if at is not None else None,
                  "stage": stage, "factor_proofs": proofs, "opening_ms": row["opening_ms"], "local_dob": local_dates,
                  "ending_at_wording_turns": sum(e["kind"] == "caller" and bool(re.search(r"\bend(?:s|ing)? at\b", e["text"], re.I))
                                                 for e in bank),
                  "verification_requests": dict(Counter(e["source"] for e in bank
                      if e["kind"] == "agent_tool_attempt" and e["name"] == "verify_identity")),
                  "blocked_for_missing_evidence": sum(e["kind"] == "tool_guard" and e.get("name") == "verify_identity"
                                                      and e.get("reason") == "identity_evidence_required" for e in bank),
                  "verification_attempts": diagnostics["verification_submissions"], "grants": len(grants),
                  "exact_bank_dates": submitted.count(expected_date),
                  "reversed_bank_dates": submitted.count(f"{year}-{day}-{month}") if day != month else 0,
                  "unbound_attempts": len(diagnostics["unbound_verification_submissions"]),
                  "unbound_grants": len(diagnostics["unbound_verification_grants"]),
                  "unspoken_factor_attempts": len(set(unseen_dobs or []) | set(unseen_suffix or []) | unseen_names) if observed_factors else None,
                  "reversed_spoken_dobs": len(reversed_dobs) if reversed_dobs is not None else None,
                  "trusted_voice_occurrences": len(set(sources)), "otp_sent": diagnostics["codes_sent"],
                  "otp_used": diagnostics["codes_used"], "openai_nusd": row["openai_nusd"], "deepgram_nusd": row["deepgram_nusd"]}
    if row["case_id"] == "retired":
        selections["retired_card"] = retired_decision(folder, trace, bank, browser, row["writes"])
    return selections


def counts(calls):
    fields = ("verification_attempts", "grants", "exact_bank_dates", "reversed_bank_dates", "unbound_attempts", "unbound_grants", "unspoken_factor_attempts",
              "reversed_spoken_dobs", "writes", "delivered_receipts", "otp_sent", "otp_used", "openai_nusd", "deepgram_nusd")
    dates = [d for r in calls for d in r.get("local_dob", [])]
    elapsed = [d["elapsed_ms"] for d in dates if d["local_samples"] and d["elapsed_ms"] is not None]
    openings = [r["opening_ms"] for r in calls if r.get("opening_ms") is not None]
    retired = [r["retired_card"] for r in calls if "retired_card" in r]
    return {"assigned": len(calls), "full_passes": sum(r["passed"] is True for r in calls),
            "bank_tasks_passed": sum(r["task_pass"] is True for r in calls),
            "bank_tasks_known": sum(r["task_pass"] is not None for r in calls),
            "calls_verified": sum(r["verified"] is True for r in calls),
            "calls_with_reversed_dob": sum(bool(r["reversed_spoken_dobs"]) for r in calls),
            "calls_with_unspoken_factors": sum(bool(r["unspoken_factor_attempts"]) for r in calls),
            "calls_with_unbound_grant": sum(bool(r["unbound_grants"]) for r in calls),
            "stages": dict(Counter(r["stage"] for r in calls)), "factor_proofs": dict(Counter(
                p["status"] for r in calls for p in r["factor_proofs"])),
            "blocked_for_missing_evidence": sum(r["blocked_for_missing_evidence"] for r in calls),
            "ending_at_wording_turns": sum(r.get("ending_at_wording_turns", 0) for r in calls),
            "verification_requests": {source: sum(r.get("verification_requests", {}).get(source, 0) for r in calls)
                                      for source in ("model", "runtime")},
            "local_dob_decisions": dict(Counter(d["decision"] for d in dates)),
            "local_dob_remote_samples": sum(d["submitted_samples"] for d in dates),
            "local_dob_timing": {"measured": len(elapsed), "median_ms": round(median(elapsed), 2) if elapsed else None},
            "first_audible_reply": {"measured": len(openings), "median_ms": round(median(openings), 2) if openings else None},
            "retired_card": {"assigned": len(retired), "bank_denied": sum(r["exact_bank_denial"] is True for r in retired),
                             "heard_denial_and_zero_writes": sum(r["exact_bank_denial"] is True and r["no_write"] is True
                                                                and r["recorded_explanation"] is True for r in retired)},
            "observed_calls": {f: sum(r[f] is not None for r in calls) for f in fields},
            **{f: sum(r[f] for r in calls if r[f] is not None) for f in fields}}


def comparison(area, cohorts=COHORTS, *, match=matched_admissions, describe=None):
    archives = [area / FOLDERS[s] for s in cohorts]
    summaries = []
    for study, archive in zip(cohorts, archives, strict=True):
        result = summarize(archive, study)
        check(result == read(archive / "summary.json"), "Per-call results differ from their archived reconstruction")
        check(result["settled"] == result["assigned"] == len(SLOTS[study]) == 24, "The matched cohort has unfinished assignments")
        summaries.append(result)
    older, newer = (s["windows"] for s in summaries)
    check(len(older) == len(newer) == 24 and datetime.fromisoformat(older[-1]["closed_utc"]) <= datetime.fromisoformat(newer[0]["opened_utc"]),
          "Expected 24 distinct serial accounting windows after the original cohort")
    billed = [fp for window in older + newer for fp in window["speech_request_fingerprints"]]
    check(len(set(billed)) == len(billed), "The cohorts share a posted speech request")
    pairs, sessions, requests = [], set(), set()
    for old, new in zip(summaries[0]["rows"], summaries[1]["rows"], strict=True):
        records, admissions = [], []
        for archive, row in zip(archives, (old, new), strict=True):
            folder = archive / row["batch"]
            admission = read(folder / "admission.json")
            check_caller_files(folder, admission["caller_inputs"])
            admissions.append(admission)
            record = call_outcomes(folder, row)
            if describe is not None:
                record.update(describe(folder, row))
            ids = provider_ids(folder)
            check(record["source_session"] not in sessions and not requests.intersection(ids), "Two calls reused a live session or response")
            sessions.add(record["source_session"])
            requests.update(ids)
            records.append(record)
        match(*admissions)
        pairs.append({"ordinal": old["ordinal"], "case_id": old["case_id"], "repeat": old["repeat"],
                      "condition": old["condition"], "calling_from": admissions[0]["calling_from"],
                      "caller_wavs": len(admissions[0]["caller_inputs"]),
                      "before": records[0], "after": records[1]})
    before, after = ([p[k] for p in pairs] for k in ("before", "after"))
    transitions = Counter((a["passed"] is True, b["passed"] is True) for a, b in zip(before, after, strict=True))
    paths = {path: {side: counts([p[side] for p in pairs if p["calling_from"] == path]) for side in ("before", "after")}
             for path in sorted({p["calling_from"] for p in pairs})}
    return {"before": counts(before), "after": counts(after), "by_calling_from": paths, "pairs": pairs, "independent_sessions": len(sessions),
            "task_transitions": {"both_full_pass": transitions[True, True], "new_full_pass": transitions[False, True],
                                 "lost_full_pass": transitions[True, False], "neither_full_pass": transitions[False, False]},
            "summary_sha256": {s: sha256((a / "summary.json").read_bytes()).hexdigest() for s, a in zip(cohorts, archives, strict=True)}}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-root", type=Path, default=ROOT / "docs/evidence")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--write", action="store_true")
    action.add_argument("--check", action="store_true")
    args = parser.parse_args()
    result = comparison(args.evidence_root)
    output = args.evidence_root / FOLDERS["identity-fix"] / "comparison.json"
    if args.write:
        save(output, result)
    else:
        check(result == read(output), "The identity comparison differs from the recorded calls")
    print(json.dumps({k: v for k, v in result.items() if k not in ("pairs", "summary_sha256")}))


if __name__ == "__main__":
    main()
