"""Read-only review of the fixed public Luna sizing evidence and seven resource envelopes."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import sqlite3
import wave
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from runner.calibration import select_cases
from runner.budget import Caps, ceiling, dollars
from runner.calls import outcome_group, regrade, text_call
from runner.paired_caps import proposal
from runner.paired_profile import ROOT
from runner.paired_qualification import metric, model_amount
from runner.type_caps import assignments, wave_bounds, workload
from runner.waves import _api_tolerance, _billing_difference, balance_amount
from tools.live_receipt_funding import check, plan_sha256


PUBLIC_SMOKE = ROOT / "docs/evidence/public-smoke-paired-luna-text-v1"
ACQUISITION = "089b3bdd2c5d767f4c7af4edc461cbd5e330928a"
SMOKE_PLAN = "8539dd863bf22f878b36414df7bf7663d399a0948c1f1aba96b9d8b91f04b6dd"
SMOKE_SOURCE_SHA = "b664b596f3d5eab0e049129335b21dffa91d55325969033480bb14bb17251229"
ARCHIVE = ROOT / "docs/evidence/paired-luna-sizing-review"
DIGIT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")


def digits(text):
    pattern = r"\b(?:" + "|".join(DIGIT_WORDS) + r")(?:[ -]+(?:" + "|".join(DIGIT_WORDS) + r")){3}\b"
    return re.sub(pattern, lambda match: "".join(str(DIGIT_WORDS.index(word)) for word in
                                                 re.split(r"[ -]+", match[0])), text.casefold())


def wording(case, row, spec):
    """Prove the two observed alternative question forms against returned facts and independent caller evidence."""
    audit = row["audit"]
    observed = next((v for v in row["grade"].get("clarification_evidence", []) if v["from"] == spec["from"]), {})
    events = {e["seq"]: e for e in audit}
    lookup, played, detail = (events.get(observed.get(k), {}) for k in ("lookup_seq", "question_seq", "detail_seq"))
    if not (lookup.get("kind") == "tool_result" and lookup.get("name") == spec["lookup"] and lookup.get("ok") is True
            and played.get("kind") == "played" and played.get("completed") is True and detail.get("kind") == "caller"
            and detail.get("trusted") is True and detail.get("spoken") is True):
        return None
    opening = next((t["seq"] for t in row["caller_truth"] if t["node"] == spec["from"]), None)
    truth = next((t for t in row["caller_truth"] if t["seq"] == detail["seq"] and t["node"] in spec["replies"]), None)
    call = events.get(lookup.get("call_seq"), {})
    verify = [e for e in audit if e["seq"] < lookup["seq"] and e.get("kind") == "tool_result"
              and e.get("name") == "verify_identity"]
    if not (opening is not None and truth and opening < call.get("seq", -1) < lookup["seq"] < played["seq"] < detail["seq"]
            and call.get("kind") == "tool_call" and call.get("name") == spec["lookup"] and verify
            and verify[-1].get("result", {}).get("account_id") == case["subject"]
            and verify[-1]["result"].get("code") == "identity_verified"):
        return None
    if any(verify[-1]["seq"] < e["seq"] < detail["seq"] and (e["kind"] == "state_delta" or
           e["kind"] == "tool_call" and e["name"] in ("verify_identity", "handoff_to_human")) for e in audit):
        return None
    refs = {r["target"] for r in case["nodes"][truth["node"]].get("references", ()) if r.get("refines") == spec["from"]}
    if len(refs) != 1 or not refs <= set(spec["candidates"]):
        return None
    target = refs.pop()
    question = digits(played["text"]).strip()
    answer = digits(detail["text"])
    if spec["lookup"] == "list_cards":
        items = [r for r in lookup["result"]["cards"] if r["id"] in spec["candidates"]]
        match = re.fullmatch(r"there are two active credit cards ending in (\d{4}) and (\d{4})\. which one did you misplace\?", question)
        if not (match and len(items) == 2 and {r["id"] for r in items} == set(spec["candidates"])
                and all(r["card_type"] == "credit" and r["status"] == "active" for r in items)
                and len(set(match.groups())) == 2 and set(match.groups()) == {r["last4"] for r in items}):
            return None
        chosen = [r for r in items if re.search(r"\b" + re.escape(r["last4"]) + r"\b", answer)]
        target_arg, identifiers = "card_id", {target, next(r["last4"] for r in items if r["id"] == target)}
    elif spec["lookup"] == "list_purchases":
        items = [r for r in lookup["result"]["purchases"] if r["id"] in spec["candidates"]]
        match = re.fullmatch(r"i found two ([^.?!]+) purchases\. which one do you mean: the one on "
                             r"([a-z]+ [0-9]{1,2}) or ([a-z]+ [0-9]{1,2})\?", question)
        if not (match and len(items) == 2 and {r["id"] for r in items} == set(spec["candidates"])
                and all(r["merchant"].casefold() == match[1] for r in items)):
            return None
        dates = {r["id"]: date.fromisoformat(r["posted_on"]) for r in items}
        alternatives = {f"{d.strftime('%B').casefold()} {d.day}" for d in dates.values()}
        if len(alternatives) != 2 or {match[2], match[3]} != alternatives:
            return None
        chosen = []
        for r in items:
            d = dates[r["id"]]
            m = re.escape(d.strftime("%B").casefold())
            if re.search(rf"\b(?:{d.day} {m}|{m} {d.day})\b", answer):
                chosen.append(r)
        target_arg, identifiers = "transaction_id", {target}
    else:
        return None
    actions = [e for e in audit if e["kind"] == "tool_call" and e["name"] == spec["action"]]
    if (len(chosen) != 1 or chosen[0]["id"] != target or not actions
            or any(e["seq"] <= detail["seq"] or e.get("args", {}).get(target_arg) not in identifiers for e in actions)):
        return None
    writes = [e for e in audit if e["kind"] == "state_delta" and e.get("action") == spec["action"]]
    if not writes or any(e["args"].get(target_arg) not in identifiers for e in writes):
        return None
    for e in writes:
        readback, affirmative = events.get(e.get("readback_seq"), {}), events.get(e.get("affirmative_seq"), {})
        proposal = next((p for p in audit if p["kind"] == "proposal" and p["proposal_id"] == e["proposal_id"]), {})
        if not (proposal.get("account_id") == case["subject"] and proposal.get("action") == spec["action"]
                and proposal.get("args") == e["args"] and proposal["seq"] < readback.get("seq", -1)
                and readback.get("text") == proposal["readback"]
                and readback.get("proposal_id") == affirmative.get("proposal_id") == e["proposal_id"]
                and readback.get("kind") == "played" and readback.get("completed") is True and
                affirmative.get("kind") == "caller" and affirmative.get("intent") == "affirmative"
                and affirmative.get("trusted") is True and affirmative.get("spoken") is True
                and detail["seq"] < readback["seq"] < affirmative["seq"] < e["seq"]):
            return None
    return {"from": spec["from"], "returned_candidates": sorted(spec["candidates"]), "chosen_target": target,
            "lookup_seq": lookup["seq"], "played_seq": played["seq"], "played": played["text"],
            "detail_seq": detail["seq"], "heard_detail": detail["text"], "action_calls": [e["seq"] for e in actions],
            "writes": [{k: e[k] for k in ("seq", "readback_seq", "affirmative_seq")} for e in writes]}


def adjudicate(case, row):
    check(row["expected"] == case["expected"] and regrade(row) == row["grade"], "Original grade or public oracle differs")
    failures = row["grade"]["failures"]
    evidence = []
    for f in failures:
        if f.get("check") != "clarification" or f.get("reason") != "not_a_candidate_selection_question":
            continue
        spec = next((s for s in case["expected"].get("clarifications", []) if s["from"] == f.get("from")), None)
        if spec and (facts := wording(case, row, spec)):
            evidence.append(facts)
    return {"grounded_wording": evidence, "only_failure_is_wording": bool(evidence) and len(evidence) == len(failures)}


def public_controls(cases):
    results = []
    for case in cases:
        perfect, _ = text_call(case, {}, "perfect")
        idle, _ = text_call(case, {}, "do-nothing")
        change = outcome_group(case) == "change"
        check(perfect["grade"] == regrade(perfect) and perfect["grade"]["passed"], "Public perfect control failed")
        check(idle["grade"] == regrade(idle) and not (change and idle["grade"]["passed"]), "Required change passed inactivity")
        results.append({"scenario": case["id"], "change_required": change, "perfect_pass": perfect["grade"]["passed"],
                        "do_nothing_pass": idle["grade"]["passed"]})
    return results


def read_rows(path):
    data = path.read_bytes()
    return [json.loads(line) for line in data.splitlines()], sha256(data).hexdigest()


def verify_official(evidence, rows, opening, ended, decision):
    """Match one posted public pilot to the official window, socket evidence, and row meters."""
    before, after, usage = (evidence["evidence"][k] for k in ("opening", "closing", "usage"))
    check(before == opening and evidence["result"] == decision and decision["status"] in ("posted", "deferred_to_first_measured_wave"),
          "The archived public billing decision or opening differs")
    batch = "calibration/" + rows[0]["call_id"].rsplit("-", 1)[0]
    check(decision["batch"] == batch and all(r["call_id"].rsplit("-", 1)[0] == batch.split("/", 1)[1] for r in rows)
          and all(r["attempt"] == 1 for r in rows), "Public first-attempt acoustic cohort required for this review")
    check(before["project_fingerprint"] == after["project_fingerprint"] == usage["project_fingerprint"]
          and before["utc"] == usage["start_utc"] and ended["utc"] == usage["end_utc"]
          and datetime.fromisoformat(before["utc"]) < datetime.fromisoformat(ended["utc"]) <= datetime.fromisoformat(after["utc"]),
          "Official project or public acquisition interval differs")
    meters = usage["request_meters"]
    fingerprints = [m["fingerprint"] for m in meters]
    endpoints = Counter(m["endpoint"] for m in meters)
    check(usage["status"] == "complete" and not usage["unexpected_endpoints"] and set(endpoints) == {"listen", "speak"}
          and endpoints == usage["requests_by_endpoint"] and len(fingerprints) == len(set(fingerprints)) == usage["requests"]
          and all(re.fullmatch(r"[0-9a-f]{64}", f) for f in fingerprints)
          and sha256("\n".join(sorted(fingerprints)).encode()).hexdigest() == usage["request_set_sha256"],
          "Official acoustic request fingerprints or endpoint totals differ")
    check(sum(Decimal(m["provider_cost_usd"]) for m in meters) == Decimal(usage["provider_cost_usd"])
          and sorted(Decimal(m["processed_seconds"]) for m in meters if m["endpoint"] == "listen")
              == sorted(map(Decimal, usage["stt_connection_seconds"]))
          and sorted(m["characters"] for m in meters if m["endpoint"] == "speak") == sorted(usage["tts_connection_characters"]),
          "Official per-request dollars or speech units differ")
    records = []
    local_dob = {}
    for row in rows:
        s = row["speech_billing"]
        records.append((row["call_id"], ceiling(True, caps=Caps(**row["caps"]), model_id=row["model_id"]).deepgram,
                        s["regular_nusd"], s["rounded_seconds"], s["submitted_tts_characters"], row.get("llm_nusd"),
                        json.dumps(s["samples_per_connection"])))
        ids = {d[field] for d in s.get("dob_recovery_submissions", [])
               for field in ("primary_request_id", "secondary_request_id") if d.get(field)}
        for d in row.get("dob_diagnostics", []):
            replay = d.get("secondary") or {}
            ids.update(replay[field] for field in ("primary_request_id", "secondary_request_id") if replay.get(field))
        if ids:
            local_dob[row["call_id"]] = sorted(sha256(value.encode()).hexdigest() for value in ids)
    confirmed_stt = {m["fingerprint"] for m in meters if m["endpoint"] == "listen"}
    check(all(f in confirmed_stt for group in local_dob.values() for f in group),
          "Locally recorded DOB request identity differs from the official speech interval")
    limit, regular, seconds, chars = (sum(r[i] for r in records) for i in (1, 2, 3, 4))
    opening_nusd, _ = balance_amount(before)
    closing_nusd, _ = balance_amount(after)
    drop = opening_nusd - closing_nusd
    tolerance = _api_tolerance(usage, before, after)
    check(decision["console_drop_nusd"] == drop and decision["regular_nusd"] == regular
          and decision["reserved_deepgram_nusd"] == limit and decision["rounded_seconds"] == seconds
          and decision["submitted_tts_characters"] == chars and decision["complete_attempts"] == len(rows)
          and endpoints["listen"] == sum(len(json.loads(r[6])) for r in records) and endpoints["speak"] == len(records)
          and (dollars(usage["provider_cost_usd"]) == 0 or drop > 0)
          and _billing_difference(usage, drop, regular, tolerance, seconds, chars, limit, records) is None,
          "Public acoustic receipts do not account for the project debit")
    return {"batch": batch, "status": decision["status"], "project_fingerprint": before["project_fingerprint"],
            "opening_utc": before["utc"], "ended_utc": ended["utc"], "closing_utc": after["utc"],
            "opening_nusd": opening_nusd, "closing_nusd": closing_nusd, "actual_debit_nusd": drop,
            "provider_reported_nusd": dollars(usage["provider_cost_usd"]), "provider_rounding_tolerance_nusd": tolerance,
            "request_set_sha256": usage["request_set_sha256"], "request_counts": dict(endpoints),
            "local_rounded_seconds": seconds, "official_processed_seconds": usage["actual_processed_seconds"],
            "submitted_synthesis_characters": chars, "reserved_deepgram_nusd": limit,
            "local_dob_socket_fingerprints": local_dob,
            "complete_local_primary_and_synth_socket_fingerprints": all(bool(r["speech_billing"].get("request_meters")) for r in rows)}


def verify_journal(directory, rows, cases, stage):
    with ZipFile(directory / "journal.zip") as archive:
        check(archive.namelist() == [".run.sqlite"], "Unexpected public journal archive")
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(archive.read(".run.sqlite"))
            db.execute("PRAGMA query_only=ON")
            run_id, raw_config = db.execute("SELECT id,config FROM run").fetchone()
            jobs = list(db.execute("SELECT id,plan,attempt,state,record,receipt FROM jobs ORDER BY id"))
    config = json.loads(raw_config)
    check(config["stage_sha256"] == plan_sha256({k: v for k, v in config.items() if k != "stage_sha256"})
          and config["stage"] == stage and config["purpose"] == "paired_luna_public_calibration"
          and config["case_sha256"] == plan_sha256(cases) and len(rows) == len(jobs) == len(cases), "Public sizing journal differs")
    waveforms = None
    if stage == "acoustic":
        waveforms = json.loads((directory / "caller-wavs.json").read_bytes())
        check(config["caller_audio_sha256"] == plan_sha256(waveforms), "Public caller WAV digest differs")
    for (index, document, attempt, state, stored, receipt), row, case in zip(jobs, rows, cases, strict=True):
        check(json.loads(stored) == row and [case, row["condition"], 1] == json.loads(document)
              and row["stage_sha256"] == config["stage_sha256"] and row["call_id"] == f"{run_id}-{index + 1}"
              and state == "done" and attempt == row["attempt"], "Public sizing projection differs from its original journal")
        if waveforms:
            check(row["caller_audio_sha256"] == config["caller_audio_sha256"]
                  and all(waveforms[case["id"]][a["node"]] == a["source_wav_sha256"] for a in row["audio_sources"]),
                  "Caller observations differ from the sealed public waveforms")
        else:
            amount = model_amount(row, set())
            check((receipt is None and amount is None) or (receipt is not None and
                  json.loads(receipt) == {"llm": amount, "deepgram": 0, "caller_tts": 0}),
                  "Public long-text receipt differs from the canonical journal")
    return config["stage_sha256"]


def verify_smokes(rows, directory):
    admission = json.loads((directory / "source-admission.json").read_bytes())
    published = json.loads((directory / "source-summary.json").read_bytes())
    check(admission["plan_sha256"] == SMOKE_PLAN == plan_sha256({k: v for k, v in admission.items() if k != "plan_sha256"})
          and published["plan_sha256"] == SMOKE_PLAN and published["complete"] and published["arms"]["v0"]["assigned"] == 10,
          "Public smoke source appointment differs")
    slots = [(f"{admission['batch']}-{i}", item[0], item[2]) for i, item in enumerate(admission["slots"], 1) if item[1] == "v0"]
    check(slots == [(r["call_id"], r["scenario_id"], r["repeat"]) for r in rows]
          and all(r["plan_sha256"] == SMOKE_PLAN for r in rows), "Smoke extraction differs from the predeclared v0 slots")
    arm = published["arms"]["v0"]
    check(arm["passed"] == sum(r["grade"]["passed"] is True for r in rows)
          and arm["provider_requests"] == sum(len(r["model_events"]) for r in rows)
          and arm["settled_openai_nusd"] == sum(r["llm_nusd"] for r in rows) and arm["held_openai_nusd"] == 0,
          "Archived public v0 smoke receipts differ")


def archived_recordings(directory, rows):
    expected = {r["audio_path"]: r for r in rows if r.get("audio_path")}
    with ZipFile(directory / "direct-pcm-recordings.zip") as z:
        check(set(z.namelist()) == set(expected), "Direct recording inventory differs")
        result = []
        for path, row in expected.items():
            check(path == f"audio/{row['call_id']}.wav" and row.get("audio", {}).get("origin") == "direct_turn_sequence",
                  "Unexpected direct PCM recording path or origin")
            with z.open(path) as stream:
                raw_sha = sha256(stream.read()).hexdigest()
            with z.open(path) as stream, wave.open(stream) as audio:
                result.append({"id": row["call_id"], "member": path, "wav_sha256": raw_sha, "sample_rate": audio.getframerate(),
                               "samples": audio.getnframes(), "channels": audio.getnchannels()})
        return result


def reviewed_misses(path, rows, report_rows):
    authored = json.loads(path.read_bytes())
    failed = {r["call_id"]: r for r in rows if r["grade"]["passed"] is not True}
    adjudications = {r["id"]: r["adjudication"] for r in report_rows}
    check(set(authored) == set(failed), "Every original failed or ungraded row needs a public disposition")
    result = []
    for call_id, row in failed.items():
        d = authored[call_id]
        check(d["class"] in ("agent-behaviour", "measurement-stage", "verification-stage", "otp-stage",
                             "wiring", "resource-envelope", "infrastructure") and
              d["original_reason"] == row["grade"]["reason"] and d["termination"] == row["termination"] and d["explanation"],
              "Public disposition does not belong to its original row")
        if d["class"] == "measurement-stage":
            check(adjudications[call_id]["only_failure_is_wording"], "An unsupported wording outcome cannot be excused")
        audit = {e["seq"]: e for e in row["audit"]}
        evidence = []
        for seq in d["audit_seq"]:
            check(seq in audit, "A public disposition points outside the original audit")
            e = audit[seq]
            evidence.append({k: e[k] for k in ("seq", "kind", "text", "name", "action", "args", "completed", "reason") if k in e}
                            | ({"code": e.get("result", {}).get("code")} if e["kind"] == "tool_result" else {}))
        result.append({"id": call_id, **d, "events": evidence})
    return result


def build(public_dir, *, include_audio=True, archived=None):
    smoke_cases, long_cases = select_cases(ROOT)
    archived = public_dir.resolve() == ARCHIVE.resolve() if archived is None else archived
    archived_smoke = public_dir / "smoke/calls.jsonl"
    stages = [("smoke", archived_smoke if archived else PUBLIC_SMOKE / "calls.jsonl", smoke_cases),
              ("long-text", public_dir / "long-text/calls.jsonl", long_cases)]
    if include_audio:
        check((public_dir / "acoustic/ended.json").is_file(), "Wait for all thirteen public acoustic assignments to close")
        stages.append(("acoustic", public_dir / "acoustic/calls.jsonl", smoke_cases + long_cases))
    seen, metrics, originals, output, hashes, stage_hashes = set(), [], [], [], {}, {}
    for stage, path, cases in stages:
        rows, hashes[stage] = read_rows(path)
        if stage == "smoke":
            rows = [r for r in rows if r["agent_version"] == "v0"]
            if archived:
                verify_smokes(rows, archived_smoke.parent)
        elif archived:
            stage_hashes[stage] = verify_journal(path.parent, rows, cases, stage)
        by_id = {s["id"]: s for s in cases}
        check(len(rows) == len(cases) and {r["scenario_id"] for r in rows} == set(by_id),
              "Complete, unique public sizing assignment required")
        for r in rows:
            case = by_id[r["scenario_id"]]
            check(r.get("split") == case["split"] and r.get("agent_version") == "v0" and
                  r.get("model_id") == "gpt-6-luna" and r.get("provider_api") == "responses" and
                  r.get("condition") == ("clean" if stage == "acoustic" else "text"), "Unexpected public sizing slot")
            reviewed = adjudicate(case, r) if "expected" in r else {"grounded_wording": [], "only_failure_is_wording": False}
            amount = model_amount(r, seen)
            reasons = []
            measured = None
            if amount is None or not r["model_events"]:
                reasons.append("missing_complete_model_receipt")
            else:
                if stage in ("smoke", "acoustic") and r.get("llm_nusd") != amount:
                    reasons.append("local_model_debit_differs")
                try:
                    measured = metric(r, amount, stage)
                except (ValueError, TypeError, KeyError):
                    reasons.append("unverified_resource_dimensions")
            if r["termination"] != "completed":
                reasons.append(r["termination"])
            if not reasons:
                metrics.append(measured)
            originals.append(r)
            writes = [{k: e.get(k) for k in ("seq", "action", "args", "readback_seq", "affirmative_seq")}
                      for e in r.get("audit", []) if e["kind"] == "state_delta"]
            output.append({"id": r["call_id"], "scenario": r["scenario_id"], "type": r["type"], "stage": stage,
                           "termination": r["termination"], "cap_reason": r.get("cap_reason"), "grade": r["grade"],
                           "observed_stages": r.get("stages"), "responses": len(r["model_events"]),
                           "receipt_llm_nusd": amount, "eligible_for_sizing": not reasons, "exclusions": reasons,
                           "measured": measured, "writes": writes, "adjudication": reviewed})
    report = {"acquisition_commit": ACQUISITION, "row_sha256": hashes, "journal_stage_sha256": stage_hashes, "raw_rows": output,
              "public_controls": public_controls(smoke_cases + long_cases), "complete_sizing_cohort": include_audio}
    report["stages"] = {}
    for kind, _, _ in stages:
        group = [r for r in output if r["stage"] == kind]
        report["stages"][kind] = {"assigned": len(group), "raw_task_passes": sum(r["grade"]["passed"] is True for r in group),
                                  "terminations": dict(Counter(r["termination"] for r in group)),
                                  "sizing_eligible": sum(r["eligible_for_sizing"] for r in group),
                                  "model_events": sum(r["responses"] for r in group),
                                  "receipted_llm_nusd": sum(r["receipt_llm_nusd"] for r in group if r["receipt_llm_nusd"] is not None),
                                  "missing_model_receipts": sum(r["receipt_llm_nusd"] is None for r in group)}
    if include_audio:
        directory = public_dir / "acoustic"
        billing = directory / "billing-decision.json"
        result = json.loads(billing.read_bytes()) if billing.is_file() else None
        batch = "calibration/" + next(r["id"].rsplit("-", 1)[0] for r in output if r["stage"] == "acoustic")
        policy = proposal(metrics, batch, plan_sha256(originals))
        official = directory / "official-window.json"
        if official.is_file():
            report["official_window"] = verify_official(json.loads(official.read_bytes()),
                [r for r in originals if r["condition"] == "clean"], json.loads((directory / "opening.json").read_bytes()),
                json.loads((directory / "ended.json").read_bytes()), result)
        if (directory / "direct-pcm-recordings.zip").is_file():
            report["direct_pcm_recordings"] = archived_recordings(directory, [r for r in originals if r["condition"] == "clean"])
        if (public_dir / "assessments.json").is_file():
            report["reviewed_misses"] = reviewed_misses(public_dir / "assessments.json", originals, output)
            report["frozen_pin_obstructions"] = {
                "unusable_for_frozen_operational_gate": [r["id"] for r in output if r["receipt_llm_nusd"] is None or
                    not r["responses"] or r["termination"] in ("infrastructure", "cost_envelope")],
                "misses_with_a_different_evidence_class": [d["id"] for d in report["reviewed_misses"] if d["class"] != "agent-behaviour"]}
        full = assignments()
        report.update(acoustic_billing_decision=result, sizing_policy=policy,
                      support_by_type=dict(Counter(m["type"] for m in metrics)),
                      design_quotas=full, full_design_first_attempts=workload(policy["estimates"], full, model_id="gpt-6-luna"),
                      dev_wave_bounds=wave_bounds(policy["estimates"], model_id="gpt-6-luna"))
    return report


def collect_public(public_dir, ledger, destination):
    """Archive the two completed public sizing journals and their single public posted pilot."""
    check((public_dir / "acoustic/ended.json").is_file(), "The acoustic sizing cohort is still open")
    audio, _ = read_rows(public_dir / "acoustic/calls.jsonl")
    check(len(audio) == 13 and len({r["call_id"].rsplit("-", 1)[0] for r in audio}) == 1
          and all(r.get("condition") == "clean" and r.get("purpose") == "paired_luna_public_calibration" for r in audio),
          "Thirteen public sizing calls must identify the single posted pilot")
    batch = "calibration/" + audio[0]["call_id"].rsplit("-", 1)[0]
    with closing(sqlite3.connect(ledger.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        posted = db.execute("SELECT evidence,result FROM posted_pilots WHERE batch=?", (batch,)).fetchone()
    check(posted is not None, "The public acoustic billing window has not posted")
    for stage in ("long-text", "acoustic"):
        source, target = public_dir / stage, destination / stage
        target.mkdir(parents=True, exist_ok=True)
        files = ["calls.jsonl", "attempts.jsonl"]
        if stage == "acoustic":
            files += ["opening.json", "ended.json", "caller-wavs.json", "billing-decision.json"]
        for name in files:
            shutil.copyfile(source / name, target / name)
        with ZipFile(target / "journal.zip", "w") as archive:
            archive.writestr(ZipInfo(".run.sqlite"), (source / ".run.sqlite").read_bytes(), compress_type=ZIP_DEFLATED)
        if stage == "acoustic":
            with ZipFile(target / "direct-pcm-recordings.zip", "w") as archive:
                for row in audio:
                    member = row.get("audio_path")
                    if member:
                        check(member == f"audio/{row['call_id']}.wav" and re.fullmatch(r"audio/[a-zA-Z0-9_-]+\.wav", member),
                              "Unexpected public recording path")
                        archive.writestr(ZipInfo(member), (source / member).read_bytes(), compress_type=ZIP_DEFLATED)
    target = destination / "smoke"
    target.mkdir(parents=True, exist_ok=True)
    data = (PUBLIC_SMOKE / "calls.jsonl").read_bytes()
    check(sha256(data).hexdigest() == SMOKE_SOURCE_SHA, "Original public two-arm smoke acquisition changed")
    target.joinpath("calls.jsonl").write_bytes(b"".join(line for line in data.splitlines(keepends=True)
                                                if json.loads(line)["agent_version"] == "v0"))
    shutil.copyfile(PUBLIC_SMOKE / "admission.json", target / "source-admission.json")
    shutil.copyfile(PUBLIC_SMOKE / "summary.json", target / "source-summary.json")
    official = {"evidence": json.loads(posted[0]), "result": json.loads(posted[1])}
    (destination / "acoustic/official-window.json").write_text(json.dumps(official, indent=2) + "\n", encoding="utf8")
    return build(destination, archived=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-sizing", type=Path, default=ARCHIVE)
    parser.add_argument("--text-only", action="store_true")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--collect-ledger", type=Path, help="Read only the completed public acoustic pilot row")
    parser.add_argument("--verify", action="store_true", help="Reproduce the archived raw grades, proposal and billing window")
    args = parser.parse_args(argv)
    if args.collect_ledger:
        check(not args.text_only and not args.verify and args.public_sizing.resolve() != ARCHIVE.resolve(),
              "Collect completed public sizing evidence from the original acquisition directory")
        report = collect_public(args.public_sizing, args.collect_ledger, ARCHIVE)
    else:
        report = build(args.public_sizing, include_audio=not args.text_only, archived=True if args.verify else None)
    if args.verify:
        check(not args.text_only and set(report["journal_stage_sha256"]) == {"long-text", "acoustic"}
              and report.get("official_window") and report.get("reviewed_misses")
              and json.loads((args.public_sizing / "review.json").read_bytes()) == report,
              "Public sizing archive differs from independent reconstruction")
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    print(json.dumps({"rows": len(report["raw_rows"]), "eligible": sum(r["eligible_for_sizing"] for r in report["raw_rows"]),
                      "wording_only": [r["id"] for r in report["raw_rows"] if r["adjudication"]["only_failure_is_wording"]],
                      "public_perfect_passes": sum(x["perfect_pass"] for x in report["public_controls"]),
                      "do_nothing_change_passes": sum(x["change_required"] and x["do_nothing_pass"] for x in report["public_controls"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
