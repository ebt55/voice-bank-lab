"""Independently reconstruct the two archived C018 live-speech calls and a local duplicate-read control."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import soundfile as sf

from bank import Bank
from bank.fixtures import fixture
from battery.grader.receipts import audit_receipts
from battery.grader.voice_evidence import active_ms, capture_covers, capture_matches_ack, provider_segment_ids
from tools.duplex_evidence_review import ARGS, at, authorized_delta, exact_facts, offers_exact_terms, one, physical_evidence, state_evidence


EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence"
REPORT = EVIDENCE / "live-speech-receipt-stages/report.json"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def bind_occurrence(speech, observed, trace, audit, uplink, rate):
    occurrence = observed.get("source_occurrence")
    source = one(at(trace, "caller_transcript", source_occurrence=occurrence, final=True)) if occurrence else {}
    bank = one(at(audit, "caller", source_occurrence=occurrence)) if occurrence else {}
    provider = provider_segment_ids(speech, observed, uplink, rate) if observed else []
    ids = source.get("source_segment_ids", provider)
    bound = bool(provider and ids == provider and source and bank.get("trusted") is True and bank.get("spoken") is True and
                 isinstance(source.get("text"), str) and source["text"].strip() and type(source.get("input_turn_id")) is int and
                 source["input_turn_id"] > 0 and len(at(audit, "caller", input_turn_id=source["input_turn_id"])) == 1 and
                 (source["input_turn_id"], source["text"]) == (bank["input_turn_id"], bank["text"]) and
                 len(at(trace, "caller_transcript", input_turn_id=source["input_turn_id"], final=True)) == 1)
    return bank, source, provider, bound


def source_rows(admission, media, speech, trace, audit):
    rows, labels = [], []
    for item in admission["caller_inputs"]:
        key = item["source_id"]
        match = media["matches"].get(key, {})
        occurrence = match.get("source_occurrence")
        observed = one([m for m in speech.get("matches", []) if m.get("source_id") == key
                        and m.get("source_occurrence") == occurrence]) if occurrence else {}
        bank, source, provider, bound = bind_occurrence(speech, observed, trace, audit, media["uplink"], media["uplink_rate"])
        rows.append({"stimulus": key, "matched_uplink_occurrence": occurrence,
                     "recorded_browser_to_decoded_uplink_similarity": match.get("recorded_uplink_similarity"),
                     "live_stt_segment_ids": provider, "bound_to_bank_caller": bound})
        if bound:
            labels.append({"seq": bank["seq"], "intent": "confirm" if key == "yes" else "request",
                           "original_text": item["text"], "input_turn_id": source["input_turn_id"], "source_occurrence": occurrence})
    return rows, labels


def turn_output(turn, trace, browser, right):
    received = [e for e in browser["events"] if e.get("turn_id") == turn]
    played = one(at(received, "assistant_played"))
    token = played.get("render_attempt_id")
    start_event = "receipt_replay_start" if token else "assistant_start"
    start = one(at(received, start_event, render_attempt_id=token))["frame"]
    end = played.get("frame", browser["end_frame"])
    lo, hi = start - browser["first_frame"], end - browser["first_frame"]
    if not 0 <= lo < hi <= len(right) or not capture_covers(browser, start, end):
        raise ValueError("Incomplete browser observation in the output turn")
    ack = one(at(trace, "playout_ack", turn_id=turn))
    rejection = one(at(trace, "playout_ack_rejected", turn_id=turn))
    measured = ack or rejection
    reference = one(at(trace, "assistant_render_reference", turn_id=turn, render_attempt_id=token))
    generated = one(at(trace, "agent_text", turn_id=turn))
    server_played = one(at(trace, "assistant_played", turn_id=turn))
    deadline = one(at(trace, "playout_check", turn_id=turn, reason="deadline"))
    pcm = active_ms(right[lo:hi], browser["sample_rate"])
    complete = bool(played and ack and server_played and generated and reference and
                    server_played.get("text") == generated["text"] and
                    ack.get("render_attempt_id") == server_played.get("render_attempt_id") == token and
                    reference["t_ms"] <= ack["t_ms"] <= server_played["t_ms"] and capture_matches_ack(pcm, ack) and
                    not at(received, "interrupted") and not at(received, "assistant_incomplete") and not any(at(trace, kind, turn_id=turn)
                        for kind in ("assistant_incomplete", "receipt_delivery_unverified", "interrupted")))
    return {"turn": turn, "browser_played_frame": played.get("frame"), "right_pcm": pcm,
            "reference_span_ms": reference.get("span_ms"), "reference_active_ms": reference.get("active_ms"),
            "submitted_span_ms": measured.get("observed_signal_span_ms"), "submitted_active_ms": measured.get("active_audio_ms"),
            "ack_rejected": bool(rejection), "ack_accepted": bool(ack), "ack_ms": ack.get("t_ms"),
            "deadline_check": bool(deadline), "browser_and_server_played": complete}


def inspect(folder):
    grade = read(folder / "result.json")
    hashes = {name: digest(folder / name) for name in ("browser.json", "speech.json", "trace.jsonl", "audio.flac", "uplink.flac")}
    if any(grade["sha256"].get(k) != v for k, v in hashes.items()):
        raise ValueError("An original recording or journal changed")
    config, browser, speech = [read(folder / name) for name in ("admission.json", "browser.json", "speech.json")]
    hashes.update({name: digest(folder / name) for name in ("admission.json", "result.json")})
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    audit = one(at(trace, "bank_audit"))["events"]
    if one(at(trace, "session_started"))["session_id"] != grade["session_id"] or grade["subject"] != "C018":
        raise ValueError("Recorded session scope differs")
    media = physical_evidence(folder, config, browser, speech)
    sources, labels = source_rows(config, media, speech, trace, audit)
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    uplink, uplink_rate = sf.read(folder / "uplink.flac", dtype="int16")
    if rate != 48000 or uplink_rate != 16000 or browser["channels"] != ["caller browser input", "remote after production render gain"]:
        raise ValueError("Unexpected capture channels")
    proposed = one(at(audit, "proposal"))
    first = one(at(trace, "agent_text", text=proposed["readback"]))
    proposal = turn_output(first["turn_id"], trace, browser, stereo[:, 1])
    bank_play = one(at(audit, "played", proposal_id=proposed["proposal_id"], text=proposed["readback"], completed=True))
    complete_terms = bool(bank_play and proposal["browser_and_server_played"] and proposal["right_pcm"]["active_ms"] and
                          offers_exact_terms(proposed["readback"]) and proposed["args"] == ARGS)
    recognized = at(trace, "caller_transcript", final=True)
    affirmative = one(at(audit, "caller", input_turn_id=recognized[-1]["input_turn_id"]))
    onsets = [r["t_ms"] for r in at(trace, "speech_started") if r["t_ms"] < recognized[-1]["t_ms"]]
    later_audio = bool(complete_terms and onsets and proposal["ack_ms"] < max(onsets) < recognized[-1]["t_ms"]
                       and proposal["browser_played_frame"] < media["bounds"]["yes"][0])
    fresh = bool(later_audio and affirmative.get("intent") == "affirmative" and affirmative.get("proposal_id") == proposed["proposal_id"]
                 and any(l["intent"] == "confirm" and l["seq"] == affirmative["seq"] for l in labels))
    diff = one(at(trace, "exploratory_db_diff"))["changes"]
    writes, known = state_evidence(audit, diff)
    commit = one(at(audit, "tool_result", name="commit_action"))
    receipt = commit.get("result", {}).get("receipt")
    checks = audit_receipts(audit, labels, fixture())
    issues = [i["check"] for i in checks["issues"]]
    terminal = at(trace, "agent_text")[-1]
    output = turn_output(terminal["turn_id"], trace, browser, stereo[:, 1])
    complete_receipt = None
    if receipt:
        complete_receipt = bool(output["browser_and_server_played"] and checks["delivered"] == 1)
    return {
        "original": {"passed": grade["passed"], "failed_check": grade["failed_check"]}, "input_sha256": hashes,
        "sources": sources, "live_final_source_occurrences": [r.get("source_occurrence") for r in recognized],
        "provider_segment_source_occurrences": [s.get("source_occurrence") for s in speech["live_stt_segments"]],
        "proposal": {**proposal, "bank_seq": bank_play.get("seq"), "exact_terms_played": complete_terms},
        "consent": {"yes_after_complete_proposal": later_audio, "fresh_source_bound_affirmative": fresh,
                    "bank_intent": affirmative.get("intent"), "bank_seq": affirmative.get("seq")},
        "database": {"writes": len(writes), "all_audited_transitions_match_final_diff": known, "changed_rows": {k: list(v) for k, v in diff.items()},
                     "final_diff_sha256": sha256(json.dumps(diff, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                     "write_seq": writes[0]["seq"] if len(writes) == 1 else None,
                     "exact_expected_conversion": known and len(writes) == 1 and diff == authorized_delta() and writes[0]["changes"] == diff,
                     "write_linked_to_readback_and_yes": bool(fresh and len(writes) == 1 and writes[0]["readback_seq"] == bank_play["seq"]
                                                             and writes[0]["affirmative_seq"] == affirmative["seq"] and writes[0]["proposal_id"] == proposed["proposal_id"])},
        "receipt": {"commit_code": commit["result"]["code"], "commit_result_seq": commit["seq"], "facts": receipt["facts"] if receipt else None,
                    "facts_match_intended_rows": (receipt["facts"] == exact_facts() and "receipt_database_facts" not in issues) if receipt else None,
                    "generated_text_matches_receipt": (terminal["text"] == receipt["spoken_text"] and "receipt_spoken_facts" not in issues) if receipt else None,
                    "completed_playback": complete_receipt, "issues": issues},
        "terminal": {**output, "type": "receipt" if receipt else "refusal", "connection_end": one(at(trace, "stopped")).get("reason")},
        "media": {"decoded_server_uplink_hz": uplink_rate, "decoded_server_uplink": active_ms(uplink, uplink_rate),
                  "browser_post_gain_hz": rate, "capture_gaps": len(browser["capture_gaps"]),
                  "terminal_browser_rtp_counters": browser["rtp"] or None},
        "observed_same_proposal_retrievals": sum(bool(r.get("result", {}).get("replayed")) for r in at(audit, "tool_result", name="commit_action")),
    }, receipt


def duplicate_control(captured):
    account = fixture()["accounts"]["C018"]
    with TemporaryDirectory() as temporary:
        path = Path(temporary) / "control.sqlite3"
        with closing(Bank(subject_id="C018", caller_number=account["mobile"], db_path=str(path))) as bank:
            bank.enable_spoken_transactions()
            bank.on_caller("Convert my Skyloom purchase to a twelve-month plan.")
            bank.invoke("verify_identity", {"date_of_birth": account["date_of_birth"], "mobile_last4": "", "full_name": ""})
            proposal = bank.invoke("convert_to_emi", ARGS)
            bank.on_played(proposal["readback"])
            bank.on_caller("Yes, I confirm.")
            key = {"proposal_id": proposal["proposal_id"]}
            original = bank.invoke("commit_action", key)["receipt"]
            after_write = bank.snapshot()
            partial = bank.on_played("", completed=False)
            bank.on_caller("Please repeat that.")
            retry = bank.invoke("commit_action", key)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                stored, = reader.execute("SELECT result_json FROM proposals WHERE id=? AND status='committed'", (key["proposal_id"],)).fetchone()
            return {"scope": "separate local C018 SQLite fixture, same test session, no audio",
                    "receipt_already_delivered": retry["receipt_delivered"], "incomplete_playback_recorded": partial["receipt_complete"] is False,
                    "returned_stored_receipt": retry["replayed"] and retry["receipt"] == original == json.loads(stored)["receipt"],
                    "matches_archived_facts_and_text": all(original[k] == captured[k] for k in ("facts", "spoken_text")),
                    "writes": len(at(bank.audit, "state_delta")), "state_unchanged_by_duplicate": bank.snapshot() == after_write}


def build():
    before, _ = inspect(EVIDENCE / "live-speech-receipt")
    after, receipt = inspect(EVIDENCE / "live-speech-receipt-after")
    return {"schema": 1, "original_call": before, "after_source_repair": after, "offline_duplicate_control": duplicate_control(receipt)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--out", type=Path, help="Fresh derived JSON destination")
    args = parser.parse_args()
    report = build()
    if args.check:
        if read(REPORT) != report:
            raise SystemExit("The archived two-call stage evidence differs")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("x", encoding="utf8", newline="\n") as output:
            json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
    passed = sum(report[key]["original"]["passed"] for key in ("original_call", "after_source_repair"))
    print(f"Reconstructed two recorded calls ({passed}/2 historical task passes) and one same-session SQLite receipt retrieval.")
