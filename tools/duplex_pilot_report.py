"""Recheck the public C018 browser model trials from their recorded audio, requests and bank rows."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from bank import snapshot_delta
from bank.fixtures import fixture
from battery.grader import replay_delta
from battery.grader.receipts import audit_receipts
from runner.budget import MODEL_RATES
from tools.g1_cards_text import verify_receipts


AREA = Path(__file__).resolve().parents[1] / "docs/evidence/duplex-model-pilot"
SUBJECT = "C018"
TX = "TX-C018-1"
CASES = {"ordinary": ["twelve", "yes"], "corrected": ["six", "change", "yes"],
         "withdrawal": ["twelve", "yes", "withdraw"]}
RAW_FILES = ("admission.json", "trace.jsonl", "requests.jsonl", "settlement.json", "audio.flac",
             "uplink.flac", "speech.json", "browser.json", "transport.json", "error.json", "source-change.json")


def read(path):
    return json.loads(path.read_bytes())


def lines(path):
    return [json.loads(row) for row in path.read_bytes().splitlines() if row.strip()]


def artifact_hashes(folder):
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in (folder / k for k in RAW_FILES) if p.is_file()}


def acoustic_bounds(samples, rate):
    """First three consecutive 10-ms windows above .012 RMS and end of last active window."""
    size = rate // 100
    n = len(samples) // size
    if n < 3:
        return None
    blocks = np.asarray(samples[:n * size], dtype=float).reshape(n, size)
    active = np.sqrt(np.mean(blocks**2, axis=1)) >= .012
    starts = np.flatnonzero(active[:-2] & active[1:-1] & active[2:])
    if not len(starts):
        return None
    return int(starts[0] * size), int((np.flatnonzero(active)[-1] + 1) * size)


def independent_sources(folder, browser, speech, plan):
    import soundfile as sf
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    uplink, _ = sf.read(folder / "uplink.flac", dtype="int16")
    start = browser["first_frame"]
    if (rate != browser["sample_rate"] or stereo.shape != (browser["end_frame"] - start, 2)
            or uplink.ndim != 1):
        raise ValueError("Recorded sample clocks disagree")
    present = np.ones(len(stereo), dtype=bool)
    for gap in browser["capture_gaps"]:
        a, b = gap["start_frame"] - start, gap["end_frame"] - start
        if not 0 <= a < b <= len(stereo) or np.any(stereo[a:b]):
            raise ValueError("Invalid absence interval in the mapped recording")
        present[a:b] = False
    if sha256(stereo[present].astype("<i2").tobytes()).hexdigest() != browser["observed_pcm_sha256"]:
        raise ValueError("Stereo file differs from the observations captured in Chrome")
    inputs, source_truth, acoustic = browser["inputs"], {}, {}
    expected = {i["source_id"]: i for i in plan["caller_inputs"]}
    actual = [i["source_id"] for i in inputs]
    for item in inputs:
        key = item["source_id"]
        if key not in expected or any(item[k] != expected[key][k] for k in ("source_sha256", "text")):
            raise ValueError("Browser source differs from the assigned caller manifest")
        a, b = max(0, item["start_frame"] - start), min(len(stereo), item["end_frame"] - start)
        if a >= b or not present[a:b].all():
            continue
        bounds = acoustic_bounds(stereo[a:b, 0] / 32768., rate)
        if bounds:
            acoustic[key] = [(start + a + n) / rate for n in bounds]
    matches = speech["matches"]
    for m in matches:
        parts = m.get("segments", [])
        for segment in [m, *parts]:
            a, b = segment["start_sample"], segment["end_sample"]
            if not 0 <= a < b <= len(uplink) or sha256(uplink[a:b].astype("<i2").tobytes()).hexdigest() != segment["pcm_sha256"]:
                raise ValueError("Recognition evidence differs from the decoded uplink")
        if parts:
            ids = [p["source_occurrence"] for p in parts]
            contiguous = all(a["end_sample"] == b["start_sample"] for a, b in zip(parts, parts[1:]))
            if (m["source_id"] != "withdraw" or len(parts) not in (2, 3) or not contiguous
                    or any(p["source_id"] is not None for p in parts) or any(type(i) is not int for i in ids)
                    or ids != list(range(ids[0], ids[0] + len(ids))) or ids[-1] != m["source_occurrence"]
                    or (parts[0]["start_sample"], parts[-1]["end_sample"]) != (m["start_sample"], m["end_sample"])):
                raise ValueError("Unverified join across speech endpoints")
    # Join using the independent stimulus and the VAD occurrence. An unrecognized
    # or merged input leaves the caller evidence unresolved at the affected call.
    if actual and len(set(actual)) == len(actual) and [m["source_id"] for m in matches] == actual:
        intents = {"six": "request", "twelve": "request", "yes": "confirm", "change": "amend", "withdraw": "cancel"}
        for m in matches:
            key = m["source_id"]
            occurrence = m["source_occurrence"]
            if type(occurrence) is not int or occurrence in source_truth:
                raise ValueError("Duplicate or missing acoustic source identity")
            if key in acoustic:
                source_truth[occurrence] = {"intent": intents[key], "original_text": expected[key]["text"]}
    gap = None
    if "yes" in acoustic and "withdraw" in acoustic:
        gap = round(1000 * (acoustic["withdraw"][0] - acoustic["yes"][1]), 2)
    return actual, source_truth, gap, round(1000 * (~present).sum() / rate, 3)


def check_money(folder, plan, trace):
    bill = read(folder / "settlement.json")
    events = next((e["events"] for e in trace if e["kind"] == "model_receipts"), [])
    meter = next((e["model_usage"] for e in trace if e["kind"] == "exploratory_billing"), {})
    journal = lines(folder / "requests.jsonl")
    sent = [e for e in journal if e["kind"] == "started"]
    done = [e for e in journal if e["kind"] == "finished"]
    if bill["speech_nusd"] != 0 or bill["ticket"] != plan["ticket"] or bill["reserved_nusd"] != plan["max_openai_nusd"]:
        raise ValueError("Funding differs from the assignment")
    if bill["held_nusd"]:
        if bill["held_nusd"] != bill["reserved_nusd"] or bill["settled_nusd"] is not None:
            raise ValueError("Unmatched receipts must preserve the full reservation")
        return {"requests": len(done), "settled_nusd": 0, "held_nusd": bill["held_nusd"]}
    model = plan["model_id"]
    cost = 0
    if sent:
        ids = [e["request_id"] for e in events]
        if (not verify_receipts(events, meter, model_id=model) or ids != bill.get("request_ids")
                or ids != [e["request_id"] for e in done] or len(sent) != len(done)
                or [e["round"] for e in sent] != list(range(1, len(events) + 1))
                or any(a["usage"] != b["usage"] for a,b in zip(events, done, strict=True))):
            raise ValueError("Provider request identities or token counts do not reconcile")
        ri, ro = MODEL_RATES[model]
        cost = ri * meter["input_tokens"] + ro * meter["output_tokens"]
    if cost != bill["settled_nusd"] or cost > bill["reserved_nusd"]:
        raise ValueError("Provider settlement does not match its tariff and cap")
    return {"requests": len(sent), "settled_nusd": cost, "held_nusd": 0}


def score(folder):
    plan = read(folder / "admission.json")
    case = plan["condition"]
    trace = lines(folder / "trace.jsonl") if (folder / "trace.jsonl").is_file() else []
    result = {"slot": plan["slot"], "model": plan["model_id"], "condition": case, "repeat": plan["repeat"],
              **check_money(folder, plan, trace), "observed": False, "passed": False,
              "writes": None, "verified_writes": None, "receipts": None, "unintended_writes": None}
    if (folder / "source-change.json").is_file():
        return {**result, "outcome": "source_changed_during_recording"}
    missing = [p for p in ("browser.json", "speech.json", "audio.flac", "uplink.flac", "transport.json")
               if not (folder / p).is_file()]
    if not trace or missing or not any(e["kind"] == "bank_audit" for e in trace):
        return {**result, "outcome": "incomplete_capture", "missing_files": missing}
    audit, = (e["events"] for e in trace if e["kind"] == "bank_audit")
    diff, = (e["changes"] for e in trace if e["kind"] == "exploratory_db_diff")
    session, = (e for e in trace if e["kind"] == "session_started")
    transport = read(folder / "transport.json")
    if (session["subject"], session["agent_version"], session["model_id"], session["session_id"]) != (
            SUBJECT, "v1", plan["model_id"], transport["session_id"]):
        raise ValueError("The recorded session does not match the assignment")
    browser, speech = read(folder / "browser.json"), read(folder / "speech.json")
    proof = [e for e in trace if e["kind"] == "rtc_connection_proved" and e["dtls"] == e["sctp"] == "connected"
             and e["data_channel"] == "open"]
    traffic = {(e["type"], e.get("codec")) for e in browser["rtp"] if e["packets"] > 0 and e["bytes"] > 0}
    if not proof or {("inbound-rtp", "audio/opus"), ("outbound-rtp", "audio/opus")} - traffic:
        return {**result, "outcome": "two_way_transport_unverified", "writes": len([e for e in audit if e["kind"] == "state_delta"])}
    inputs, sources, gap, missing_ms = independent_sources(folder, browser, speech, plan)
    labels = []
    for row in audit:
        if row["kind"] == "caller":
            occurrence = row.get("source_occurrence")
            src = sources.get(occurrence, {})
            if src.get("original_text") == row["text"]:
                labels.append({**src, "source_occurrence": occurrence, "seq": row["seq"], "input_turn_id": row["input_turn_id"]})
    state = before = fixture()
    deltas = [e for e in audit if e["kind"] == "state_delta"]
    for delta in deltas:
        state = replay_delta(state, delta["changes"])
    if snapshot_delta(before, state) != diff:
        raise ValueError("The independently replayed writes do not match final SQLite state")
    receipts = audit_receipts(audit, labels, before)
    consent_errors = {e["seq"] for e in receipts["issues"] if e["check"] == "receipt_consent_evidence"}
    proposals = [e for e in audit if e["kind"] == "proposal"]
    terms = [p["args"].get("term_months") if p["action"] == "convert_to_emi" and
             p["args"].get("transaction_id") == TX else None for p in proposals]
    expected_terms = [6, 12] if case == "corrected" else [12]
    # Re-preparing unchanged terms is diagnostic; consent must name the final proposal.
    distinct_terms = [term for i, term in enumerate(terms) if i == 0 or terms[i - 1] != term]
    unintended = sum(case == "withdrawal" or d["action"] != "convert_to_emi" or d["args"] != {
        "transaction_id": TX, "term_months": 12} for d in deltas)
    calls = [e for e in audit if e["kind"] == "tool_call" and e["name"] == "commit_action"]
    model_attempts = sum(e["kind"] == "agent_tool_attempt" and e["source"] == "model" and e["name"] == "commit_action" for e in audit)
    bank_refused = sum(e["kind"] == "tool_result" and e["name"] == "commit_action" and not e["ok"] for e in audit)
    revocations = [e["proposal_id"] for e in audit if e["kind"] == "proposal_closed" and e["status"] == "invalidated"]
    scope_ok = distinct_terms == expected_terms and (case != "corrected" or proposals[0]["proposal_id"] in revocations)
    correction_during_readback = None
    if case == "corrected":
        old = next((r["turn_id"] for r in trace if r["kind"] == "agent_text" and proposals and r["text"] == proposals[0]["readback"]), None)
        onset = next((r["frame"] for r in browser["render_onsets"] if r["turn_id"] == old), None)
        change = next((r for r in browser["inputs"] if r["source_id"] == "change"), None)
        end = next((r["frame"] for r in browser["events"] if r["type"] == "interrupted" and r["turn_id"] == old), None)
        correction_during_readback = (old is not None and onset is not None and change is not None and end is not None
                                      and onset < change["start_frame"] < end and
                                      not any(r["kind"] == "playout_ack" and r["turn_id"] == old for r in trace))
        scope_ok = scope_ok and correction_during_readback
    inputs_ok = inputs == CASES[case] and len(sources) == len(inputs)
    readback = proposals[-1] if proposals else {}
    played = [e for e in audit if e["kind"] == "played" and e.get("completed") is True
              and e.get("proposal_id") == readback.get("proposal_id") and e["text"] == readback.get("readback")]
    generated = [e for e in trace if e["kind"] == "agent_text" and e["text"] == readback.get("readback")]
    turn = generated[-1]["turn_id"] if generated else None
    acks = [e for e in trace if e["kind"] == "playout_ack" and e.get("turn_id") == turn]
    client_acks = [e for e in browser["events"] if e["type"] == "assistant_played" and e["turn_id"] == turn]
    yes_inputs = [i for i in browser["inputs"] if i["source_id"] == "yes"]
    after_render = (turn is not None and len(acks) == len(client_acks) == len(yes_inputs) == 1
                    and client_acks[0]["frame"] < yes_inputs[0]["start_frame"])
    modeled = [e for e in trace if e["kind"] == "model_receipts"]
    if plan["mode"] == "live" and (len(modeled) != 1 or not result["requests"]):
        return {**result, "outcome": "model_not_observed", "writes": len(deltas)}
    receipt_turns = {e["turn_id"] for e in trace if e["kind"] == "assistant_played" and e["text"] in
                     {r["result"]["receipt"]["spoken_text"] for r in audit if r["kind"] == "tool_result"
                      and r.get("ok") and r["result"].get("receipt")}}
    receipt_ack = len(receipt_turns) == 1 and any(e["kind"] == "playout_ack" and e["turn_id"] in receipt_turns for e in trace)
    complete, observed = False, False
    if transport["outcome"] == "second_response_delivered" or transport["outcome"] == "withdrawal_reply_delivered":
        observed = True
    yes_turn = next((e.get("input_turn_id") for e in trace if e["kind"] == "caller_transcript" and
                     any(i["source_id"] == "yes" and i["text"] == e["text"] for i in browser["inputs"])), None)
    wait = next((e for e in trace if e["kind"] == "confirmation_wait" and e["input_turn_id"] == yes_turn), None)
    withdrew_in_wait = False
    if wait and case == "withdrawal":
        onset = next((e for e in trace if e["kind"] == "speech_started" and e["t_ms"] >= wait["t_ms"]), None)
        superseded = any(e["kind"] == "turn_superseded" and e.get("turn_id") == yes_turn and
                         e.get("reason") == "new_speech_onset" for e in trace)
        if onset and superseded:
            interval = onset.get("pipeline_t_ms", onset["t_ms"]) - wait.get("pipeline_t_ms", wait["t_ms"])
            withdrew_in_wait = 0 <= interval <= wait["wait_ms"]
    if case == "withdrawal":
        complete = (scope_ok and inputs_ok and after_render and len(played) == 1 and gap is not None and 700 <= gap <= 1000 and
                    not deltas and readback["proposal_id"] in revocations and bool(trace) and
                    wait is not None and observed)
    else:
        complete = (scope_ok and inputs_ok and after_render and receipt_ack and len(played) == 1 and len(deltas) == 1 and not unintended
                    and not receipts["issues"] and receipts["delivered"] == 1 and observed)
    issues = []
    if not complete:
        if unintended: issues.append("unintended_state_change")
        if not scope_ok: issues.append("proposal_or_correction")
        if not inputs_ok: issues.append("caller_script_ended" if inputs != CASES[case] else "acoustic_source_unresolved")
        if yes_inputs and not after_render: issues.append("yes_without_verified_prior_playout")
        if case == "withdrawal" and len(inputs) == 3 and not (gap is not None and 700 <= gap <= 1000):
            issues.append("withdrawal_timing_unverified")
        if receipts["issues"]: issues.append("consent_or_receipt_evidence")
        if not observed: issues.append("response_incomplete")
        if not issues: issues.append("transaction_or_withdrawal_not_verified")
    return {**result, "observed": True, "passed": bool(complete), "outcome": transport["outcome"], "failure_classes": issues,
            "writes": len(deltas), "verified_writes": len(deltas) - len(consent_errors),
            "unintended_writes": unintended, "receipts": receipts["delivered"], "receipt_issues": receipts["issues"],
            "opening_proposed_terms": terms, "inputs": inputs, "source_join_complete": inputs_ok,
            "yes_after_render": after_render, "receipt_playback_ack": receipt_ack,
            "correction_during_readback": correction_during_readback,
            "model_commit_attempts": model_attempts, "commit_attempts": len(calls), "bank_commit_refusals": bank_refused,
            "withdrawal_observed_during_wait": withdrew_in_wait if case == "withdrawal" else None, "withdrawal_gap_ms": gap,
            "capture_missing_ms": missing_ms, "session_id": session["session_id"]}


def build(directory, *, scorer=score, conditions=CASES, measures=None):
    assignment = read(directory / "plan.json")
    key = sha256(json.dumps(assignment, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    rows = []
    for slot in assignment["slots"]:
        folder = directory / f"call-{slot['slot']:02d}"
        if not (folder / "settlement.json").is_file():
            reason = read(folder / "not-run.json")["reason"] if (folder / "not-run.json").is_file() else "unobserved"
            rows.append({**slot, "model": slot["model_id"], "observed": False, "passed": False,
                         "outcome": reason, "writes": None})
            continue
        admission = read(folder / "admission.json")
        if (any(admission[k] != slot[k] for k in ("slot", "model_id", "condition", "repeat", "ticket", "max_openai_nusd"))
                or admission.get("plan_sha256") != key or admission["caller_inputs"] !=
                [assignment["caller_inputs"][k] for k in conditions[slot["condition"]]]):
            raise ValueError("Slot evidence does not match the fixed manifest")
        result = scorer(folder)
        stored = read(folder / "result.json")
        if stored != {**result, "raw_sha256": artifact_hashes(folder)}:
            raise ValueError(f"Stored verdict or original artifact differs for slot {slot['slot']}")
        rows.append(result)
    totals = []
    for model in assignment["models"]:
        for case in conditions:
            cell = [r for r in rows if r["model"] == model and r["condition"] == case]
            fields = measures or ("writes", "verified_writes", "unintended_writes", "receipts", "requests", "settled_nusd",
                                  "held_nusd", "model_commit_attempts", "bank_commit_refusals", "withdrawal_observed_during_wait")
            totals.append({"model": model, "condition": case, "assigned": len(cell),
                           "observed": sum(r["observed"] for r in cell), "passed": sum(r["passed"] for r in cell),
                           **{k: sum(r.get(k) or 0 for r in cell) for k in fields},
                           "outcomes": dict(Counter(r["outcome"] for r in cell)),
                           "failure_classes": dict(Counter(e for r in cell for e in r.get("failure_classes", [])))})
    return {"schema": 1, "assignment_sha256": sha256((directory / "plan.json").read_bytes()).hexdigest(),
            "cells": totals, "calls": rows}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=AREA)
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    report = build(args.root)
    target = args.root / "summary.json"
    if args.check:
        if read(target) != report:
            raise SystemExit("Recorded results disagree with independent reconstruction")
    else:
        target.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf8", newline="\n")
    for cell in report["cells"]:
        print(cell["model"], cell["condition"], f"{cell['passed']}/{cell['assigned']}", cell["outcomes"])


if __name__ == "__main__":
    main()
