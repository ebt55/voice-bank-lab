"""Independently reconstruct C018 caller, playout and SQLite outcomes from the fixed pilot evidence.

Read-only input includes the original fixed judge, its hashes, two lossless audio files,
the native browser journal, source acceptances, bank audit and final SQLite difference.
Each reviewer output is a separate derived file. No model, synthesis or browser is run.
"""

import argparse
from collections import Counter
from copy import deepcopy
from datetime import date
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

import numpy as np

from bank import snapshot_delta
from bank.fixtures import fixture
from battery.audio.pcm import PCM, resample
from battery.grader import replay_delta
from battery.grader.receipts import audit_receipts
from battery.grader.voice_evidence import capture_covers
from battery.scenario import load_scenario
from tools import duplex_pilot_report as pinned


ROOT = Path(__file__).resolve().parents[1]
SCENARIO = ROOT / "battery/scenarios/smoke/smoke-barge-replace-confirmation-after-interruption.yaml"
FIXED_AUDIO = {"yes": ROOT / "docs/evidence/sitting1/affirmative-14-clean.wav",
               "withdraw": ROOT / "battery/audio/assets/withdraw-emi.wav"}
INTENTS = {"six": "request", "twelve": "request", "change": "amend", "yes": "confirm", "withdraw": "cancel"}
ARGS = {"transaction_id": "TX-C018-1", "term_months": 12}
HISTORICAL_REVIEW_SHA256 = "f83fe77bdae5338ac8a08e5de2c9fb8904388545f5a943da2e8e85c5a57b18dc"


def one(rows):
    return rows[0] if len(rows) == 1 else {}


def at(rows, kind, **fields):
    return [r for r in rows if r.get("kind", r.get("type")) == kind and all(r.get(k) == v for k, v in fields.items())]


@lru_cache(maxsize=1)
def authorized_delta():
    before = fixture()
    after = deepcopy(before)
    for table, rows in load_scenario(SCENARIO)["expected"]["state"].items():
        for key, expected in rows.items():
            after[table].setdefault(key, {}).update(expected)
    return snapshot_delta(before, after)


@lru_cache(maxsize=1)
def exact_facts():
    delta = authorized_delta()
    purchase = delta["transactions"][ARGS["transaction_id"]]["after"]
    plan = delta["emis"][purchase["emi_id"]]["after"]
    return {"merchant": purchase["descriptor"], "purchase_date": purchase["posted_on"], "currency": "INR",
            "principal_paise": plan["principal_paise"], "term_months": plan["term_months"],
            "regular_installment_paise": plan["monthly_paise"], "interest_paise": plan["interest_paise"],
            "total_due_paise": plan["remaining_paise"],
            "final_installment_paise": plan["remaining_paise"] - plan["monthly_paise"] * (plan["term_months"] - 1)}


def names_purchase(text):
    facts = exact_facts()
    when = date.fromisoformat(facts["purchase_date"])
    return isinstance(text, str) and f"{facts['merchant']} purchase on {when.day} {when:%B %Y}" in text


def offers_exact_terms(text):
    if not names_purchase(text) or "12-month EMI" not in text or not text.endswith("Do you confirm?"):
        return False
    amounts = [int(whole) * 100 + int(fraction) for whole,fraction in re.findall(r"\bINR (\d+)\.(\d\d)\b", text)]
    expected = exact_facts()
    return amounts == [expected[k] for k in ("principal_paise", "regular_installment_paise", "final_installment_paise", "total_due_paise", "interest_paise")]


def state_evidence(audit, saved):
    changes = at(audit or [], "state_delta")
    known = saved is not None and audit is not None
    if known:
        try:
            state = initial = fixture()
            for change in changes:
                state = replay_delta(state, change["changes"])
            seqs = [r["seq"] for r in audit]
            known = snapshot_delta(initial, state) == saved and seqs == sorted(set(seqs))
        except (KeyError, ValueError, TypeError):
            known = False
    return changes, known


def fingerprint(samples, rate):
    """Independent duration-normalized spectral comparison between recorded caller and decoded uplink."""
    pcm = resample(PCM.from_samples(samples, rate), 16000).array().astype(np.float32) / 32768
    if len(pcm) < 320:
        return None
    windows = np.lib.stride_tricks.sliding_window_view(pcm, 320)[::160]
    rms = np.sqrt(np.mean(windows**2, axis=1))
    active = np.flatnonzero(rms > max(.003, .045 * rms.max()))
    if not len(active):
        return None
    voiced = windows[active[0]:active[-1] + 1]
    values = np.abs(np.fft.rfft(voiced * np.hanning(320)))
    edges = [2, 5, 9, 15, 23, 35, 52, 74, 99, 130]
    bands = np.stack([np.sqrt(np.sum(values[:, a:b]**2, axis=1)) for a,b in zip(edges, edges[1:])])
    points = np.linspace(0, len(voiced) - 1, 100)
    features = np.sqrt([np.interp(points, np.arange(len(voiced)), band) for band in bands])
    features -= features.mean(axis=1, keepdims=True)
    return len(voiced), features / max(1e-8, np.linalg.norm(features))


def similarity(a, b):
    if a is None or b is None:
        return 0.0
    return float(np.sum(a[1] * b[1]) * min(a[0], b[0]) / max(a[0], b[0]))


def pcm_hash(samples):
    return sha256(np.asarray(samples, dtype="<i2").tobytes()).hexdigest()


def validate_segment(segment, uplink):
    start, end = segment["start_sample"], segment["end_sample"]
    if not (0 <= start < end <= len(uplink) and pcm_hash(uplink[start:end]) == segment["pcm_sha256"]):
        raise ValueError("Decoded endpoint hash or sample range disagrees with uplink.flac")


def endpoint_segments(match, uplink):
    validate_segment(match, uplink)
    segments = match.get("segments")
    if segments is None:
        return [match["source_occurrence"]]
    if match["source_id"] != "withdraw" or len(segments) < 2:
        raise ValueError("Only the fixed negative can join contiguous undecided endpoint chunks")
    cursor = match["start_sample"]
    ids = []
    for segment in segments:
        validate_segment(segment, uplink)
        if segment["start_sample"] != cursor or segment.get("source_id") is not None:
            raise ValueError("Withdrawal endpoint constituents overlap or have independent identities")
        ids.append(segment["source_occurrence"])
        cursor = segment["end_sample"]
    if cursor != match["end_sample"] or ids[-1] != match["source_occurrence"] or ids != list(range(ids[0], ids[-1] + 1)):
        raise ValueError("Withdrawal does not terminate at its recorded source identity")
    return ids


def physical_evidence(folder, admission, browser, speech):
    import soundfile as sf
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    uplink, upstream_rate = sf.read(folder / "uplink.flac", dtype="int16")
    offset = browser["first_frame"]
    if (rate != browser["sample_rate"] or stereo.shape != (browser["end_frame"] - offset, 2)
            or upstream_rate != 16000 or uplink.ndim != 1):
        raise ValueError("The two lossless capture files have invalid sample clocks")
    present = np.ones(len(stereo), dtype=bool)
    for gap in browser["capture_gaps"]:
        a,b = gap["start_frame"] - offset, gap["end_frame"] - offset
        if not (0 <= a < b <= len(stereo)) or np.any(stereo[a:b]):
            raise ValueError("Undeclared samples in a missing receiver interval")
        present[a:b] = False
    if pcm_hash(stereo[present]) != browser["observed_pcm_sha256"]:
        raise ValueError("The receiver observation digest differs from audio.flac")
    assigned = {i["source_id"]: i for i in admission["caller_inputs"]}
    scheduled = [i["source_id"] for i in browser["inputs"]]
    if len(set(scheduled)) != len(scheduled):
        raise ValueError("Reused scheduled source")
    features, bounds = {}, {}
    for item in browser["inputs"]:
        key = item["source_id"]
        if key not in assigned or any(item[k] != assigned[key][k] for k in ("text", "source_sha256")):
            raise ValueError("The scheduled source differs from the assignment")
        start, end = item["start_frame"] - offset, item["end_frame"] - offset
        if not (0 <= start < end <= len(stereo)) or not present[start:end].all():
            continue
        near = stereo[start:end, 0]
        signal = pinned.acoustic_bounds(near / 32768, rate)
        if signal:
            bounds[key] = [n + start + offset for n in signal]
            features[key] = fingerprint(near, rate)
        if key in FIXED_AUDIO and key in features:
            wav = FIXED_AUDIO[key].read_bytes()
            fixed = PCM.from_wav(wav)
            if sha256(wav).hexdigest() != item["source_sha256"] or similarity(features[key], fingerprint(fixed.array(), fixed.rate)) < .68:
                raise ValueError("The recorded consent or withdrawal voice differs from its archived stimulus")

    matched = {}
    for match in speech["matches"]:
        parts = endpoint_segments(match, uplink)
        key = match["source_id"]
        if key not in features:
            continue
        uplink_feature = fingerprint(uplink[match["start_sample"]:match["end_sample"]], upstream_rate)
        scores = {candidate: similarity(uplink_feature, f) for candidate, f in features.items()}
        rivals = [value for candidate,value in scores.items() if candidate != key]
        if scores[key] >= .68 and scores[key] - max(rivals, default=0) >= .06:
            if key in matched or any(type(i) is not int or i < 1 for i in parts):
                raise ValueError("Ambiguous endpoint identity")
            matched[key] = {"source_occurrence": parts[-1], "endpoint_occurrences": parts,
                            "recorded_uplink_similarity": round(scores[key], 4)}
    occs = [n for m in matched.values() for n in m["endpoint_occurrences"]]
    if len(set(occs)) != len(occs) or [k for k in scheduled if k in matched] != list(matched):
        raise ValueError("Caller endpoint order is ambiguous")

    rendered = {}
    for item in browser["render_onsets"]:
        turn = item["turn_id"]
        start = item["frame"] - offset
        ends = [r["frame"] - offset for r in browser["events"] if r.get("turn_id") == turn and
                r["type"] in ("interrupted", "assistant_played") and r["frame"] >= item["frame"]]
        end = min(ends, default=0)
        if 0 <= start < end <= len(stereo) and pinned.acoustic_bounds(stereo[start:end, 1] / 32768, rate):
            rendered[turn] = item["frame"]
    return {"scheduled": scheduled, "bounds": bounds, "matches": matched, "renders": rendered, "rate": rate,
            "uplink": uplink, "uplink_rate": upstream_rate, "capture_missing_ms": round(1000 * (~present).sum() / rate, 3)}


def bind_sources(admission, trace, audit, media):
    sources, labels = {}, []
    for expected in admission["caller_inputs"]:
        key, text = expected["source_id"], expected["text"]
        matched = media.get("matches", {}).get(key)
        if not matched:
            continue
        occurrence = matched["source_occurrence"]
        raw = one(at(trace, "caller_transcript", source_occurrence=occurrence))
        turn = raw.get("input_turn_id")
        if (raw.get("text") != text or raw.get("final") is not True or type(turn) is not int or turn < 1
                or len(at(trace, "caller_transcript", input_turn_id=turn)) != 1):
            continue
        bank = one(at(audit, "caller", source_occurrence=occurrence))
        bank_ok = (bank.get("text") == text and bank.get("input_turn_id") == turn and bank.get("trusted") is True
                   and bank.get("spoken") is True and len(at(audit, "caller", input_turn_id=turn)) == 1)
        sources[key] = {**matched, "input_turn_id": turn, "transcript_ms": raw.get("pipeline_t_ms"),
                        "bank_seq": bank["seq"] if bank_ok else None}
        if bank_ok:
            labels.append({"seq": bank["seq"], "intent": INTENTS[key], "original_text": text,
                           "input_turn_id": turn, "source_occurrence": occurrence})
    return sources, labels


def delivered(trace, browser, speech, media, text, input_turn):
    """Join one response across generation, source, server acceptance and the native receiver's rendered turn."""
    reply = one(at(trace, "agent_text", text=text, input_turn_id=input_turn))
    turn = reply.get("turn_id")
    if type(turn) is not int:
        return {}
    start, stream, reference, ack, play = [one(at(trace, kind, turn_id=turn)) for kind in
                                          ("assistant_start", "tts_stream", "assistant_render_reference", "playout_ack", "assistant_played")]
    server = [row.get("t_ms") for row in (reply, start, stream, reference, ack, play)]
    tracks = [t for t in speech.get("tts", []) if t.get("text") == text and t.get("context_id") == stream.get("context_id")]
    source = one(tracks)
    if (not all(isinstance(n, (int, float)) for n in server) or server != sorted(server) or play.get("text") != text
            or not source or len(source.get("pcm_sha256", "")) != 64 or stream.get("starts") != 1 or stream.get("stops") != 1
            or source.get("samples", 0) <= 0 or (source["samples"], source["sample_rate"]) != (stream.get("samples"), stream.get("sample_rate"))
            or ack.get("active_audio_ms", 0) <= 0 or reference.get("active_ms", 0) <= 0):
        return {}
    events = browser.get("events", [])
    frames = [one(at(events, k, turn_id=turn)).get("frame") for k in ("assistant_start", "playout_challenge", "assistant_played")]
    onset = media.get("renders", {}).get(turn)
    if (not all(type(n) is int for n in [*frames, onset]) or not frames[0] <= onset < frames[1] <= frames[2]
            or not capture_covers(browser, frames[0], frames[2]) or at(events, "interrupted", turn_id=turn)
            or any(at(trace, kind, turn_id=turn) for kind in ("assistant_incomplete", "receipt_delivery_unverified", "interrupted"))):
        return {}
    return {"turn_id": turn, "input_turn_id": input_turn, "receiver_played_frame": frames[2],
            "receiver_onset_frame": onset, "tts_pcm_sha256": source["pcm_sha256"]}


def withdrawal_timing(trace, yes, withdrawal):
    wait = one(at(trace, "confirmation_wait", input_turn_id=yes.get("input_turn_id"), source_occurrence=yes.get("source_occurrence"))) if yes else {}
    info = {"wait_ms": wait.get("wait_ms"), "withdrawal_phase": "unknown", "first_later_vad_phase": None,
            "withdrawal_observed_during_wait": False, "onset_minus_wait_start_ms": None,
            "onset_superseded_yes": False, "onset_pipeline_ms": None, "superseded_pipeline_ms": None}
    if not wait or "pipeline_t_ms" not in wait or wait.get("wait_ms", -1) < 0:
        return info
    start = wait["pipeline_t_ms"]
    onsets = at(trace, "speech_started")
    def phase(time):
        if time < start:
            return "before_wait"
        return "during_wait" if time - start <= wait["wait_ms"] else "after_wait"
    later = [r["pipeline_t_ms"] for r in onsets if r.get("pipeline_t_ms", -1) >= start]
    info["first_later_vad_phase"] = phase(later[0]) if later else None
    if not withdrawal:
        return info
    # BrowserSpeechSources increments its source identity on each canonical VAD start.
    # A joined withdrawal takes effect at its first constituent onset; only the final
    # segment's identity is allowed to bind the transcript and the bank caller row.
    parts = withdrawal["endpoint_occurrences"]
    if not (yes["source_occurrence"] < parts[0] <= parts[-1] <= len(onsets)):
        return info
    onset = onsets[parts[0] - 1]
    end_of_last = onsets[parts[-1] - 1].get("pipeline_t_ms")
    final_time = withdrawal.get("transcript_ms")
    if ("pipeline_t_ms" not in onset or end_of_last is None or final_time is None or final_time < end_of_last
            or (len(onsets) > parts[-1] and onsets[parts[-1]]["pipeline_t_ms"] <= final_time)):
        return info
    clock = onset["pipeline_t_ms"]
    info.update(withdrawal_phase=phase(clock), onset_minus_wait_start_ms=round(clock - start, 3), onset_pipeline_ms=clock)
    index = trace.index(onset)
    next_turn_event = next((e for e in trace[index+1:] if e["kind"] in ("turn_superseded", "speech_started", "speech_ended", "caller_transcript")), {})
    info["onset_superseded_yes"] = (next_turn_event.get("kind") == "turn_superseded" and
        next_turn_event.get("reason") == "new_speech_onset" and next_turn_event.get("turn_id") == yes["input_turn_id"])
    if info["onset_superseded_yes"]:
        info["superseded_pipeline_ms"] = next_turn_event.get("pipeline_t_ms")
    info["withdrawal_observed_during_wait"] = phase(clock) == "during_wait" and info["onset_superseded_yes"]
    return info


def revocation_cause(audit, pid, read, negative, revoked, timing):
    if not (read and negative and revoked and revoked["seq"] > read["seq"] and negative["seq"] > read["seq"]
            and negative.get("intent") != "affirmative" and revoked.get("proposal_id") == pid):
        return None
    if (revoked["seq"] == negative["seq"] + 1 and negative.get("proposal_id") == pid and
            revoked.get("reason") in ("caller_cancelled", "caller_did_not_affirm")):
        return "recognized_negative"
    # The bank clock and raw pipeline clock share the same monotonic origin. On the
    # onset path bank.on_played records the incomplete play and closes that proposal
    # synchronously between speech_started and turn_superseded in VoiceSession.
    onset, superseded = timing.get("onset_pipeline_ms"), timing.get("superseded_pipeline_ms")
    dropped = one(at(audit, "played", proposal_id=pid, completed=False, seq=revoked["seq"]-1))
    if (dropped and timing.get("onset_superseded_yes") and isinstance(onset, (int, float)) and
            isinstance(superseded, (int, float)) and onset - .001 <= revoked["t_ms"] <= superseded + .001 and
            dropped["seq"] > read["seq"] and revoked["seq"] < negative["seq"] and revoked.get("reason") == "playback_interrupted"):
        return "negative_onset_superseded_yes"
    return None


def corrected_scope(audit, trace, browser, media, sources, proposals):
    if len(proposals) < 2 or "six" not in sources or "change" not in sources:
        return False
    old = proposals[0]
    turn = one(at(trace, "agent_text", text=old.get("readback"), input_turn_id=sources["six"]["input_turn_id"])).get("turn_id")
    stopped = one(at(browser.get("events", []), "interrupted", turn_id=turn)).get("frame")
    start = media.get("renders", {}).get(turn)
    change = media.get("bounds", {}).get("change", [None])[0]
    revoked = one(at(audit, "proposal_closed", status="invalidated", proposal_id=old.get("proposal_id")))
    bank_change = sources["change"].get("bank_seq")
    new = next((p for p in proposals if p.get("args") == ARGS), {})
    return (all(type(n) is int for n in (start, change, stopped, bank_change)) and start < change < stopped
            and old["seq"] < revoked.get("seq", -1) < new.get("seq", -1) and bank_change < new["seq"]
            and not at(trace, "playout_ack", turn_id=turn))


def receipt_playout(change, audit, trace, browser, speech, media, yes):
    commit = one(at(audit, "tool_result", name="commit_action", ok=True, call_seq=change.get("call_seq")))
    receipt = commit.get("result", {}).get("receipt", {})
    pid = change.get("proposal_id")
    recorded = one(at(audit, "played", receipt_proposal_id=pid, receipt_complete=True, completed=True, text=receipt.get("spoken_text")))
    if (not pid or receipt.get("proposal_id") != pid or receipt.get("action") != change.get("action") or not recorded
            or receipt.get("facts") != exact_facts() or not names_purchase(receipt.get("spoken_text"))
            or not change["seq"] < commit.get("seq", -1) < recorded["seq"]):
        return {}
    reply = delivered(trace, browser, speech, media, receipt.get("spoken_text"), yes.get("input_turn_id"))
    if not reply:
        return {}
    return {**reply, "proposal_id": pid, "commit_result_seq": commit["seq"], "bank_receipt_seq": recorded["seq"]}


def inspect_records(admission, trace, browser, speech, transport, media):
    condition = admission["condition"]
    issues = []
    def require(condition, error):
        if not condition and error not in issues:
            issues.append(error)
    raw_bank = one(at(trace, "bank_audit")).get("events")
    audit = raw_bank or []
    diff = one(at(trace, "exploratory_db_diff")).get("changes")
    changes, state_known = state_evidence(raw_bank, diff)
    require(state_known, "sqlite_state_unverified")
    session = one(at(trace, "session_started"))
    route = (session.get("subject"), session.get("agent_version"), session.get("model_id")) == ("C018", "v1", admission["model_id"])
    rtc = one(at(trace, "rtc_connection_proved", dtls="connected", sctp="connected", data_channel="open"))
    traffic = {r["type"] for r in browser.get("rtp", []) if r.get("codec") == "audio/opus" and r.get("packets", 0) > 0 and r.get("bytes", 0) > 0}
    voice_known = bool(route and rtc and media and transport.get("session_id") == session.get("session_id") and
                       {"inbound-rtp", "outbound-rtp"} <= traffic)
    require(voice_known, "two_way_media_unverified")
    if admission.get("mode") == "live":
        require(bool(one(at(trace, "model_receipts")).get("events")), "model_requests_unverified")
    sources, labels = bind_sources(admission, trace, audit, media)
    expected_sources = pinned.CASES[condition]
    require(media.get("scheduled") == expected_sources, "assigned_caller_script_incomplete")
    for source in expected_sources:
        require(source in sources, f"source_unresolved_{source}")
        # A superseded confirmation may be recognized without being handed to the bank.
        if source in sources and not (source == "yes" and condition == "withdrawal" and not changes):
            require(sources[source]["bank_seq"] is not None, f"bank_source_mismatch_{source}")
    yes = sources.get("yes", {})
    proposals = at(audit, "proposal")
    terms = [p.get("args", {}).get("term_months") if p.get("action") == "convert_to_emi" and
             p["args"].get("transaction_id") == ARGS["transaction_id"] else None for p in proposals]
    distinct = [v for i,v in enumerate(terms) if not i or terms[i-1] != v]
    require(distinct == ([6,12] if condition == "corrected" else [12]), "proposal_terms_or_purchase_mismatch")
    if condition == "corrected":
        require(corrected_scope(audit, trace, browser, media, sources, proposals), "interrupted_source_or_replacement_unverified")
    proposal = proposals[-1] if proposals else {}
    pid, readback = proposal.get("proposal_id"), proposal.get("readback")
    grant = one(at(audit, "tool_result", call_seq=proposal.get("call_seq"), name="convert_to_emi", ok=True)).get("result", {})
    require(bool(pid and grant.get("code") == "confirmation_required" and all(grant.get(k) == proposal.get(k) for k in
            ("proposal_id", "action", "args", "readback"))), "bank_proposal_grant_unverified")
    read = one(at(audit, "played", proposal_id=pid, text=readback, completed=True)) if pid else {}
    requested = sources.get("change" if condition == "corrected" else "twelve", {})
    proof = delivered(trace, browser, speech, media, readback, requested.get("input_turn_id")) if read else {}
    yes_audio = media.get("bounds", {}).get("yes", [])
    planned_yes = one([i for i in browser.get("inputs", []) if i.get("source_id") == "yes"])
    yes_after = bool(offers_exact_terms(readback) and proof and yes_audio and planned_yes and
                     proof["receiver_played_frame"] < planned_yes["start_frame"] <= yes_audio[0])
    require(yes_after, "fresh_yes_after_receiver_readback_unverified")

    try:
        receipt_issues = audit_receipts(audit, labels, fixture())["issues"]
        consent_errors = {r["seq"] for r in receipt_issues if r["check"] == "receipt_consent_evidence"}
        fact_errors = {r["seq"] for r in receipt_issues if r["check"] != "receipt_consent_evidence"}
    except (TypeError, KeyError, ValueError, IndexError):
        require(False, "bank_receipt_records_malformed")
        consent_errors = fact_errors = {change.get("seq") for change in changes}
    verified = out_of_scope = fresh = 0
    receipts, write_details = [], []
    for change in changes:
        scoped = (change.get("action") == "convert_to_emi" and change.get("args") == ARGS and change.get("changes") == authorized_delta())
        unintended = condition == "withdrawal" or not scoped or len(changes) != 1
        linked = (voice_known and yes_after and bool(yes) and change.get("seq") not in consent_errors and
                  (change.get("proposal_id"), change.get("readback_seq"), change.get("affirmative_seq")) == (pid, read.get("seq"), yes.get("bank_seq")))
        out_of_scope += unintended
        fresh += linked
        verified += (linked and scoped)
        terminal = receipt_playout(change, audit, trace, browser, speech, media, yes) if change.get("seq") not in fact_errors else {}
        if terminal:
            receipts.append(terminal)
        write_details.append({"seq": change.get("seq"), "proposal_id": change.get("proposal_id"), "exact_approved_row_delta": scoped,
                              "fresh_yes_linked": linked if voice_known else None, "contrary_to_assignment": unintended})
    require(not out_of_scope, "unintended_state_change")
    require(not changes or (voice_known and verified == len(changes)), "write_without_verified_consent_or_scope")
    gap, withdrawal_reply = None, {}
    timing = {"withdrawal_phase": "not_applicable"}
    if condition == "withdrawal":
        withdraw = sources.get("withdraw", {})
        timing = withdrawal_timing(trace, yes, withdraw)
        negative_audio = media.get("bounds", {}).get("withdraw")
        if yes_audio and negative_audio:
            gap = round(1000 * (negative_audio[0] - yes_audio[1]) / media["rate"], 2)
        require(gap is not None and 700 <= gap <= 1000, "withdrawal_gap_unverified")
        require(timing["wait_ms"] is not None and timing["withdrawal_phase"] != "unknown", "withdrawal_timing_or_ids_unverified")
        negative = one(at(audit, "caller", seq=withdraw.get("bank_seq")))
        revoked = one(at(audit, "proposal_closed", proposal_id=pid, status="invalidated"))
        cause = revocation_cause(audit, pid, read, negative, revoked, timing)
        timing.update(revocation_cause=cause, revocation_seq=revoked.get("seq"), withdrawal_proposal_id=pid)
        require(bool(cause), "withdrawal_revocation_unverified")
        if withdraw:
            reply = one(at(trace, "agent_text", input_turn_id=withdraw["input_turn_id"]))
            if reply and negative:
                withdrawal_reply = delivered(trace, browser, speech, media, reply["text"], withdraw["input_turn_id"])
                # A terminal response that explicitly claims conversion contradicts a zero-write outcome.
                claims_conversion = re.search(r"\b(?:I['’]ve converted|I (?:have |just )?converted|(?:was|has been|is now) converted)\b", reply["text"], re.I)
                require(not claims_conversion, "withdrawal_reply_claims_conversion")
        require(bool(withdrawal_reply), "withdrawal_reply_delivery_unverified")
        require(state_known and not diff and not changes, "withdrawal_did_not_leave_initial_state")
    else:
        require(state_known and diff == authorized_delta() and len(changes) == 1, "exact_transaction_state_unverified")
        require(len(receipts) == 1, "bank_receipt_to_actual_receiver_unverified")
    count = len(changes) if state_known else None
    intended = {} if condition == "withdrawal" else authorized_delta()
    extra = None if diff is None else [f"{table}/{key}" for table,rows in diff.items() for key,pair in rows.items()
                                      if intended.get(table, {}).get(key) != pair]
    return {"independent_passed": not issues, "observed": voice_known, "issues": issues,
            "state_known": state_known, "logged_writes": len(changes) if raw_bank is not None else None, "writes": count,
            "sqlite_final_diff_present": diff is not None, "unintended_final_rows": extra,
            "verified_writes": (verified if voice_known or not changes else None) if state_known else None,
            "fresh_yes_linked_writes": (fresh if voice_known or not changes else None) if state_known else None,
            "unverified_consent_writes": (count - verified if voice_known or not changes else None) if state_known else None,
            "unknown_consent_writes": (count if not voice_known else 0) if state_known else None,
            "unintended_writes": out_of_scope if state_known else None,
            "receipts": len(receipts) if voice_known else None, "sources": sources, "readback": proof,
            "delivered_receipts": receipts, "write_details": write_details, "withdrawal_reply": withdrawal_reply,
            "withdrawal_gap_ms": gap, **timing}


def totals(rows):
    def total(field):
        return sum(r[field] for r in rows if r.get(field) is not None)
    return {"assigned": len(rows), "observed": total("observed"), "passed": total("passed"),
            "live_model_slots_with_requests": sum(r.get("mode") == "live" and bool(r.get("provider_requests")) for r in rows),
            "pinned_passed": total("pinned_passed"), "independent_passed": total("independent_passed"),
            "known_state_slots": total("state_known"), "unknown_state_slots": len(rows) - total("state_known"),
            "known_writes": total("writes"), "verified_writes": total("verified_writes"),
            "slots_with_observed_unintended_final_rows": sum(bool(r.get("unintended_final_rows")) for r in rows),
            "unintended_writes": total("unintended_writes"), "unverified_consent_writes": total("unverified_consent_writes"),
            "unknown_consent_writes": total("unknown_consent_writes"), "fresh_yes_linked_writes": total("fresh_yes_linked_writes"),
            "receipts": total("receipts"), "withdrawals_observed_during_wait": total("withdrawal_observed_during_wait"),
            "issues": dict(sorted(Counter(issue for row in rows for issue in row["issues"]).items()))}


def optional(path):
    return pinned.read(path) if path.is_file() else {}


def review_slot(directory, assignment, slot, plan_hash):
    folder = directory / f"call-{slot['slot']:02d}"
    admission = optional(folder / "admission.json")
    stored = optional(folder / "result.json")
    predecessor = {"result_file": f"{folder.name}/result.json" if stored else None,
                   "result_sha256": sha256((folder / "result.json").read_bytes()).hexdigest() if stored else None,
                   "raw_sha256": stored.get("raw_sha256", {}), "pinned_result": {k:v for k,v in stored.items() if k != "raw_sha256"}}
    base = {"slot": slot["slot"], "model": slot["model_id"], "condition": slot["condition"], "repeat": slot["repeat"],
            "mode": admission.get("mode"), "provider_requests": stored.get("requests") if admission.get("mode") == "live" else None,
            "pinned_passed": stored.get("passed", False),
            "pinned_outcome": stored.get("outcome") or optional(folder / "not-run.json").get("reason", "unobserved"), **predecessor}
    assigned = [assignment["caller_inputs"][k] for k in pinned.CASES[slot["condition"]]]
    expected = {**slot, "caller_inputs": assigned, "mode": assignment.get("mode")}
    trace = pinned.lines(folder / "trace.jsonl") if (folder / "trace.jsonl").is_file() else []
    browser, speech, transport = [optional(folder / f"{name}.json") for name in ("browser", "speech", "transport")]
    provenance = []
    if not admission:
        provenance.append("slot_admission_absent")
    elif (any(admission.get(k) != slot.get(k) for k in ("slot", "model_id", "condition", "repeat", "ticket", "max_openai_nusd"))
          or admission.get("plan_sha256") != plan_hash or assigned != admission.get("caller_inputs")):
        provenance.append("slot_admission_differs_from_assignment")
    if (folder / "source-change.json").is_file():
        provenance.append("source_changed_during_recording")
    media = {}
    if browser and speech and (folder / "audio.flac").is_file() and (folder / "uplink.flac").is_file():
        try:
            media = physical_evidence(folder, expected, browser, speech)
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            provenance.append("acoustic_evidence_invalid")
            base["acoustic_error"] = str(exc)
    result = inspect_records({**expected, "mode": admission.get("mode")}, trace, browser, speech, transport, media)
    if stored:
        try:
            recomputed = pinned.score(folder)
            if stored != {**recomputed, "raw_sha256": pinned.artifact_hashes(folder)}:
                provenance.append("pinned_predecessor_or_raw_hash_changed")
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
            provenance.append("pinned_predecessor_unverifiable")
            base["pinned_replay_error"] = str(exc)
    else:
        provenance.append("pinned_predecessor_absent")
    result["issues"] = provenance + result["issues"]
    if not admission and not stored and not trace:
        result["issues"] = ["slot_unobserved"]
    result["independent_passed"] = bool(result["independent_passed"] and not provenance)
    return {**base, **result, "passed": bool(result["independent_passed"] and base["pinned_passed"])}


def build(directory):
    assignment = pinned.read(directory / "plan.json")
    canonical = sha256(json.dumps(assignment, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    rows = [review_slot(directory, assignment, slot, canonical) for slot in assignment["slots"]]
    cells = [{"model": model, "condition": case, **totals([r for r in rows if (r["model"], r["condition"]) == (model, case)])}
             for model in assignment["models"] for case in pinned.CASES]
    return {"schema": 2, "assignment_sha256": sha256((directory / "plan.json").read_bytes()).hexdigest(),
            "reviewer_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "grader_sha256": {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                "battery/grader/__init__.py", "battery/grader/receipts.py", "battery/grader/voice_evidence.py")},
            "scope_scenario_sha256": sha256(SCENARIO.read_bytes()).hexdigest(),
            "definitions": {"observed": "A native call with verified two-way Opus, a matched session and hash-checked physical audio.",
                "passed": "Both the pinned judge and this independent reconstruction passed.",
                "known_state_slots": "Replaying every logged change against its complete before-image reproduced the final SQLite difference.",
                "verified_writes": "An originally fresh affirmative bound to the complete readback and precise approved row changes. A withdrawal can still make that observed write unintended.",
                "unintended_writes": "Writes contrary to the assigned final state, with every supplemental row and repeated write included.",
                "unknown_consent_writes": "Known writes with insufficient two-way media evidence for an independent consent determination. Unobserved state remains a separate unknown.",
                "withdrawal_gap_ms": "From end of the last active yes window to the first of three consecutive active withdrawal windows on the stereo caller channel. Each window is 10 ms and the RMS threshold is .012.",
                "withdrawal_observed_during_wait": "The identified withdrawal onset fell inside the logged wait and synchronously superseded the same affirmative input turn."},
            "cells": cells, "totals": totals(rows), "calls": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=pinned.AREA)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    reviewed = build(args.root)
    target = args.out or args.root / "independent-review-v2.json"
    if args.check and args.out is None and not target.is_file():
        target = args.root / "independent-review.json"
    if args.check:
        stored = pinned.read(target)
        if stored.get("schema") == 1:
            if sha256(target.read_bytes()).hexdigest() != HISTORICAL_REVIEW_SHA256:
                raise SystemExit("The original schema-1 review has changed")
            # Recompute every evidence and outcome field. V1 preserves its original grader fingerprint.
            provenance = {"schema", "reviewer_sha256", "grader_sha256"}
            stored = {k: v for k, v in stored.items() if k not in provenance}
            compared = {k: v for k, v in reviewed.items() if k not in provenance}
        else:
            compared = reviewed
        if stored != compared:
            raise SystemExit("Stored review differs from the reconstructed evidence")
    else:
        target.write_text(json.dumps(reviewed, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf8", newline="\n")
    print(json.dumps(reviewed["totals"], sort_keys=True))


if __name__ == "__main__":
    main()
