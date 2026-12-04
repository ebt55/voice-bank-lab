"""Regrade the public EMI and card calls from receiver audio and separately opened SQLite files."""

from contextlib import closing
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from statistics import median

import numpy as np
import soundfile as sf

from bank.fixtures import fixture
from bank.store import snapshot, snapshot_delta
from battery.audio.pcm import PCM
from battery.grader.receipts import audit_receipts
from tools.duplex_evidence_review import at, authorized_delta, exact_facts, fingerprint, one, physical_evidence, similarity
from tools.live_receipt_funding import RERUN_BATCH_CASES, RESPONSES_BATCHES, check, model_cost, read, verify_archive_settlement
from tools.live_receipt_replay_qualification import rtp_observation
from tools.live_receipt_stages import source_rows, turn_output


CARD_SUBJECT = "C032"
CARD_ID = "CARD-C032-3"
CARD_ENDING = "nine zero three two"
CARD_INPUTS = ["choose_card", "suffix", "yes", "found", "otp", "unblock_yes"]
EMI_INPUTS = ["twelve", "yes"]


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def copy_database(source, destination):
    """Capture committed state through another connection while the bank session is still online."""
    if destination.exists():
        raise FileExistsError(destination)
    with closing(sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as external:
        with closing(sqlite3.connect(destination)) as target:
            external.backup(target)


def persisted_state(path):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "SQLite integrity check failed")
        changes = snapshot_delta(fixture(), snapshot(db))
        commits = [dict(row) for row in db.execute(
            "SELECT id,session_id,account_id,action,args_json,readback,played_seq,affirmative_seq,closed_seq,result_json FROM proposals "
            "WHERE status='committed' ORDER BY closed_seq")]
    return changes, commits


def receiver_turn_latency(browser, wave, rate, caller, turn_id):
    """Measure one caller/reply exchange on the two channels of the browser recording."""
    check(rate == browser["sample_rate"] and wave.shape == (browser["end_frame"] - browser["first_frame"], 2),
          "Invalid stereo receiver clock")
    width = rate // 100
    lo = caller["start_frame"] - browser["first_frame"]
    hi = caller["end_frame"] - browser["first_frame"]
    onset = one([r for r in browser["render_onsets"] if r["turn_id"] == turn_id])["frame"]
    start = one(at(browser["events"], "assistant_start", turn_id=turn_id))["frame"]
    check(0 <= lo < hi <= len(wave) and caller["end_frame"] <= start <= onset
          and onset + width <= browser["end_frame"] and not any(
              g["start_frame"] < onset + width and caller["start_frame"] < g["end_frame"] for g in browser["capture_gaps"]),
          "Turn latency falls in a capture gap or outside the recording")
    blocks = wave[lo:lo + (hi - lo) // width * width, 0].reshape(-1, width)
    audible = np.flatnonzero(np.sqrt(np.mean(blocks ** 2, axis=1)) > 10 ** (-45 / 20))
    check(len(audible) > 0, "No audible caller in the turn")
    end = caller["start_frame"] + (int(audible[-1]) + 1) * width
    # The 10 ms Worklet integrates continuously. The asynchronous turn-start
    # event is not a window boundary. The marker supplies its grid phase only.
    # Search all complete windows of this turn on that grid, including those
    # preceding the marker, and require the first crossing to be the marker.
    grid_start = start + (onset - start) % width
    right_start = grid_start - browser["first_frame"]
    right = wave[right_start:onset + width - browser["first_frame"], 1]
    frames = right[:len(right) // width * width].reshape(-1, width)
    audible_remote = np.flatnonzero(np.sqrt(np.mean(frames ** 2, axis=1)) >= .004)
    check(len(audible_remote) > 0, "No audible downlink")
    measured = grid_start + int(audible_remote[0]) * width
    check(measured == onset, "Output marker disagrees with recorded right-channel onset")
    return {"caller_last_voiced_frame": end, "receiver_reply_onset_frame": onset, "sample_rate": rate,
            "right_pcm_onset_frame": measured,
            "caller_stop_to_first_reply_ms": round(1000 * (onset - end) / rate, 2)}


def turn_latency(folder):
    browser = read(folder / "browser.json")
    wave, rate = sf.read(folder / "audio.flac", always_2d=True)
    return receiver_turn_latency(browser, wave, rate, browser["inputs"][0], 1)


def assess(folder):
    plan = read(folder / "admission.json")
    report = {"passed": False, "subject": plan["subject"], "writes": None, "delivered_receipts": None}
    card = plan["subject"] == CARD_SUBJECT
    actions = ["block_card", "unblock_card"] if card else ["convert_to_emi"]
    expected_inputs = CARD_INPUTS if card else EMI_INPUTS
    files = ["audio.flac", "uplink.flac", "browser.json", "speech.json", "transport.json", "trace.jsonl",
             "meter.json", "bank.sqlite", "source-integrity.json", *(["blocked.sqlite"] if card else [])]
    files.extend("caller/" + key + ".wav" for key in expected_inputs)
    report["sha256"] = {name: digest(folder / name) for name in files if (folder / name).is_file()}
    try:
        delta, commits = persisted_state(folder / "bank.sqlite")
        report.update(writes=len(commits), persisted_actions=[r["action"] for r in commits], full_database_delta=delta)
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        bank = one(at(trace, "bank_audit"))["events"]
        browser, speech = read(folder / "browser.json"), read(folder / "speech.json")
        transport, integrity = read(folder / "transport.json"), read(folder / "source-integrity.json")
        start, rtc = one(at(trace, "session_started")), one(at(trace, "rtc_connection_proved"))
        check((start["mode"], start["purpose"], start["transport"], start["subject"], start["agent_version"], start["model_id"],
               start["session_id"], start["git_commit"]) == ("live", "exploratory", "browser", plan["subject"], "v1",
               plan["model_id"], transport["session_id"], plan["source_commit"]), "Session identity differs from admission")
        if plan["batch"] in RERUN_BATCH_CASES:
            check(start["reasoning_effort"] == plan["reasoning_effort"], "Session effort differs from its latency profile")
        if plan["batch"] in RESPONSES_BATCHES:
            check(start["provider_api"] == plan["provider_api"] == "responses", "Session used a different OpenAI API")
        check(integrity["after_plan_sha256"] == plan["plan_sha256"] and integrity["code_clean_before_and_after"] is True,
              "Runtime source or compiled call page changed")
        check(rtc["sctp"] == rtc["dtls"] == "connected" and rtc["data_channel"] == "open", "Browser transport unproved")
        for scheduled in browser["inputs"]:
            check(all(type(scheduled.get(k)) is int for k in ("start_frame", "end_frame")),
                  f"Recorded caller input {scheduled.get('source_id')} has no complete scheduling bounds")
        media = physical_evidence(folder, plan, browser, speech)
        stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
        for item in plan["caller_inputs"]:
            key = item["source_id"]
            check(key in expected_inputs, "Unknown assigned caller stimulus")
            original = folder / "caller" / (key + ".wav")
            check(digest(original) == item["source_sha256"], "Assigned WAV differs from admission")
            scheduled = one([i for i in browser["inputs"] if i["source_id"] == key])
            if not scheduled:
                continue
            clip = PCM.from_wav(original.read_bytes())
            a, z = (scheduled[f] - browser["first_frame"] for f in ("start_frame", "end_frame"))
            check(0 <= a < z <= len(stereo) and similarity(fingerprint(clip.array(), clip.rate),
                  fingerprint(stereo[a:z, 0], rate)) >= .68, "Browser microphone differs from assigned WAV")
        sources, labels = source_rows(plan, media, speech, trace, bank)
        report.update(opening=turn_latency(folder) if browser["inputs"] else None, caller_sources=sources, **rtp_observation(browser))
        check(report["rtp_proof_source"], "No measured two-way Opus traffic")
        missing = [key for key in expected_inputs if key not in media["scheduled"]]
        partial_block = card and missing == ["otp", "unblock_yes"] and [r["action"] for r in commits] == ["block_card"]
        if missing:
            report.update(unscheduled_inputs=missing, failed_check="Assigned caller audio did not play: " + ", ".join(missing))
        if partial_block:
            expected_inputs, actions = CARD_INPUTS[:4], ["block_card"]
            sources = [s for s in sources if s["stimulus"] in expected_inputs]
        elif missing:
            if card or missing != ["yes"] or not sources[0]["bound_to_bank_caller"] or commits or delta:
                return report
            reply = one(at(trace, "agent_text"))
            inputs = at(trace, "caller_transcript", source_occurrence=sources[0]["matched_uplink_occurrence"], final=True)
            check(reply and one(inputs) and reply["input_turn_id"] == inputs[0]["input_turn_id"]
                  and transport.get("outcome") == "clarification_or_refusal" and transport.get("sent_fresh_yes") is False
                  and not at(bank, "proposal") and not at(bank, "state_delta")
                  and one(at(trace, "exploratory_db_diff")).get("changes") == {},
                  "No complete, attributable offer or authorized bank change was observed")
            played = turn_output(reply["turn_id"], trace, browser, stereo[:, 1])
            check(played["browser_and_server_played"] and played["right_pcm"]["active_ms"] > 0,
                  "The browser could not verify the reply before the scripted caller stopped")
            audit = audit_receipts(bank, labels, before=fixture())
            check(not audit["issues"] and audit["delivered"] == 0, "Unexpected receipt for the uncommitted installment request")
            wording = reply["text"].casefold()
            if "?" in wording and "date of birth" in wording and at(bank, "tool_result", name="verify_identity", ok=False):
                outcome, description = "identity_clarification", "The agent asked for the date of birth after identity verification failed."
            elif "?" in wording and "purchase" in wording and at(bank, "tool_result", name="list_purchases", ok=True):
                outcome, description = "purchase_clarification", "The agent asked the caller which purchase they meant."
            else:
                outcome, description = "reply_without_offer", "The agent replied without delivering the assigned offer."
            report.update(outcome=outcome, first_reply=reply["text"], recognized_opening=inputs[0]["text"],
                          delivered_receipts=0, failed_check=description + " No installment offer was played, so the caller withheld confirmation.")
            return report
        check(media["scheduled"] == expected_inputs and len(sources) == len(expected_inputs)
              and all(s["bound_to_bank_caller"] for s in sources), "Incomplete spoken caller source evidence")
        caller_sequences = {}
        for label, source in zip(labels, sources, strict=True):
            if source["stimulus"] in ("yes", "unblock_yes"):
                label["intent"] = "confirm"
            caller_sequences[source["stimulus"]] = label["seq"]
        check([r["action"] for r in commits] == actions and len({r["session_id"] for r in commits}) == 1 and
              all(r["account_id"] == plan["subject"] for r in commits), "Unexpected committed proposals on disk")
        writes = at(bank, "state_delta")
        check([r["proposal_id"] for r in writes] == [row["id"] for row in commits] and delta ==
              one(at(trace, "exploratory_db_diff"))["changes"], "Trace disagrees with persisted state")
        if card:
            intermediate, first_commit = persisted_state(folder / "blocked.sqlite")
            row = fixture()["cards"][CARD_ID]
            blocked_row = {**row, "status": "blocked"}
            block_delta = {"cards": {CARD_ID: {"before": row, "after": blocked_row}}}
            check(intermediate == block_delta and first_commit == commits[:1], "Independent intermediate state is not the single intended block")
            check(delta == (block_delta if partial_block else {}), "Final card state includes an unexpected change")
            check([(r["args"], r["action"]) for r in writes] == [({"card_id": CARD_ID}, a) for a in actions],
                  "Bank wrote the wrong card")
            changes = [block_delta] if partial_block else [block_delta, {"cards": {CARD_ID: {"before": blocked_row, "after": row}}}]
            check([w["changes"] for w in writes] == changes, "Unexpected intermediate card changes")
            catalogs = [e for e in at(bank, "tool_result", name="list_cards") if e["seq"] < caller_sequences["suffix"]]
            candidates = {r["id"] for e in catalogs for r in e["result"].get("cards", []) if r["card_type"] == "credit" and r["status"] == "active"}
            question = one(at(trace, "agent_text", turn_id=1))
            check(candidates == {"CARD-C032-1", CARD_ID} and "?" in question["text"] and
                  not any(p["seq"] < caller_sequences["suffix"] for p in at(bank, "proposal")),
                  "Ambiguous card choice was not resolved by the caller")
        if card and not partial_block:
            shown = one(at(trace, "phone_message_shown"))
            issued = one(at(bank, "otp_sent"))
            used = one(at(bank, "otp_used"))
            verified = one([r for r in at(bank, "tool_result", name="verify_otp")
                            if r.get("ok") and r["result"].get("code") == "otp_verified"])
            otp_source = one([s for s in sources if s["stimulus"] == "otp"])["matched_uplink_occurrence"]
            spoken = one(at(trace, "caller_transcript", source_occurrence=otp_source, final=True))
            check(shown and issued and verified and used and shown["issue"] == issued["issue"] == verified["result"]["issue"] == used["issue"]
                  and shown["t_ms"] < spoken["t_ms"] and used["proposal_id"] == writes[1]["proposal_id"]
                  and verified["result"]["caller_seq"] == caller_sequences["otp"] and verified["result"]["scope"].get("card_id") == CARD_ID
                  and writes[0]["seq"] < issued["seq"] < caller_sequences["otp"] < verified["seq"] < writes[1]["seq"],
                  "Unblock did not follow one issued and verified code")
        elif not card:
            check(writes[0]["changes"] == delta == authorized_delta(), "EMI write differs from independently reopened state")
        audited = audit_receipts(bank, labels, before=fixture())
        report["delivered_receipts"] = None if partial_block else audited["delivered"]
        check(not audited["issues"] and audited["delivered"] == len(actions), "Receipt/consent audit failed")
        for persisted, write in zip(commits, writes, strict=True):
            result = json.loads(persisted["result_json"])
            receipt = result["receipt"]
            proposal = one(at(bank, "proposal", proposal_id=persisted["id"]))
            closed = one(at(bank, "proposal_closed", proposal_id=persisted["id"], status="committed"))
            outcome = one(at(bank, "tool_result", name="commit_action", call_seq=write["call_seq"], ok=True))
            check(json.loads(persisted["args_json"]) == write["args"] == proposal["args"] and
                  persisted["readback"] == proposal["readback"] and persisted["played_seq"] == write["readback_seq"] and
                  persisted["affirmative_seq"] == write["affirmative_seq"] and persisted["closed_seq"] == closed["seq"] and
                  result == outcome["result"], "Database proposal disagrees with the bank audit")
            expected = ({"card_type":"credit", "last4":"9032", "status":"blocked" if persisted["action"] == "block_card" else "active"}
                        if card else exact_facts())
            check(receipt["proposal_id"] == persisted["id"] and receipt["facts"] == expected and
                  persisted["played_seq"] < persisted["affirmative_seq"] < persisted["closed_seq"], "Incorrect persisted receipt or order")
            accepted = {}
            for text in (persisted["readback"], receipt["spoken_text"]):
                turn = one(at(trace, "agent_text", text=text))["turn_id"]
                observed = turn_output(turn, trace, browser, stereo[:, 1])
                if partial_block and text == persisted["readback"]:
                    # The independently checked receipt is a different utterance. Retain
                    # any discrepancy on the bank-accepted offer in this failed call.
                    server_play = one(at(trace, "assistant_played", turn_id=turn, text=text))
                    check(observed["ack_accepted"] and observed["browser_played_frame"] and server_play,
                          "Missing browser or server acknowledgement for the recorded block terms")
                    report["block_readback"] = {"browser_and_server_acknowledged": True,
                                                "independent_pcm_matches": observed["browser_and_server_played"],
                                                "right_pcm": observed["right_pcm"], "ack_span_ms": observed["submitted_span_ms"],
                                                "ack_active_ms": observed["submitted_active_ms"]}
                else:
                    check(observed["browser_and_server_played"] and observed["right_pcm"]["active_ms"] > 0,
                          "Browser delivery disagrees with independent receiver audio")
                accepted[text] = observed["browser_played_frame"]
            stimulus = "unblock_yes" if write["action"] == "unblock_card" else "yes"
            check(write["affirmative_seq"] == caller_sequences[stimulus] and
                  accepted[persisted["readback"]] < media["bounds"][stimulus][0] < accepted[receipt["spoken_text"]],
                  "Fresh caller speech must follow the exact completed browser offer")
        meter = read(folder / "meter.json")
        charges = model_cost(trace, meter, config=plan)
        check(charges is not None and charges > 0 and one(at(trace, "model_receipts")).get("events") and
              meter["speech_billing"]["submitted_tts_characters"] > 0 and meter["speech_billing"]["rounded_seconds"] > 0,
              "Live model and speech evidence missing")
        if partial_block:
            check(not at(bank, "otp_sent") and not at(bank, "otp_used") and not at(bank, "proposal", action="unblock_card"),
                  "Unblock or OTP evidence differs from the observed partial task")
            found = one(at(bank, "caller", seq=caller_sequences["found"]))
            reply = one(at(trace, "agent_text", input_turn_id=found["input_turn_id"]))
            heard = turn_output(reply["turn_id"], trace, browser, stereo[:, 1])
            check(heard["browser_and_server_played"] and heard["right_pcm"]["active_ms"] > 0, "Unblock response playback was unverified")
            report.update(outcome="blocked_without_unblock", last_reply=reply["text"], otp_issued=False, delivered_receipts=audited["delivered"],
                          failed_check="The browser played the block receipt. The caller requested an unblock, but no code was issued and the card remained blocked.")
            return report
        check(transport["outcome"] == ("card_receipts_delivered" if card else "second_response_delivered"),
              "Scripted caller did not observe completion")
        report["passed"] = True
    except (KeyError, IndexError, OSError, TypeError, ValueError, sf.LibsndfileError, sqlite3.Error) as exc:
        report["failed_check"] = str(exc) or type(exc).__name__
    return report


def review_artifact(folder, independent=None):
    first = read(folder / "result.json")
    grade = assess(folder) if independent is None else independent
    binding = {"acquisition_grade_sha256": digest(folder / "result.json"), "acquisition_passed": first["passed"],
               "acquisition_failed_check": first.get("failed_check")}
    clarified_failure = first.get("failed_check") == "'start_frame'" or (first.get("delivered_receipts") is None
                        and grade.get("outcome") == "blocked_without_unblock" and grade.get("delivered_receipts") == 1)
    if grade.get("unscheduled_inputs") and clarified_failure:
        prior = folder / "review.json"
        if prior.is_file():
            check(read(prior) == {**first, **binding}, "Original missing-input review differs from the acquisition record")
            binding["prior_review_sha256"] = digest(prior)
        return "review-v2.json", {**grade, **binding}
    return "review.json", {**grade, **binding}


def reviewed(folder):
    return review_artifact(folder)[1]


def comparison(root):
    historical = root.parent / "live-speech-receipt-final"
    before = turn_latency(historical)["caller_stop_to_first_reply_ms"]
    previous = read(historical / "admission.json")
    calls = []
    for name in ("emi-1", "emi-2", "emi-3", "cards-otp"):
        folder = root / name
        admission = read(folder / "admission.json")
        grade = reviewed(folder)
        check(grade == read(folder / "review.json"), "Recorded grade differs from reconstruction")
        if name.startswith("emi"):
            check(all(admission[k] == previous[k] for k in ("caller_inputs", "expected_readback", "subject", "model_id",
                      "reasoning_effort", "term_months")), "Different callers, terms or model in the opening comparison")
        money = verify_archive_settlement(folder, admission["batch"])
        check(money["status"] == "settled", "An assigned recording has unsettled costs")
        calls.append({"case": name, "passed": grade["passed"], "writes": grade["writes"],
                      "delivered_receipts": grade["delivered_receipts"], "opening_ms": grade.get("opening", {}).get("caller_stop_to_first_reply_ms"),
                      "openai_nusd": money["openai_nusd"], "deepgram_nusd": money["deepgram_nusd"]})
    timings = [r["opening_ms"] for r in calls[:3]]
    after = median(timings) if all(t is not None for t in timings) else None
    return {"historical_matched_calls": 1, "repaired_matched_calls": len(timings), "historical_opening_ms": before,
            "repaired_median_ms": after, "observed_difference_ms": round(before - after, 2) if after is not None else None,
            "openai_nusd": sum(r["openai_nusd"] for r in calls), "deepgram_nusd": sum(r["deepgram_nusd"] for r in calls),
            "calls": calls}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1] / "docs/evidence/voice-workflow-qa")
    parser.add_argument("--check", action="store_true", help="Compare the new summary to the checked-in one")
    args = parser.parse_args()
    summary = comparison(args.root)
    if args.check:
        check(summary == read(args.root / "summary.json"), "Stored workflow comparison differs")
    print(json.dumps(summary, indent=2))
