"""Compare the four serial public voice assignments against their own earlier recordings, offline."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from statistics import median
from tempfile import NamedTemporaryFile
import wave

import soundfile as sf

from tools.duplex_evidence_review import at, one
from tools.live_receipt_funding import (BASELINE_ASSIGNMENTS, LATENCY_CASES, LUNA_REPAIR_CASES, LUNA_RESPONSES_CASES,
                                       ROUND2_ASSIGNMENTS, check, checked_admission, luna_predecessor, model_cost,
                                       read, save, verify_archive_settlement)
from tools.voice_workflow_evidence import (CARD_ID, CARD_INPUTS, EMI_INPUTS, assess, digest,
                                          receiver_turn_latency, review_artifact)


EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence"
BEFORE = EVIDENCE / "voice-workflow-qa"
AFTER = EVIDENCE / "voice-latency-round2"
LUNA = EVIDENCE / "voice-luna-responses"
REPAIR = EVIDENCE / "voice-luna-repair"
STUDIES = {"latency": (AFTER, LATENCY_CASES), "luna-responses": (LUNA, LUNA_RESPONSES_CASES), "luna-repair": (REPAIR, LUNA_REPAIR_CASES)}
CASES = ("emi-1", "emi-2", "emi-3", "cards-otp")
ARMS = ("before", "after")
LISTEN_LEAD_SECONDS = 1
LISTEN_REPLY_SECONDS = 2
EXAMPLE_CASE = "emi-2"
EXAMPLE_FILE = "listen-emi-2.wav"
READ_ERRORS = (KeyError, IndexError, OSError, TypeError, ValueError, sf.LibsndfileError, sqlite3.Error)
MATCH_FIELDS = ("subject", "agent_version", "browser", "smart_format", "speech_tariff", "caller_inputs",
                "transaction", "term_months", "expected_readback", "expected_actions", "expected_state_sha256",
                "state_oracle_sha256", "frozen_reference_sha256")


def exactly(rows, description):
    check(len(rows) == 1, f"Expected one {description}, found {len(rows)}")
    return rows[0]


def admission(folder, case, arm, *, study="latency"):
    subject = "C032" if case == "cards-otp" else "C018"
    batch = STUDIES[study][1][case]
    if arm == "before":
        batch = "public-consent-repair-" + case if study == "latency" else LATENCY_CASES[case]
    plan = checked_admission(folder, batch)
    if arm == "before":
        fixed = BASELINE_ASSIGNMENTS if study == "latency" else ROUND2_ASSIGNMENTS
        check(plan["plan_sha256"] == fixed[case], "Call differs from the original fixed assignment")
    if study != "latency" and arm == "after":
        check((plan["model_id"], plan["reasoning_effort"], plan["provider_api"]) == ("gpt-6-luna", "none", "responses"),
              "Release assignment does not use GPT-6 Luna on the Responses API")
        if study == "luna-repair":
            check(plan.get("predecessor") == luna_predecessor(EVIDENCE.parents[1], case),
                  "Repair assignment does not bind the immediate Luna recording")
    check(plan["subject"] == subject, "Call belongs to another subject")
    expected = CARD_INPUTS if case == "cards-otp" else EMI_INPUTS
    check([s["source_id"] for s in plan["caller_inputs"]] == expected, "Assigned caller turns differ")
    return plan


def provider_target(requests, bank, attempt, effective):
    """Keep the original provider argument and any later normalization separately observable."""
    returned = [(r, tool) for r in requests for tool in r.get("issued_tools", [])
                if tool["id"] == attempt["provider_tool_call_id"] and tool["name"] == attempt["name"]]
    if len(returned) != 1 or returned[0][0].get("caller_seq") != attempt["caller_seq"]:
        return {"attribution": "original_arguments_unavailable", "requested_args": None}
    event, tool = returned[0]
    raw = tool.get("target_args", {})
    field = "card_id" if "card_id" in effective else "transaction_id"
    sent, executed = raw.get(field), effective[field]
    attribution = "original_arguments_unavailable"
    if isinstance(sent, str):
        if sent.upper() == executed.upper():
            attribution = "model_record_id"
        else:
            attribution = "runtime_resolved"
            lists = [e for e in at(bank, "tool_result", name="list_cards", ok=True) if e["seq"] < attempt["seq"]]
            if field == "card_id" and lists:
                matches = [r["id"] for r in lists[-1]["result"]["cards"] if sent == r["last4"]]
                if matches == [executed]:
                    attribution = "model_unique_card_ending"
    return {"attribution": attribution, "requested_args": {k: raw[k] for k in effective if k in raw},
            "provider_request_id": event["request_id"]}


def target_requests(bank, plan, sources, requests=(), *, actions=None):
    """Match model actions to the actual bank calls on the caller's intended targets."""
    if plan["subject"] == "C032":
        expected = [("block_card", {"card_id": CARD_ID}, "confirmation_required", "suffix"),
                    ("unblock_card", {"card_id": CARD_ID}, "otp_required", "found")]
    else:
        expected = [("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 12}, "confirmation_required", "twelve")]
    verified = []
    for action, args, code, stimulus in expected:
        if actions is not None and action not in actions:
            continue
        source = exactly([s for s in sources if s["stimulus"] == stimulus and s["bound_to_bank_caller"]], "bound " + stimulus)
        caller = exactly(at(bank, "caller", trusted=True, spoken=True, source_occurrence=source["matched_uplink_occurrence"]), "bank caller")
        matches = []
        for attempt in at(bank, "agent_tool_attempt", source="model", name=action):
            outcome = exactly(at(bank, "agent_tool_outcome", source="model", name=action, attempt_seq=attempt["seq"]), "bank outcome")
            inside = [e for e in bank if attempt["seq"] < e["seq"] < outcome["seq"]]
            call = exactly(at(inside, "tool_call", name=action), "submitted " + action)
            check(call["args"] == args and attempt["caller_seq"] >= caller["seq"], f"Premature or wrong model-selected {action} target")
            result = one(at(inside, "tool_result", name=action, call_seq=call.get("seq")))
            if (attempt.get("provider_tool_call_id") and attempt["caller_seq"] == caller["seq"] and
                    outcome["code"] == result.get("result", {}).get("code") == code):
                matches.append({"action": action, "args": args, "provider_tool_call_id": attempt["provider_tool_call_id"],
                                "bank_call_seq": call["seq"], "bank_result": code,
                                **provider_target(requests, bank, attempt, args)})
        verified.append(exactly(matches, f"model-issued {action} bank call"))
    return verified


def turn_metrics(key, browser, wave, rate, trace, speech, requests):
    caller = exactly([c for c in browser["inputs"] if c["source_id"] == key], f"recorded {key} input")
    match = exactly([m for m in speech["matches"] if m["source_id"] == key], f"decoded {key} input")
    final = exactly(at(trace, "caller_transcript", final=True, source_occurrence=match["source_occurrence"]), "final transcript")
    heard = final["input_turn_id"]
    reply = exactly(at(trace, "agent_text", input_turn_id=heard), "reply to that transcript")
    turn = reply["turn_id"]
    audio = receiver_turn_latency(browser, wave, rate, caller, turn)
    offset = browser["first_frame"]
    lo = max(offset, audio["caller_last_voiced_frame"] - LISTEN_LEAD_SECONDS * rate)
    hi = min(browser["end_frame"], audio["receiver_reply_onset_frame"] + LISTEN_REPLY_SECONDS * rate)
    check(not any(g["start_frame"] < hi and lo < g["end_frame"] for g in browser["capture_gaps"]),
          "Listening window includes missing receiver samples")
    segment = trace[trace.index(final) + 1:trace.index(reply)]
    done = exactly(at(segment, "llm_done"), "completed decision between transcript and reply")
    first_audio = exactly(at(trace, "tts_first_audio", turn_id=turn), "first synthesized audio")
    check(final["t_ms"] <= done["t_ms"] <= first_audio["t_ms"], "Server turn clock is out of order")
    wait = sum(w["wait_ms"] for w in at(segment, "confirmation_wait", input_turn_id=heard))
    rows = [r for r in requests if r.get("input_turn_id") == heard]
    attributed = bool(requests) and all(type(r.get("input_turn_id")) is int for r in requests)
    return {"source": key, "reply": reply["text"], "turn_id": turn, "input_turn_id": heard, **audio,
            "listen_from_s": round((lo - offset) / rate, 6), "listen_to_s": round((hi - offset) / rate, 6),
            "transcript_to_decision_ms": round(done["t_ms"] - final["t_ms"], 3),
            "decision_to_tts_ms": round(first_audio["t_ms"] - done["t_ms"], 3), "consent_wait_ms": wait,
            "model_requests": len(rows) if attributed else None,
            "provider_elapsed_ms": round(sum(r["elapsed_ms"] for r in rows), 3)
            if attributed and all(isinstance(r.get("elapsed_ms"), (float, int)) for r in rows) else None}


def inspect_call(folder, case, arm, *, study="latency"):
    card = case == "cards-otp"
    keys = CARD_INPUTS if card else EMI_INPUTS
    names = ("admission.json", "audio.flac", "browser.json", "trace.jsonl", "bank.sqlite",
             "result.json", "review.json", "review-v2.json", "settlement.json", *(("blocked.sqlite",) if card else ()))
    files = {n: digest(folder / n) for n in names if (folder / n).is_file()}
    record = {"status": "missing", "sha256": files, "issues": [], "writes": None, "delivered_receipts": None,
              "acquisition_passed": None, "model_requests": None, "turns": [], "model_targets": [], "target_issues": []}
    if not files:
        return record
    record["status"] = "incomplete"
    try:
        plan = admission(folder, case, arm, study=study)
        record["conditions"] = {key: plan.get(key) for key in MATCH_FIELDS}
        record.update(batch=plan["batch"], plan_sha256=plan["plan_sha256"], baseline=plan.get("baseline"),
                      model_id=plan["model_id"], reasoning_effort=plan["reasoning_effort"], source_commit=plan["source_commit"])
        grade = assess(folder)
        record.update(writes=grade["writes"], delivered_receipts=grade["delivered_receipts"])
        if grade.get("outcome"):
            record.update({k: grade[k] for k in ("outcome", "recognized_opening", "otp_issued", "last_reply", "block_readback") if k in grade})
        if not grade["passed"]:
            record["issues"].append(grade["failed_check"].replace(str(folder.resolve()), "."))
        if "result.json" in files:
            result = read(folder / "result.json")
            record["acquisition_passed"] = result["passed"]
            record["acquisition_failed_check"] = result.get("failed_check")
            check(result["sha256"] == grade["sha256"], "Original acquisition hashes differ from the available evidence")
            if "review.json" in files:
                name, rebuilt = review_artifact(folder, grade)
                if name in files:
                    check(read(folder / name) == rebuilt, "Preserved review differs from independent reconstruction")
        else:
            record["issues"].append("Acquisition grade missing")
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        started = exactly(at(trace, "session_started"), "session start")
        check((started["model_id"], started["reasoning_effort"]) == (plan["model_id"], plan["reasoning_effort"]),
              "Running model profile differs from admission")
        requests = exactly(at(trace, "model_receipts"), "model receipt journal")["events"]
        check(requests and all(r["completed"] and r["request_id"] for r in requests)
              and len({r["request_id"] for r in requests}) == len(requests), "Incomplete or reused provider request receipts")
        if study != "latency" and arm == "after":
            check(model_cost(trace, read(folder / "meter.json"), config=plan) is not None,
                  "Session and provider receipts do not verify the signed Luna Responses assignment")
            record["provider_api"] = plan["provider_api"]
            record["provider_response_ids"] = [r["response_id"] for r in requests]
            if study == "luna-repair":
                record["predecessor"] = plan["predecessor"]
        record["model_requests"] = len(requests)
        try:
            bank = exactly(at(trace, "bank_audit"), "bank audit")["events"]
            if not grade.get("outcome") or grade["writes"] or at(bank, "agent_tool_attempt", source="model", name="convert_to_emi"):
                actions = grade["persisted_actions"] if grade.get("outcome") == "blocked_without_unblock" else None
                record["model_targets"] = target_requests(bank, plan, grade.get("caller_sources", []), requests, actions=actions)
        except READ_ERRORS as exc:
            record["target_issues"].append(str(exc))
        browser, speech = read(folder / "browser.json"), read(folder / "speech.json")
        record["browser_version"] = read(folder / "transport.json")["browser_version"]
        wave, rate = sf.read(folder / "audio.flac", always_2d=True)
        for key in keys:
            if key in grade.get("unscheduled_inputs", ()):
                record["turns"].append({"source": key, "issue": "The scripted caller did not play this turn."})
                continue
            try:
                record["turns"].append(turn_metrics(key, browser, wave, rate, trace, speech, requests))
            except READ_ERRORS as exc:
                record["turns"].append({"source": key, "issue": str(exc) or type(exc).__name__})
        record["status"] = "passed" if grade["passed"] and not record["issues"] else "failed"
    except READ_ERRORS as exc:
        record["issues"].append(str(exc).replace(str(folder.resolve()), ".") or type(exc).__name__)
    if "settlement.json" in files and "batch" in record:
        try:
            bill = verify_archive_settlement(folder, record["batch"])
            record["settlement"] = {k: bill[k] for k in ("status", "openai_nusd", "deepgram_nusd") if k in bill}
        except READ_ERRORS as exc:
            record["settlement"] = {"status": "unverified", "issue": str(exc).replace(str(folder.resolve()), ".")}
    return record


def matched_pair(case, before, after):
    reasons = []
    if before["status"] == "missing" or after["status"] == "missing":
        return {"case": case, "eligible": False, "match_issues": ["A recording is missing"], "before": before, "after": after}
    for key in MATCH_FIELDS:
        if before.get("conditions", {}).get(key) != after.get("conditions", {}).get(key):
            reasons.append(f"Different assigned {key}")
    pinned = {k: before.get(k) for k in ("batch", "plan_sha256")}
    pinned.update(review_sha256=before["sha256"].get("review.json"), settlement_sha256=before["sha256"].get("settlement.json"))
    if not all(pinned.values()) or after.get("baseline") != pinned:
        reasons.append("New assignment does not pin this earlier call, review and settlement")
    if any(r["status"] != "passed" for r in (before, after)):
        reasons.append("Both independently verified task completions are required")
    if any(not r.get("turns") or r["turns"][0].get("caller_stop_to_first_reply_ms") is None for r in (before, after)):
        reasons.append("A measured opening is missing")
    if not reasons:
        if case != "cards-otp" and any(r["turns"][0]["reply"] != before["conditions"]["expected_readback"] for r in (before, after)):
            reasons.append("The first audible reply was not the identical bank offer")
        for key in (("yes", "unblock_yes") if case == "cards-otp" else ("yes",)):
            holds = [one([t for t in r["turns"] if t["source"] == key]).get("consent_wait_ms") for r in (before, after)]
            if not holds[0] or holds[0] != holds[1]:
                reasons.append(f"Unmatched consent wait for {key}")
    return {"case": case, "eligible": not reasons, "match_issues": reasons, "before": before, "after": after}


def listening_example(pair, before_root, root):
    """Copy two original stereo intervals into one lossless WAV with a one-second separator."""
    if pair["case"] != EXAMPLE_CASE or not pair["eligible"]:
        return None, None
    windows, segments = [], []
    for arm, folder in (("before", before_root / EXAMPLE_CASE), ("after", root / EXAMPLE_CASE)):
        turn = pair[arm]["turns"][0]
        clock = read(folder / "browser.json")
        rate = turn["sample_rate"]
        first = turn["caller_last_voiced_frame"] - rate
        end = turn["receiver_reply_onset_frame"] + 4 * rate
        if not (clock["first_frame"] <= first < end <= clock["end_frame"]) or any(
                g["start_frame"] < end and first < g["end_frame"] for g in clock["capture_gaps"]):
            return {"available": False, "reason": f"Incomplete {arm} four-second offer window"}, None
        with sf.SoundFile(folder / "audio.flac") as audio:
            check((audio.format, audio.subtype, audio.samplerate, audio.channels) == ("FLAC", "PCM_16", rate, 2),
                  "Joined example requires the original two-channel, 16-bit receiver recording")
            audio.seek(first - clock["first_frame"])
            samples = audio.read(end - first, dtype="int16", always_2d=True)
        check(len(samples) == end - first, "The joined example runs past the end of the FLAC")
        pcm = samples.astype("<i2", copy=False).tobytes()
        segments.append(pcm)
        windows.append({"arm": arm, "case": EXAMPLE_CASE, "flac_sha256": pair[arm]["sha256"]["audio.flac"],
                        "sample_rate": rate, "file_start_frame": first - clock["first_frame"],
                        "file_end_frame_exclusive": end - clock["first_frame"], "pcm_sha256": sha256(pcm).hexdigest()})
    rate = windows[0]["sample_rate"]
    if rate != windows[1]["sample_rate"]:
        return {"available": False, "reason": "Different source sample rates"}, None
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((2, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframesraw(segments[0])
        wav.writeframesraw(bytes(rate * 4))
        wav.writeframesraw(segments[1])
    content = output.getvalue()
    return {"available": True, "file": EXAMPLE_FILE, "sha256": sha256(content).hexdigest(), "sample_rate": rate,
            "channels": 2, "pcm_bits": 16, "separator_frames": rate, "seconds_before_caller_stop": 1,
            "seconds_after_reply_onset": 4, "source_windows": windows}, content


def reconstruct(before_root, root, *, study="latency"):
    pairs = [matched_pair(case, inspect_call(before_root / case, case, "before", study=study),
                          inspect_call(root / case, case, "after", study=study)) for case in CASES]
    counts = {arm: {"assigned": len(pairs), "recorded": sum("audio.flac" in p[arm]["sha256"] for p in pairs),
                    "passed": sum(p[arm]["status"] == "passed" for p in pairs)} for arm in ARMS}
    emi = [p for p in pairs if p["eligible"] and p["case"].startswith("emi-")]
    opening = {"assigned_pairs": 3, "matched_pairs": len(emi)}
    for metric in ("caller_stop_to_first_reply_ms", "transcript_to_decision_ms"):
        samples = {arm: [p[arm]["turns"][0][metric] for p in emi] for arm in ARMS}
        values = {arm: round(median(v), 3) if v else None for arm, v in samples.items()}
        opening[metric] = {**values, "after_minus_before_ms": round(values["after"] - values["before"], 3) if emi else None}
    sample, wav = listening_example(next(p for p in pairs if p["case"] == EXAMPLE_CASE), before_root, root)
    return {"schema": 1, "arms": counts, "emi_medians": opening, "listening_example": sample,
            "waveform_method": {"audio": "audio.flac", "left": "caller browser input", "right": "remote after production render gain",
                                "window_ms": 10, "last_caller_window_rms_dbfs_above": -45, "first_remote_window_rms_at_least": 0.004},
            "listening_window": {"seconds_before_caller_stop": LISTEN_LEAD_SECONDS, "seconds_after_reply_onset": LISTEN_REPLY_SECONDS},
            "pairs": pairs}, wav


def comparison(before_root, root, *, study="latency"):
    return reconstruct(before_root, root, study=study)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cohort = parser.add_mutually_exclusive_group()
    cohort.add_argument("--luna-responses", dest="study", action="store_const", const="luna-responses",
                        help="Compare first Luna Responses calls to their archived GPT-5.4 calls")
    cohort.add_argument("--luna-repair", dest="study", action="store_const", const="luna-repair",
                        help="Compare repaired Luna Responses calls to GPT-5.4, with provenance for each initial Luna attempt")
    parser.set_defaults(study="latency")
    parser.add_argument("--before-root", type=Path)
    parser.add_argument("--root", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="Save the reconstructed comparison to the new archive")
    mode.add_argument("--check", action="store_true", help="Compare the new archive's summary to a fresh reconstruction")
    args = parser.parse_args()
    before_root = args.before_root or (BEFORE if args.study == "latency" else AFTER)
    output = STUDIES[args.study][0]
    args.root = args.root or output
    historical = {before_root, BEFORE, *(archive for archive, _ in STUDIES.values() if archive != output)}
    check(not any(args.root.resolve().is_relative_to(p.resolve()) for p in historical),
          "Preserve the historical workflow archives")
    report, wav = reconstruct(before_root, args.root, study=args.study)
    path, example = args.root / "summary.json", args.root / EXAMPLE_FILE
    if args.write:
        if wav is not None:
            with NamedTemporaryFile(dir=args.root, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(wav)
            try:
                temporary.replace(example)
            finally:
                temporary.unlink(missing_ok=True)
        elif example.exists():
            previous = (read(path).get("listening_example") or {}) if path.exists() else {}
            check(previous.get("sha256") == digest(example), "Existing WAV has no verified source in the previous comparison")
            example.unlink()
        save(path, report)
    elif args.check:
        check(read(path) == report, "Reconstructed latency comparison differs from its archive")
        check((example.read_bytes() if example.exists() else None) == wav, "Joined example differs from the original receiver samples")
    print(json.dumps({"arms": report["arms"], "emi_medians": report["emi_medians"]}, indent=2)
          if args.check or args.write else json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
