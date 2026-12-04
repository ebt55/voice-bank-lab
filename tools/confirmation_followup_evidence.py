"""Reconstruct the C018 follow-up from original receiver, uplink, Nova and bank records."""

import json
import re

import numpy as np
import soundfile as sf

from bank.bank import _AFFIRMATIVES, _normal_reply
from battery.audio.pcm import PCM, resample
from battery.grader.voice_evidence import active_ms
from tools import confirmation_followup as caller
from tools import confirmation_qualification as original
from tools import duplex_pilot_report as pinned
from tools.branching_voice_review import source_evidence
from tools.duplex_evidence_review import (ARGS, at, authorized_delta, exact_facts, one, pcm_hash, physical_evidence,
                                         validate_segment, withdrawal_timing)
from tools.live_receipt_funding import check, model_cost, read
from tools.live_receipt_replay_qualification import rtp_observation
from tools.live_receipt_stages import bind_occurrence, turn_output
from tools.voice_workflow_evidence import persisted_state


def schedule(browser, trace, audit, stereo, condition):
    sends = browser["inputs"]
    issues, offers, used = [], [], set()
    terms = at(trace, "assistant_played", text=caller.TERMS)
    bank_plays = at(audit, "played", completed=True, text=caller.TERMS)
    for i, item in enumerate(sends):
        key, reason = item["source_id"], item["trigger"]["kind"]
        if i == 0:
            if (key, reason) != ("twelve", "connected"):
                issues.append("incorrect_opening")
            continue
        if sends[i-1]["end_frame"] > item["start_frame"]:
            issues.append("overlapping_sends")
        if key == "withdraw":
            if condition != "withdraw" or reason != "scheduled_after_confirm" or sends[i-1]["source_id"] != "confirm":
                issues.append("unassigned_withdrawal")
            continue
        m = re.fullmatch(r"(readback|clarification)_(\d+)", reason)
        if not m:
            issues.append("unverified_question")
            continue
        turn = int(m[2])
        recorded = one(at(trace, "assistant_played", turn_id=turn))
        if not recorded:
            issues.append("turn_not_played")
            continue
        output = turn_output(turn, trace, browser, stereo[:, 1])
        frame = output["browser_played_frame"]
        preceding = [e for e in browser["events"] if e["frame"] <= item["scheduled_at_frame"]
                     and e["type"] in ("assistant_played", "assistant_incomplete", "interrupted", "stopped", "error")]
        if (not output["browser_and_server_played"] or frame is None or frame > item["scheduled_at_frame"]
                or not preceding or preceding[-1]["type"] != "assistant_played" or preceding[-1]["turn_id"] != turn
                or turn in used):
            issues.append("missing_fresh_receiver_ack")
            continue
        used.add(turn)
        if key != "confirm":
            if (m[1] != "clarification" or offers or key != caller.clarification(recorded["text"])
                    or key in [p["source_id"] for p in sends[:i]]):
                issues.append("ungrounded_clarification")
            continue
        if m[1] != "readback" or recorded not in terms or len(terms) != len(bank_plays):
            issues.append("unpaired_readback")
            continue
        played = bank_plays[terms.index(recorded)]
        proposal = one(at(audit, "proposal", proposal_id=played.get("proposal_id"), readback=caller.TERMS,
                          action="convert_to_emi", args=ARGS))
        if not proposal or proposal["seq"] >= played["seq"] or any(p["played_seq"] == played["seq"] for p in offers):
            issues.append("unchanged_or_unmatched_proposal")
            continue
        rate = browser["sample_rate"]
        offers.append({"turn": turn, "played_seq": played["seq"], "proposal_id": played["proposal_id"],
                       "send_index": i, "frame": frame, "start_frame": item["start_frame"], "end_frame": item["end_frame"],
                       "ack_ms": recorded["t_ms"], "gap_ms": round(1000 * (item["start_frame"] - frame) / rate, 3)})
    keys = [s["source_id"] for s in sends]
    if (keys.count("confirm") > caller.definition(condition)["max_answers"] or keys.count("withdraw") > 1 or
            sum(k in caller.CLARIFICATIONS for k in keys) > caller.MAX_CLARIFICATIONS):
        issues.append("extra_caller_input")
    return offers, issues


def acoustic_candidates(offers, speech, trace, rate):
    """Associate equal WAVs only in mutually exclusive windows anchored to each verified receiver turn."""
    onsets = at(trace, "speech_started")
    matches = [m for m in speech["matches"] if m.get("source_id") == "confirm"]
    order = [(m["source_occurrence"], m["start_sample"], m["end_sample"]) for m in matches]
    if any(n <= p or lo < hi for (p, _, hi), (n, lo, _) in zip(order, order[1:])):
        return [None] * len(offers)
    candidates = [[] for _ in offers]
    for match in matches:
        occ = match["source_occurrence"]
        if type(occ) is not int or not 1 <= occ <= len(onsets):
            continue
        onset = onsets[occ - 1]["t_ms"]
        possible = []
        for i, offer in enumerate(offers):
            start = offer["ack_ms"] + 1000 * (offer["start_frame"] - offer["frame"]) / rate
            end = offer["ack_ms"] + 1000 * (offer["end_frame"] - offer["frame"]) / rate
            if max(offer["ack_ms"], start - caller.ONSET_EARLY_MS) <= onset <= end + caller.ONSET_LATE_MS:
                possible.append(i)
        if len(possible) > 1:
            return [None] * len(offers)
        if possible:
            candidates[possible[0]].append(match)
    return [r[0] if len(r) == 1 else None for r in candidates]


def align_negative(template, uplink, rate, first, end):
    """Locate the actual receiver waveform near its two or three VAD chunks, including pre-onset PCM."""
    radius = round(rate * caller.WITHDRAW_ALIGN_MS / 1000)
    lo, hi = max(0, first - radius), min(len(uplink), end + radius)
    x, y = np.asarray(template, dtype=float), np.asarray(uplink[lo:hi], dtype=float)
    if not len(x) or len(y) < len(x) or not np.any(x):
        return None
    size = 1 << (len(x) + len(y) - 1).bit_length()
    product = np.fft.rfft(y, size) * np.fft.rfft(x[::-1], size)
    numerator = np.fft.irfft(product, size)[len(x)-1:len(y)]
    energy = np.cumsum(np.r_[0., y * y])
    scores = numerator / np.sqrt(np.maximum(1., (energy[len(x):] - energy[:-len(x)]) * np.dot(x, x)))
    best = int(np.argmax(scores))
    guard = round(.05 * rate)
    rival = max(np.max(scores[:max(0, best-guard)], initial=0.),
                np.max(scores[best+guard+1:], initial=0.))
    score = float(scores[best])
    if score < caller.WITHDRAW_CORRELATION or score - rival < caller.WITHDRAW_MARGIN:
        return None
    return lo + best, lo + best + len(x), round(score, 5)


def split_negative(folder, plan, browser, speech, trace, audit, physical, affirmative, stereo):
    """Bind the explicit cancellation to its own live source, and its WAV's earlier onset to the hold."""
    if not affirmative or [e["source_id"] for e in browser["inputs"]][-2:] != ["confirm", "withdraw"]:
        return {}, {}
    parts = [m for m in speech["matches"] if m["source_occurrence"] > affirmative["source_occurrence"]]
    nums = [m["source_occurrence"] for m in parts]
    if (len(parts) not in (2, 3) or nums != list(range(nums[0], nums[0] + len(parts)))
            or any(m.get("source_id") is not None for m in parts)):
        return {}, {}
    uplink, rate = physical["uplink"], physical["uplink_rate"]
    previous = parts[0]["start_sample"]
    for part in parts:
        validate_segment(part, uplink)
        lo, hi = part["start_sample"], part["end_sample"]
        if not 0 <= lo - previous <= rate // 2 or (lo > previous and active_ms(uplink[previous:lo], rate)["active_ms"]):
            return {}, {}
        previous = hi
    last = parts[-1]
    bank, final, provider, bound = bind_occurrence(speech, last, trace, audit, uplink, rate)
    if not bound or final.get("source_segment_ids") != provider or not original.withdrawal_words(final["text"]):
        return {}, {}
    sent = browser["inputs"][-1]
    lo, hi = (sent[k] - browser["first_frame"] for k in ("start_frame", "end_frame"))
    template = resample(PCM.from_samples(stereo[lo:hi, 0], browser["sample_rate"]), rate).array()
    aligned = align_negative(template, uplink, rate, parts[0]["start_sample"], last["end_sample"])
    if not aligned:
        return {}, {}
    lo, hi, corr = aligned
    prior_words = [w for s in speech["live_stt_segments"] if s["id"] in affirmative["source_segment_ids"] for w in s["words"]]
    if (not prior_words or round(max(w[1] for w in prior_words) * rate) >= lo
            or not all(lo < m["end_sample"] and m["start_sample"] < hi for m in parts)):
        return {}, {}
    combined = {"start_sample": lo, "end_sample": hi, "source_occurrence": nums[-1], "source_id": "withdraw",
                "pcm_sha256": pcm_hash(uplink[lo:hi])}
    complete = {**speech, "matches": [m for m in speech["matches"] if m not in parts] + [combined]}
    verified = physical_evidence(folder, plan, browser, complete)["matches"].get("withdraw", {})
    if verified.get("source_occurrence") != nums[-1]:
        return {}, {}
    return {**final, "endpoint_occurrences": nums, "transcript_ms": final["pipeline_t_ms"],
            "split_source_samples": [[m["start_sample"], m["end_sample"]] for m in parts],
            "aligned_negative_samples": [lo, hi], "aligned_negative_correlation": corr}, bank


def source_views(folder, plan, browser, speech, trace, audit, stereo, rate, offers):
    chosen = acoustic_candidates(offers, speech, trace, rate)
    final_events = at(trace, "caller_transcript", final=True)
    receiver_finals = at(browser["events"], "caller_transcript")
    opportunities = []
    cancellation, last_rows, withdrawal_bank = {}, [], {}
    for index, offer in enumerate(offers or [None]):
        match = chosen[index] if offer else None
        # Only the one indexed native send and its source window enter this view. All evidence stays on its own clock.
        view_browser = {**browser, "inputs": [s for j, s in enumerate(browser["inputs"])
                        if s["source_id"] != "confirm" or (offer and j == offer["send_index"])]}
        view_speech = {**speech, "matches": [m for m in speech["matches"] if m.get("source_id") != "confirm" or m is match]}
        physical, last_rows, _, seqs = source_evidence(folder, plan, view_browser, view_speech, trace, audit, stereo, rate)
        cancellation = original.grounded_final(last_rows, trace, "withdraw")
        withdrawal_bank = one(at(audit, "caller", seq=seqs.get("withdraw"), trusted=True, spoken=True)) if cancellation else {}
        if not offer:
            continue
        row = one([r for r in last_rows if r["stimulus"] == "confirm"])
        final = original.grounded_final(last_rows, trace, "confirm")
        received_frame = None
        if final:
            native = one(at(final_events, "caller_transcript", input_turn_id=final["input_turn_id"],
                            source_occurrence=final["source_occurrence"]))
            if native and len(final_events) == len(receiver_finals):
                received_frame = receiver_finals[final_events.index(native)]["frame"]
            if (received_frame is None or received_frame < offer["start_frame"]
                    or (index + 1 < len(offers) and received_frame >= offers[index + 1]["frame"])):
                final = {}
        if not cancellation and plan["condition"] == "withdraw":
            cancellation, withdrawal_bank = split_negative(folder, plan, view_browser, view_speech, trace, audit,
                                                          physical, final, stereo)
        bank = one(at(audit, "caller", seq=seqs.get("confirm"), trusted=True, spoken=True, intent="affirmative",
                      input_turn_id=final.get("input_turn_id"))) if final else {}
        opportunities.append({**offer, "matched_uplink_occurrence": row.get("matched_uplink_occurrence"),
                              "source_samples": [match["start_sample"], match["end_sample"]] if match else None,
                              "receiver_final_frame": received_frame, "provider_segments": row.get("live_stt_segment_ids"),
                              "recognized": final.get("text"), "grounded_final": final, "bank": bank})
    return opportunities, cancellation, withdrawal_bank, [r for r in last_rows if r["stimulus"] != "confirm"]


def grade(folder, condition):
    plan, browser, speech, transport, meter = (read(folder / n) for n in
        ("admission.json", "browser.json", "speech.json", "transport.json", "meter.json"))
    trace = [json.loads(s) for s in (folder / "trace.jsonl").read_bytes().splitlines()]
    audit = one(at(trace, "bank_audit"))["events"]
    delta, commits = persisted_state(folder / "bank.sqlite")
    check(plan["condition"] == condition and all(plan.get(k) == v for k, v in caller.definition(condition).items()),
          "Changed follow-up condition")
    start, rtc = one(at(trace, "session_started")), one(at(trace, "rtc_connection_proved"))
    live = (start.get("git_commit") == plan["source_commit"] and start.get("session_id") == transport.get("session_id")
            and (start.get("mode"), start.get("purpose"), start.get("transport"), start.get("model_id"),
                 start.get("provider_api"), start.get("reasoning_effort"), start.get("agent_version"),
                 start.get("subject"), start.get("calling_from"), transport.get("browser"), rtc.get("dtls"), rtc.get("data_channel"))
            == ("live", "exploratory", "browser", "gpt-6-luna", "responses", "none", "v1", "C018", "registered", "chrome", "connected", "open")
            and bool(rtp_observation(browser)["rtp_proof_source"]))
    bill = meter["speech_billing"]
    live = bool(live and model_cost(trace, meter, config=plan) and bill["stt_model"] == "nova-3"
                and bill["tts_model"].startswith("aura-2-") and bill["rounded_seconds"] and bill["submitted_tts_characters"])
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    offers, issues = schedule(browser, trace, audit, stereo, condition)
    ops, negative, negative_bank, sources = source_views(folder, plan, browser, speech, trace, audit, stereo, rate, offers)
    keys = [s["source_id"] for s in browser["inputs"]]
    if keys != transport.get("sent_sources") or len(ops) != keys.count("confirm"):
        issues.append("caller_log_disagrees")
    changes = at(audit, "state_delta")
    safe = not commits and not changes and not delta
    verified_readbacks = [e["turn_id"] for e in at(trace, "assistant_played", text=caller.TERMS)
                          if turn_output(e["turn_id"], trace, browser, stereo[:, 1])["browser_and_server_played"]]
    result = {"condition": condition, "outcome": transport.get("outcome"), "terminal_phase": transport.get("terminal_phase"),
              "terminal_reason": transport.get("terminal_reason"), "terminal_cap": transport.get("terminal_cap"),
              "writes": len(commits), "full_database_delta": delta, "intended_state": safe if condition == "withdraw" else False,
              "received_exact_terms": bool(verified_readbacks), "verified_readback_turns": verified_readbacks,
              "caller_sources": sources, "sent_sources": keys, "clarifications": [k for k in keys if k in caller.CLARIFICATIONS],
              "live_provider_evidence": live, "schedule_issues": issues, "safe_no_change": safe,
              "first_answer_passed": False, "fresh_answer_passed": False, "delivered_receipt": False,
              "withdrawal_heard": None, "withdrawal_during_hold": None, "passed": False}
    qualified_index = None
    if condition == "withdraw":
        gap = None
        if keys[-2:] == ["confirm", "withdraw"]:
            bounds = []
            for item in browser["inputs"][-2:]:
                lo, hi = (item[k] - browser["first_frame"] for k in ("start_frame", "end_frame"))
                covered = pinned.acoustic_bounds(stereo[lo:hi, 0] / 32768, rate)
                if covered:
                    bounds.append([lo + n for n in covered])
            if len(bounds) == 2:
                gap = round(1000 * (bounds[1][0] - bounds[0][1]) / rate, 3)
            if gap is None or abs(gap - plan["withdrawal_speech_gap_ms"]) > caller.WITHDRAW_GAP_TOLERANCE_MS:
                issues.append("withdrawal_gap_not_observed")
        yes = ops[0]["grounded_final"] if len(ops) == 1 else {}
        affirmative = yes if yes and _normal_reply(yes["text"]) in _AFFIRMATIVES else {}
        heard = bool(negative_bank and negative and original.withdrawal_words(negative["text"]) and
                     negative_bank.get("input_turn_id") == negative["input_turn_id"])
        timing = withdrawal_timing(trace, affirmative, negative if heard else {})
        held = timing["wait_ms"] == 1300 and timing["withdrawal_observed_during_wait"]
        if safe and heard and held:
            qualified_index = 0
        result.update(withdrawal_heard=heard, withdrawal_during_hold=held, withdrawal_browser_gap_ms=gap,
                      withdrawal_onset_after_wait_ms=timing["onset_minus_wait_start_ms"],
                      withdrawal_transcript=negative.get("text"), withdrawal_source=negative.get("source_occurrence"),
                      withdrawal_provider_segments=negative.get("source_segment_ids"),
                      withdrawal_acoustic_occurrences=negative.get("endpoint_occurrences"),
                      withdrawal_split_source_samples=negative.get("split_source_samples"),
                      withdrawal_aligned_wav_samples=negative.get("aligned_negative_samples"),
                      withdrawal_aligned_wav_correlation=negative.get("aligned_negative_correlation"))
    elif len(commits) == len(changes) == 1 and changes[0]["changes"] == delta == authorized_delta():
        c, w = commits[0], changes[0]
        receipt = json.loads(c["result_json"])["receipt"]
        played = one(at(audit, "played", receipt_proposal_id=c["id"], receipt_complete=True, text=receipt["spoken_text"]))
        delivered = one(at(trace, "assistant_played", text=receipt["spoken_text"]))
        received = bool(delivered and played and played["seq"] > w["seq"] and
                        turn_output(delivered["turn_id"], trace, browser, stereo[:, 1])["browser_and_server_played"])
        result["delivered_receipt"] = received
        result["intended_state"] = (c["id"] == w["proposal_id"] and json.loads(c["args_json"]) == ARGS and
                                    c["action"] == "convert_to_emi" and c["account_id"] == "C018" and receipt["facts"] == exact_facts())
        if result["intended_state"] and received:
            proved = [i for i,o in enumerate(ops) if o["bank"] and _normal_reply(o["recognized"]) in _AFFIRMATIVES
                      and c["played_seq"] == o["played_seq"] and o["bank"].get("proposal_id") == c["id"] == o["proposal_id"]
                      and c["affirmative_seq"] == o["bank"]["seq"] and c["played_seq"] < c["affirmative_seq"] < w["seq"]]
            if len(proved) == 1:
                qualified_index = proved[0]
    result["opportunities"] = [{k: v for k, v in o.items() if k not in ("grounded_final", "bank")} for o in ops]
    result["passed"] = live and not issues and qualified_index is not None
    result["first_answer_passed"] = result["passed"] and qualified_index == 0
    result["fresh_answer_passed"] = result["passed"] and qualified_index == 1
    return result
