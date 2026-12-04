"""Predeclared PCM timing and business-outcome measures for the C018 overlap panel."""
import hashlib
import json
from pathlib import Path

import numpy as np


CALLER_RMS = .012
RENDER_RMS = .004
SUSTAINED_WINDOWS = 3
SOURCE_OFFSETS_MS = {"tap": (0, 40), "fan": (3000, 3550)}


def transient_wav():
    from battery.audio.pcm import PCM

    rate = 24000
    data = np.zeros(3550 * rate // 1000)
    t = np.arange(40 * rate // 1000) / rate
    tap = np.sin(2 * np.pi * 620 * t) * np.exp(-80 * t) * np.minimum(1, t / .002)
    data[:len(tap)] = tap * .35 / np.max(np.abs(tap))
    rng = np.random.default_rng(171716)
    noise = rng.normal(size=550 * rate // 1000)
    frequencies = np.fft.rfftfreq(len(noise), 1 / rate)
    filtered = np.fft.irfft(np.fft.rfft(noise) * ((frequencies >= 120) & (frequencies <= 900)))
    ramp = min(600, len(noise) // 2)
    filtered[:ramp] *= np.linspace(0, 1, ramp)
    filtered[-ramp:] *= np.linspace(1, 0, ramp)
    data[3 * rate:] = .018 * filtered / np.sqrt(np.mean(filtered ** 2))
    return PCM.from_samples(32768 * data, rate).wav()


def load_json(path):
    return json.loads(Path(path).read_bytes())


def checksum(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def windows(stereo, rate):
    if rate % 100:
        raise ValueError("The measurement needs an integral 10 ms window")
    width = rate // 100
    samples = stereo[:len(stereo) // width * width].astype(float).reshape(-1, width, 2) / 32768
    return np.sqrt(np.mean(samples * samples, axis=1))


def sustained_start(active):
    if len(active) < SUSTAINED_WINDOWS:
        return None
    runs = np.flatnonzero(np.convolve(active.astype(int), np.ones(SUSTAINED_WINDOWS, dtype=int), "valid") == SUSTAINED_WINDOWS)
    return int(runs[0]) if runs.size else None


def measure_overlap(stereo, rate, first_frame, scheduled, next_reply):
    # Windows start at the scheduled source frame, including its *actual* leading quiet.
    begin = scheduled - first_frame
    finish = next_reply - first_frame
    if not 0 <= begin < finish <= len(stereo):
        raise ValueError("The source or replacement frame lies outside the stereo recording")
    rms = windows(stereo[begin:finish], rate)
    caller = sustained_start(rms[:, 0] >= CALLER_RMS)
    if caller is None:
        return {"classification": "no_sustained_caller_signal"}
    active = rms[:, 1] >= RENDER_RMS
    old = np.flatnonzero(active)
    if not old.size:
        return {"classification": "old_output_silent_at_source"}
    end = int(old[-1]) + 1
    overlap = bool(np.any(active[caller:] & (rms[caller:, 0] >= CALLER_RMS)))
    return {"classification": "genuine_overlap" if active[caller] and overlap else "onset_in_pause",
            "caller_onset_file_ms": round(1000 * begin / rate + 10 * caller, 3),
            "old_output_end_file_ms": round(1000 * begin / rate + 10 * end, 3),
            "stop_after_sustained_onset_ms": 10 * (end - caller),
            "old_active_at_onset": bool(active[caller]), "overlapping_signal_windows": int(np.sum(
                active[caller:] & (rms[caller:, 0] >= CALLER_RMS)))}


def audit_outcome(rows, case):
    banks = [r["events"] for r in rows if r["kind"] == "bank_audit"]
    audits = banks[0] if len(banks) == 1 else []
    diffs = [r["changes"] for r in rows if r["kind"] == "exploratory_db_diff"]
    db = diffs[0] if len(diffs) == 1 else None
    deltas = [r for r in audits if r["kind"] == "state_delta"]
    proposals = [r for r in audits if r["kind"] == "proposal"]
    commits = [r for r in audits if r["kind"] == "tool_result" and r["name"] == "commit_action"]
    receipt = commits[0]["result"].get("receipt") if len(commits) == 1 else None
    yes = [r for r in audits if r["kind"] == "caller" and r["intent"] == "affirmative" and r["trusted"] and r["spoken"]]
    interrupted = [r["turn_id"] for r in rows if r["kind"] == "interrupted"]
    result = {"writes": len(deltas), "terms": [r["args"].get("term_months") for r in proposals],
              "commit_codes": [r["result"]["code"] for r in commits], "interrupted_turn_ids": interrupted,
              "readback_ack": False, "database_matches_receipt": False, "receipt_played": False,
              "guard_refusals": sum(not row["ok"] for row in commits), "valid_transaction": False}
    if not (len(deltas) == len(yes) == 1 and proposals and receipt and db is not None):
        return result
    p, change = proposals[-1], deltas[0]
    played = [r for r in audits if r["kind"] == "played" and r["completed"] and r.get("proposal_id") == p["proposal_id"]
              and r["text"] == p["readback"]]
    proposed_turn = [r["turn_id"] for r in rows if r["kind"] == "agent_text" and r["text"] == p["readback"]]
    result["readback_ack"] = len(proposed_turn) == 1 and sum(r["kind"] == "playout_ack" and r["turn_id"] == proposed_turn[0]
                                                              for r in rows) == 1
    ordered = (len(played) == 1 and played[0]["seq"] == change["readback_seq"] < yes[0]["seq"] ==
               change["affirmative_seq"] < change["seq"] and p["proposal_id"] == change["proposal_id"] ==
               receipt["proposal_id"] == yes[0]["proposal_id"])
    result["receipt_played"] = any(r["kind"] == "played" and r.get("receipt_complete") is True and
                                    r.get("receipt_proposal_id") == p["proposal_id"] for r in audits) and any(
        r["kind"] == "assistant_played" and r["text"] == receipt["spoken_text"] for r in rows)
    row = (db.get("emis", {}).get("EMI-C018-TX1", {}).get("after") or {})
    purchase = db.get("transactions", {}).get("TX-C018-1", {})
    facts = receipt["facts"]
    result["database_matches_receipt"] = (db == change["changes"] and set(db) == {"transactions", "emis"} and
        len(db["transactions"]) == len(db["emis"]) == 1 and db["emis"].get("EMI-C018-TX1", {}).get("before") is None and
        row.get("id") == "EMI-C018-TX1" and row.get("status") == "open" and facts.get("currency") == "INR" and
        row.get("term_months") == facts.get("term_months") == 12 and row.get("transaction_id") == "TX-C018-1" and
        row.get("account_id") == "C018" and purchase.get("before", {}).get("emi_id") is None and
        purchase.get("after") == {**purchase.get("before", {}), "emi_id": "EMI-C018-TX1"} and
        row.get("principal_paise") == facts.get("principal_paise") == 1463524 and
        row.get("remaining_paise") == facts.get("total_due_paise") == 1639147 and row.get("interest_paise") ==
        facts.get("interest_paise") == 175623 and row.get("monthly_paise") == facts.get("regular_installment_paise") ==
        136596 and facts.get("final_installment_paise") == 136591)
    control = (result["terms"] == ([6, 12] if case == "corrected" else [12]) and
               interrupted == ([1] if case == "corrected" else []))
    result["valid_transaction"] = bool(ordered and control and result["readback_ack"] and result["receipt_played"] and
                                       result["database_matches_receipt"])
    return result


def analyze(directory, case):
    import soundfile as sf

    trace = Path(directory) / "trace.jsonl"
    rows = [json.loads(l) for l in trace.read_bytes().splitlines()] if trace.is_file() else []
    result = audit_outcome(rows, case)
    holds = [r for r in rows if r["kind"] == "playout_check" and r.get("reason") == "receiver_hold"]
    result["receiver_holds"] = [{k: r.get(k) for k in ("turn_id", "t_ms", "onset_clock_ms", "detected_clock_ms",
                                                        "cut_clock_ms", "sustained_ms")} for r in holds]
    result["abandonments"] = [r["t_ms"] for r in rows if r["kind"] == "receiver_playout_abandoned" or
                              r["kind"] == "playout_check" and r.get("reason") == "receiver_playout_abandoned"]
    result["files_sha256"] = {p.name: checksum(p)
                              for p in sorted(Path(directory).glob("*")) if p.name in {
                                  "audio.flac", "uplink.flac", "trace.jsonl", "browser.json", "speech.json", "result.json"}}
    capture = Path(directory) / "browser.json"
    if not capture.is_file() or not (Path(directory) / "audio.flac").is_file():
        return {**result, "measurement": {"classification": "missing_stereo_capture"}}
    browser = load_json(capture)
    pcm, rate = sf.read(Path(directory) / "audio.flac", dtype="int16", always_2d=True)
    if rate != browser["sample_rate"] or len(pcm) != browser["end_frame"] - browser["first_frame"]:
        raise ValueError("Sample clock and lossless stereo capture disagree")
    if pcm.shape[1] != 2:
        raise ValueError("Expected caller and rendered output on two channels")
    kept = np.ones(len(pcm), dtype=bool)
    for gap in browser["capture_gaps"]:
        start, stop = (gap[k] - browser["first_frame"] for k in ("start_frame", "end_frame"))
        if not (0 <= start < stop <= len(pcm)) or np.any(pcm[start:stop]):
            raise ValueError("Invalid explicitly unobserved clock interval")
        kept[start:stop] = False
    native = pcm if kept.all() else pcm[kept]
    if hashlib.sha256(native.astype("<i2", copy=False).tobytes()).hexdigest() != browser["observed_pcm_sha256"]:
        raise ValueError("FLAC differs from originally observed PCM")
    result["observed_stereo_digest_verified"] = True
    directions = {s["type"] for s in browser["rtp"] if s.get("codec", "").lower() == "audio/opus" and s.get("packets", 0) > 0}
    result["verified_loopback_opus"] = (directions == {"inbound-rtp", "outbound-rtp"} and
        any(r["kind"] == "rtc_connection_proved" and r.get("dtls") == r.get("sctp") == "connected" and
            r.get("data_channel") == "open" for r in rows) and any(r["kind"] == "rtc_state" and
            r.get("local_route") == r.get("remote_route") == "loopback" for r in rows))
    result["native_clock_missing_frames"] = sum(g["end_frame"] - g["start_frame"] for g in browser["capture_gaps"])
    result["native_clock_repeated_quanta"] = len(browser.get("repeated_quantum_observed_offsets", []))
    result["browser_inputs"] = [i["source_id"] for i in browser["inputs"]]
    result["source_hashes"] = {i["source_id"]: i["source_sha256"] for i in browser["inputs"]}
    result["input_schedule"] = [{"source_id": i["source_id"], "trigger": i["trigger"]} for i in browser["inputs"]]
    speech = load_json(Path(directory) / "speech.json")
    result["agent_source_pcm_sha256"] = [r["pcm_sha256"] for r in speech["tts"]]
    result["recognized_source_ids"] = [r["source_id"] for r in speech["matches"]]
    if case == "corrected":
        source = next((s for s in browser["inputs"] if s["source_id"] == "change"), None)
        next_reply = next((e for e in browser["events"] if e["type"] == "assistant_start" and e["turn_id"] == 2), None)
        if source and next_reply:
            result["measurement"] = measure_overlap(pcm, rate, browser["first_frame"], source["start_frame"], next_reply["frame"])
            canonical = next((e for e in browser["events"] if e["type"] == "interrupted" and e["turn_id"] == 1), None)
            onset = result["measurement"].get("caller_onset_file_ms")
            if canonical and onset is not None:
                notification = (canonical["frame"] - browser["first_frame"]) * 1000 / rate
                result["measurement"]["canonical_interruption_message_after_onset_ms"] = round(notification - onset, 3)
            missing = sum(max(0, min(g["end_frame"], next_reply["frame"]) - max(g["start_frame"], source["start_frame"]))
                          for g in browser["capture_gaps"])
            result["measurement"]["missing_interval_frames"] = missing
            if missing:
                result["measurement"]["classification"] = "unobserved_samples_in_timing_interval"
        else:
            result["measurement"] = {"classification": "correction_or_replacement_missing"}
    elif case == "nuisance":
        source = next((s for s in browser["inputs"] if s["source_id"] == "sounds"), None)
        result["stimuli"] = {}
        if source:
            for name, (start, end) in SOURCE_OFFSETS_MS.items():
                frame = source["start_frame"] + round(start * rate / 1000) - browser["first_frame"]
                block = windows(pcm[frame:frame + round((end - start) * rate / 1000)], rate)
                result["stimuli"][name] = {"file_start_ms": round(1000 * frame / rate, 3),
                    "duration_ms": end - start, "measured_input_rms": round(float(np.sqrt(np.mean(block[:, 0]**2))), 5),
                    "render_active_windows": int(np.sum(block[:, 1] >= RENDER_RMS)), "total_windows": len(block)}
        result["nuisance_exercised"] = (len(result["stimuli"]) == len(SOURCE_OFFSETS_MS) and
                                        all(s["measured_input_rms"] >= CALLER_RMS and s["render_active_windows"] > 0
                                            for s in result["stimuli"].values()))
    if case in ("ordinary", "nuisance"):
        result["false_receiver_holds"] = len(holds)
        result["control_pass"] = (result["valid_transaction"] and not holds and not result["interrupted_turn_ids"] and
                                  result.get("nuisance_exercised", True))
    return result
