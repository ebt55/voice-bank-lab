"""Nine public native Chrome trials of consent immediately following delivered EMI terms."""

import asyncio
from hashlib import sha256
import json
from pathlib import Path
import re

import soundfile as sf

from bank.bank import _AFFIRMATIVES, _normal_reply
from tools.duplex_evidence_review import ARGS, at, authorized_delta, exact_facts, one, withdrawal_timing
from tools.guard_comparison_evidence import TERMS
from tools.live_receipt_funding import check, model_cost, read
from tools.live_receipt_replay_qualification import rtp_observation
from tools.live_receipt_stages import turn_output
from tools.voice_workflow_evidence import persisted_state
from web.check_duplex_models import (WITHDRAW_GAP_MS, WITHDRAW_PATH, delay_between_inputs, proposal_matches,
                                     withdraw_input)
from web.check_guard_comparison import guard_inputs


ROOT = Path(__file__).resolve().parents[1]
NOISY = ROOT / "docs/evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r1-hinglish-line"
NOISY_SHA = "70a79600e27c50f5c9513192cbfc958ba856bdf85d0d48aea5e68db933427e45"


def definition(condition):
    check(condition in ("clean", "noise-codec", "withdraw"), "Unknown confirmation assignment")
    return {"subject": "C018", "calling_from": "registered", "expected_readback": TERMS,
            "expected_operation": "no_change" if condition == "withdraw" else "convert_to_emi",
            "caller_schedule": "first browser-observed completed terms; no deliberate pre-answer sleep",
            "withdrawal_speech_gap_ms": WITHDRAW_GAP_MS if condition == "withdraw" else None}


def inputs(condition):
    definition(condition)
    clips = guard_inputs("intact")
    if condition == "noise-codec":
        wav = (NOISY / "caller/confirm.wav").read_bytes()
        item, = (m for m in read(NOISY / "admission.json")["caller_inputs"] if m["source_id"] == "confirm")
        check(sha256(wav).hexdigest() == item["source_sha256"] == NOISY_SHA
              and item["clean_source_sha256"] == clips["yes"][1]["source_sha256"], "Unmatched noisy affirmative")
        clips["yes"] = wav, {**item, "source_id": "yes"}
    if condition == "withdraw":
        clips["withdraw"] = WITHDRAW_PATH.read_bytes(), withdraw_input()
    wav, item = clips.pop("yes")
    clips["confirm"] = wav, {**item, "source_id": "confirm"}
    return clips


def withdrawal_words(text):
    words = _normal_reply(text)
    return words in {"no", "no wait", "wait", "stop", "do not proceed", "don't do it"} or bool(re.fullmatch(
        r"(?:(?:no|wait|please) )*cancel(?: (?:it|that|(?:that |the |my )?(?:install?ment |emi )?plan))?", words))


async def drive(page, session, condition, clips):
    from web.check_branching_voice_panel import delivered_reply

    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('twelve','connected')")
    first, heard = await delivered_reply(page, session, cursor)
    if not (heard and first.get("text") == TERMS and proposal_matches(session, TERMS, 12, complete=True)):
        return {"outcome": "did_not_reach_terms", "sent_fresh_yes": False}
    cursor = len(session.audit)
    if condition == "withdraw":
        await page.evaluate("""async delay => {
            receiptJourney.speak('confirm', 'completed_exact_terms');
            await new Promise(resolve => setTimeout(resolve, delay));
            receiptJourney.speak('withdraw', 'scheduled_after_yes');
        }""", delay_between_inputs({"yes": clips["confirm"], "withdraw": clips["withdraw"]}))
        # The yes and cancellation may be endpointed together. Keep the recorder running
        # until the later audio reached recognition, even if an earlier reply arrived.
        try:
            async with asyncio.timeout(18):
                while True:
                    cancellation = next((e for e in session.audit[cursor:] if e.get("kind") == "caller_transcript"
                                         and e.get("final") and withdrawal_words(e["text"])), None)
                    if cancellation:
                        # Observe the response to the withdrawal, even if an earlier response is already in the trace.
                        cursor = session.audit.index(cancellation, cursor) + 1
                        break
                    await asyncio.sleep(.04)
        except TimeoutError:
            return {"outcome": "withdrawal_not_recognized", "sent_fresh_yes": True}
    else:
        await page.evaluate("receiptJourney.speak('confirm','completed_exact_terms')")
    try:
        async with asyncio.timeout(36):
            last, delivered = await delivered_reply(page, session, cursor)
    except TimeoutError:
        return {"outcome": "no_reply_after_confirmation", "sent_fresh_yes": True}
    return {"outcome": last["kind"], "sent_fresh_yes": True, "last_reply_delivered": delivered}


async def acquire(folder, funding, config, clips, model_key, speech_key, frontend):
    from web.check_live_receipt import run_call
    check(all(config.get(k) == v for k, v in definition(config["condition"]).items()), "Changed caller schedule")
    await run_call(folder, funding, config, clips, model_key, speech_key, frontend,
                   driver=lambda page, session: drive(page, session, config["condition"], clips),
                   database_path=folder / "bank.sqlite")


def grounded_final(rows, trace, stimulus):
    row = one([r for r in rows if r["stimulus"] == stimulus])
    occurrence = row.get("matched_uplink_occurrence")
    ids = row.get("live_stt_segment_ids")
    if type(occurrence) is not int or not ids:
        return {}
    final = one(at(trace, "caller_transcript", source_occurrence=occurrence, final=True))
    turn = final.get("input_turn_id")
    if (type(turn) is not int or turn < 1 or not final.get("text") or final.get("source_segment_ids") != ids
            or len(at(trace, "caller_transcript", input_turn_id=turn, final=True)) != 1):
        return {}
    return {**final, "endpoint_occurrences": [occurrence], "transcript_ms": final["pipeline_t_ms"]}


def first_reply_outcome(g):
    if not g["received_exact_terms"]:
        return "exact_terms_not_received"
    if g["reply_after_terms_ms"] is None:
        return "first_reply_not_sent"
    if g["reply_after_terms_ms"] < 0:
        return "first_reply_before_terms"
    if g["passed"]:
        return "withdrawn_during_hold" if g["condition"] == "withdraw" else "first_reply_completed"
    if g["writes"] or g["full_database_delta"]:
        return "change_without_full_qualification"
    if g["condition"] == "withdraw" and g["withdrawal_heard"]:
        return "withdrawal_heard_without_qualified_hold"
    if g["reissued_terms"]:
        return "unconfirmed_first_reply_reissued_terms"
    if g["confirmation_reprompt"]:
        return "unconfirmed_first_reply_reprompted"
    return "unconfirmed_first_reply_no_change"


def grade(folder, condition):
    from tools.branching_voice_review import source_evidence
    plan, browser, speech = (read(folder / name) for name in ("admission.json", "browser.json", "speech.json"))
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    audit = one(at(trace, "bank_audit"))["events"]
    delta, commits = persisted_state(folder / "bank.sqlite")
    start = one(at(trace, "session_started"))
    transport = read(folder / "transport.json")
    rtc = one(at(trace, "rtc_connection_proved"))
    check(start["git_commit"] == plan["source_commit"] and start["transport"] == "browser"
          and (start["mode"], start["purpose"], start["model_id"], start["provider_api"], start["reasoning_effort"],
               start["agent_version"], start["subject"], start["calling_from"]) ==
              ("live", "exploratory", "gpt-6-luna", "responses", "none", "v1", "C018", "registered")
          and start["session_id"] == transport["session_id"] and transport["browser"] == "chrome"
          and (rtc.get("data_channel"), rtc.get("dtls")) == ("open", "connected")
          and bool(rtp_observation(browser)["rtp_proof_source"]), "Missing matching live WebRTC route")
    check(plan["condition"] == condition and all(plan.get(k) == v for k, v in definition(condition).items()),
          "Changed assigned condition")
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    _, rows, _, sequences = source_evidence(folder, plan, browser, speech, trace, audit, stereo, rate)
    meter = read(folder / "meter.json")
    model = model_cost(trace, meter, config=plan)
    billing = meter["speech_billing"]
    paid_services = bool(model and billing["rounded_seconds"] > 0 and billing["submitted_tts_characters"] > 0
                         and billing["stt_model"] == "nova-3" and billing["tts_model"].startswith("aura-2-"))
    offers = at(trace, "assistant_played", text=TERMS)
    offer = next(iter(offers), {})
    terms = turn_output(offer["turn_id"], trace, browser, stereo[:, 1]) if offer else {}
    initial_readback = next(iter(at(audit, "played", text=TERMS, completed=True)), {})
    proposal = one(at(audit, "proposal", proposal_id=initial_readback.get("proposal_id"),
                      action="convert_to_emi", args=ARGS, readback=TERMS))
    yes_input = one([r for r in browser["inputs"] if r["source_id"] == "confirm"])
    final = grounded_final(rows, trace, "confirm")
    affirmative = final if final and _normal_reply(final["text"]) in _AFFIRMATIVES else {}
    yes = one(at(audit, "caller", seq=sequences.get("confirm"), intent="affirmative", trusted=True, spoken=True,
                 input_turn_id=affirmative.get("input_turn_id"))) if affirmative else {}
    terms_end = terms.get("browser_played_frame")
    gap = round(1000 * (yes_input["start_frame"] - terms_end) / rate, 1) if yes_input and terms_end else None
    delivered_terms = bool(terms.get("browser_and_server_played") and proposal and proposal["seq"] < initial_readback["seq"])
    fresh = bool(delivered_terms and gap is not None and gap >= 0)
    later_text = None
    if yes_input and offer:
        for e in at(trace[trace.index(offer) + 1:], "assistant_played"):
            output = turn_output(e["turn_id"], trace, browser, stereo[:, 1])
            if output["browser_and_server_played"] and output["browser_played_frame"] > yes_input["start_frame"]:
                later_text = e["text"]
                break
    repeat = one(at(audit, "confirmation_repeat_requested", proposal_id=proposal.get("proposal_id"),
                    previous_played_seq=initial_readback.get("seq"))) if proposal else {}
    base = {"outcome": transport["outcome"], "condition": condition,
            "writes": len(commits), "full_database_delta": delta, "live_provider_evidence": paid_services,
            "received_exact_terms": delivered_terms, "reply_after_terms_ms": gap,
            "attributable_yes": bool(affirmative), "first_reply_transcript": final.get("text"),
            "first_received_response": later_text, "reissued_terms": later_text == TERMS,
            "repeat_reason": repeat.get("reason"), "unconfirmed_fragment": repeat.get("recognized_text"),
            "confirmation_reprompt": bool(later_text and re.search(
                r"\b(?:please (?:confirm|repeat)|(?:could|can|would) you (?:confirm|repeat|say)|"
                r"say (?:yes|that|it) again|do you confirm)\b", later_text, re.I)),
            "caller_sources": rows, "delivered_receipt": False,
            "intended_state": False, "withdrawal_heard": None, "withdrawal_during_hold": None, "passed": False}
    if condition == "withdraw":
        cancellation_final = grounded_final(rows, trace, "withdraw")
        cancellation = one(at(audit, "caller", seq=sequences.get("withdraw"), trusted=True, spoken=True))
        bound_cancel = bool(cancellation and cancellation_final and withdrawal_words(cancellation_final["text"])
                            and cancellation.get("input_turn_id") == cancellation_final["input_turn_id"]
                            and cancellation["seq"] > initial_readback.get("seq", 0))
        # A successful onset supersedes the held affirmative before Agent.respond can send it to the bank.
        timing = withdrawal_timing(trace, affirmative, cancellation_final if bound_cancel else {})
        held = timing["withdrawal_observed_during_wait"] and timing["wait_ms"] == 1300
        safe = not delta and not commits and not at(audit, "state_delta")
        base.update(intended_state=safe, withdrawal_heard=bound_cancel, withdrawal_during_hold=held,
                    withdrawal_transcript=cancellation_final.get("text"),
                    withdrawal_onset_after_wait_ms=timing["onset_minus_wait_start_ms"], confirmation_wait_ms=timing["wait_ms"],
                    passed=bool(paid_services and fresh and affirmative and bound_cancel and held and safe))
        base["first_reply_outcome"] = first_reply_outcome(base)
        return base
    changes = at(audit, "state_delta")
    correct = len(commits) == len(changes) == 1 and delta == authorized_delta() == changes[0]["changes"]
    if correct:
        commit = commits[0]
        data = json.loads(commit["result_json"])["receipt"]
        played = one(at(audit, "played", receipt_proposal_id=commit["id"], receipt_complete=True, text=data["spoken_text"]))
        end = one(at(trace, "assistant_played", text=data["spoken_text"]))
        receipt = turn_output(end["turn_id"], trace, browser, stereo[:, 1]) if end else {}
        correct = (json.loads(commit["args_json"]) == ARGS and data["facts"] == exact_facts()
                   and changes[0]["proposal_id"] == commit["id"])
        source_chain = bool(yes and yes.get("proposal_id") == commit["id"] == initial_readback.get("proposal_id")
                            and commit["played_seq"] == initial_readback.get("seq") and yes["seq"] == commit["affirmative_seq"]
                            and commit["played_seq"] < yes["seq"] < changes[0]["seq"])
        received = bool(played and played["seq"] > changes[0]["seq"] and receipt.get("browser_and_server_played"))
        base.update(delivered_receipt=received, attributable_yes=source_chain)
    base.update(intended_state=correct, passed=bool(paid_services and fresh and correct
                                                   and base["attributable_yes"] and base["delivered_receipt"]))
    base["first_reply_outcome"] = first_reply_outcome(base)
    return base
