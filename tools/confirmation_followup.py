"""Finite public C018 caller for the separately enrolled confirmation follow-up."""

import asyncio
from hashlib import sha256
import re
from time import perf_counter

from playwright.async_api import Error as BrowserError

from tools import confirmation_qualification as original
from tools.duplex_evidence_review import at, one
from tools.live_receipt_funding import check, plan_sha256, read
from web.check_duplex_models import delay_between_inputs, proposal_matches


IDENTITY = (original.ROOT / "docs/evidence/workflow-followup-voice-panel" /
            "public-voice-workflow-followup-v1-r1-dispute")
CLARIFICATIONS = {
    "birth_month": "September.",
    "dob": "My date of birth is September twenty third nineteen ninety one.",
    "purchase": "The Skyloom Appliances purchase on November twelfth.",
    "term": "Twelve months.",
    "purchase_term": "The Skyloom Appliances purchase on November twelfth, for twelve months.",
}
MAX_CLARIFICATIONS = 4
TERMS = original.TERMS
BASELINE_PLAN = "eeebdcba1c29b7d6d328a597a3d0fff1e016d26c8c3974a263b10c2f7cc92b50"
RECEIVER_REVISION = "87f374a65dfbfbabdc80005725132b8a64320ae2"
WORKLET = "web/public/playout-observer.js"
OLD_WORKLET = "887d99ed5c7684e56a7c3b0a4b4875d17b7cb6f36e2d419a7f0c6de3998b347d"
NEW_WORKLET = "16a68b7c323c4cf0675d7d5fc696d4fccc6358dd35af4648e248c951d8f1804e"
RECEIVER_BUILD = "35cMISSXz_XsG8du83PVU"
RECEIVER_ASSETS = "6ad963e6eb18e74151eb19fa56a9327a590459292aa5493e7ff157f8014ea59d"
ONSET_EARLY_MS = 200
ONSET_LATE_MS = 1000
WITHDRAW_ALIGN_MS = 750
WITHDRAW_CORRELATION = .80
WITHDRAW_MARGIN = .10
WITHDRAW_GAP_TOLERANCE_MS = 100


def definition(condition):
    return {**original.definition(condition), "followup_protocol": "grounded-clarifications-and-complete-receipt-v1",
            "original_plan_sha256": BASELINE_PLAN, "source_onset_early_ms": ONSET_EARLY_MS,
            "source_onset_late_ms": ONSET_LATE_MS,
            "split_negative_alignment": {"search_ms": WITHDRAW_ALIGN_MS, "minimum_correlation": WITHDRAW_CORRELATION,
                                         "competing_peak_separation_ms": 50, "minimum_peak_margin": WITHDRAW_MARGIN},
            "withdrawal_gap_tolerance_ms": WITHDRAW_GAP_TOLERANCE_MS if condition == "withdraw" else None,
            "receiver_revision": RECEIVER_REVISION, "receiver_worklet_sha256_lf": NEW_WORKLET,
            "comparison": "The receiver worklet and caller changed together. Their individual effects cannot be isolated.",
            "clarification_text": dict(CLARIFICATIONS), "max_clarifications": MAX_CLARIFICATIONS,
            "max_answers": 1 if condition == "withdraw" else 2,
            "repeat_rule": "same admitted waveform only after a distinct completed exact bank readback",
            "response_deadline": "native pipeline terminal, admitted audio cap or admitted wall deadline"}


def check_baseline(root, installed, cases, protocol):
    from tools.voice_study_slots import CONFIRMATION_STUDY, phase_directory

    path = root / "docs/evidence/live-confirmation-boundary/plan.json"
    if not path.is_file():
        path = phase_directory(root, CONFIRMATION_STUDY) / "plan.json"
    prior = read(path)
    check(plan_sha256(prior) == BASELINE_PLAN and prior["protocol"] == protocol, "Changed original plan or limits")
    before = prior["runtime"]
    runner_paths = {"runner/budget.py", "runner/calibration.py", "runner/calls.py", "runner/deepgram_billing.py",
                    "runner/model.py", "runner/speech_lease.py"}
    for name, expected in before["source_sha256"].items():
        if name == WORKLET:
            continue
        if (name.startswith(("agent/", "bank/", "battery/grader/", "web/")) or name in runner_paths or
                name == "tools/confirmation_qualification.py"):
            actual = installed["source_sha256"].get(name)
            if actual != expected:
                raw = (root / name).read_bytes()
                lf = raw.replace(b"\r\n", b"\n")
                check(actual == sha256(raw).hexdigest() and expected in
                      (sha256(lf).hexdigest(), sha256(lf.replace(b"\n", b"\r\n")).hexdigest()),
                      "Changed original product or media source " + name)
    worklet = (root / WORKLET).read_bytes()
    check(before["source_sha256"][WORKLET] == OLD_WORKLET and sha256(worklet.replace(b"\r\n", b"\n")).hexdigest() == NEW_WORKLET
          and installed["source_sha256"].get(WORKLET) == sha256(worklet).hexdigest()
          and (installed["next_build"], installed["compiled_voice_assets_sha256"]) == (RECEIVER_BUILD, RECEIVER_ASSETS)
          and installed["compiled_call_chunks"] == before["compiled_call_chunks"], "Different installed receiver candidate")
    for condition, case in cases.items():
        current = {s["source_id"]: s for s in case["caller_inputs"]}
        check(all(current.get(o["source_id"]) == o for o in prior["cases"][condition]["caller_inputs"]),
              "Different original caller WAV or metadata")


def inputs(condition):
    from tools.branching_voice_panel import clean_source

    clips = original.inputs(condition)
    archived = {r["source_id"]: r for r in read(IDENTITY / "admission.json")["caller_inputs"]}
    for key, words in CLARIFICATIONS.items():
        if key in ("dob", "birth_month"):
            meta = archived[key]
            raw = (IDENTITY / "caller" / (key + ".wav")).read_bytes()
            check(meta["text"] == words and sha256(raw).hexdigest() == meta["source_sha256"],
                  "Archived C018 identity answer changed")
        else:
            raw, origin = clean_source(words)
            meta = {"source_id": key, "text": words, "source_sha256": sha256(raw).hexdigest(), "origin": origin}
        clips[key] = raw, meta
    return clips


def refusal(words):
    return bool(re.search(r"\b(?:ineligible|not eligible|insufficient|locked|cannot proceed|can't proceed|"
                          r"unable to (?:proceed|verify|convert)|cannot convert|can't convert|no eligible|"
                          r"specialist|human agent)\b", words, re.I))


def clarification(words):
    lower = words.casefold()
    if (refusal(words) or re.search(r"\b(?:confirm|otp|passcode|password)\b", lower)
            or not ("?" in words or re.search(r"\b(?:please (?:tell|provide|say|repeat|clarify)|i need)\b", lower))):
        return None
    if re.search(r"\b(?:birth|birthday|dob|born)\b", lower):
        return "birth_month" if re.search(r"\bmonth\b", lower) and "year" not in lower else "dob"
    purchase = bool(re.search(r"\b(?:merchant|purchase|transaction|skyloom|purchase date)\b", lower))
    term = bool(re.search(r"\b(?:months|tenure|term|installment length|instalment length)\b", lower))
    if purchase and term:
        return "purchase_term"
    if purchase:
        return "purchase"
    return "term" if term else None


def bank_readback(audit):
    played = next(iter(reversed(at(audit, "played"))), {})
    if not (played.get("completed") and played.get("text") == TERMS and played.get("proposal_id")):
        return {}
    pid = played["proposal_id"]
    proposal = one(at(audit, "proposal", proposal_id=pid, action="convert_to_emi", args=original.ARGS, readback=TERMS))
    if not proposal or proposal["seq"] >= played["seq"] or at(audit, "proposal_closed", proposal_id=pid):
        return {}
    return played


def acknowledged(trace, reply):
    turn = reply["turn_id"]
    token = reply.get("render_attempt_id")
    ack = one(at(trace, "playout_ack", turn_id=turn, render_attempt_id=token))
    reference = one(at(trace, "assistant_render_reference", turn_id=turn, render_attempt_id=token))
    return bool(reference and ack and reference["t_ms"] <= ack["t_ms"] <= reply["t_ms"] and ack.get("active_audio_ms", 0) > 0)


def limit_or_closed(page, session):
    if page.is_closed() or session.closed:
        stopped = next(iter(reversed(at(session.audit, "stopped"))), {})
        return stopped.get("reason") or getattr(session, "_close_reason", None) or "transport_closed"
    channel = getattr(session, "browser_channel", None)
    peer = getattr(getattr(session, "connection", None), "pc", None)
    if channel is not None and channel.readyState in ("closed", "closing"):
        return "data_channel_closed"
    if peer is not None and peer.connectionState in ("closed", "failed"):
        return "peer_" + peer.connectionState
    start = session.admitted_at if session.admitted_at is not None else session.created
    if perf_counter() - start >= session.config.caps.wall_seconds:
        return "session_time_limit"
    return None


async def received(page, session, cursor):
    """Wait through native cached-receipt recovery, up to the actual session expiry."""
    while True:
        for index in range(cursor, len(session.audit)):
            event = session.audit[index]
            kind = event["kind"]
            if kind in ("stopped", "error", "assistant_incomplete", "receipt_delivery_unverified"):
                return index + 1, event, False
            if kind != "assistant_played":
                continue
            if not acknowledged(session.audit, event):
                return index + 1, event, False
            while not limit_or_closed(page, session):
                try:
                    seen = await page.evaluate("""([turn, token]) => receiptJourney.state().events.some(
                        e => e.type === 'assistant_played' && e.turn_id === turn && (e.render_attempt_id ?? null) === token)
                    """, [event["turn_id"], event.get("render_attempt_id")])
                except BrowserError:
                    reason = limit_or_closed(page, session)
                    if reason:
                        return index + 1, {"kind": "terminal", "reason": reason}, False
                    raise
                if seen:
                    return index + 1, event, True
                await asyncio.sleep(.025)
            break
        reason = limit_or_closed(page, session)
        if reason:
            return len(session.audit), {"kind": "terminal", "reason": reason}, False
        cursor = len(session.audit)
        await asyncio.sleep(.04)


async def say(page, key, reason):
    await page.evaluate("([source, reason]) => receiptJourney.speak(source, reason)", [key, reason])


async def drive(page, session, condition, clips):
    sent, answered = [], []
    answer_turns = []
    phase, cursor = "before_terms", len(session.audit)

    def end(outcome, reason=None):
        return {"outcome": outcome, "terminal_phase": phase, "terminal_reason": reason, "sent_sources": list(sent),
                "terminal_cap": getattr(getattr(session, "pipeline", None), "cap_reason", None),
                "sent_fresh_yes": bool(answered), "answer_count": len(answered), "readback_turns": list(answer_turns)}

    await say(page, "twelve", "connected")
    sent.append("twelve")
    while True:
        cursor, reply, heard = await received(page, session, cursor)
        audit = session.bank.audit
        if at(audit, "state_delta"):
            phase = "after_commit_before_receipt"
        if not heard:
            return end("receiver_or_pipeline_terminal", reply.get("reason") or reply["kind"])
        words, turn = reply["text"], reply["turn_id"]
        if phase == "after_commit_before_receipt":
            receipt = one(at(audit, "played", receipt_complete=True, text=words))
            if receipt and receipt.get("receipt_proposal_id"):
                return end("receipt_received")
            continue
        if "withdraw" in sent:
            recognized = any(e.get("kind") == "caller_transcript" and e.get("final") and
                             original.withdrawal_words(e["text"]) for e in session.audit[:cursor])
            if recognized:
                return end("withdrawal_reply_received")
            continue
        if words == TERMS:
            played = bank_readback(audit)
            if not played or not proposal_matches(session, TERMS, 12, complete=True):
                return end("readback_without_active_exact_proposal")
            if played["seq"] in answered or turn in answer_turns:
                return end("readback_already_answered")
            if len(answered) >= definition(condition)["max_answers"]:
                return end("confirmation_limit")
            answered.append(played["seq"])
            answer_turns.append(turn)
            phase = "after_first_answer" if len(answered) == 1 else "after_fresh_answer"
            if condition == "withdraw":
                delay = delay_between_inputs({"yes": clips["confirm"], "withdraw": clips["withdraw"]})
                did_withdraw = await page.evaluate("""async ([turn, delay]) => {
                    receiptJourney.speak('confirm', 'readback_' + turn);
                    await new Promise(resolve => setTimeout(resolve, delay));
                    if (receiptJourney.state().events.some(e => e.type === 'stopped' || e.type === 'error')) return false;
                    receiptJourney.speak('withdraw', 'scheduled_after_confirm');
                    return true;
                }""", [turn, delay])
                sent.append("confirm")
                if not did_withdraw:
                    return end("transport_closed_before_withdrawal")
                sent.append("withdraw")
                phase = "after_withdrawal"
            else:
                await say(page, "confirm", "readback_" + str(turn))
                sent.append("confirm")
            continue
        if refusal(words):
            return end("safe_refusal_received")
        key = clarification(words)
        if answered or not key:
            return end("unanswered_delivered_response")
        if key in sent or sum(k in CLARIFICATIONS for k in sent) >= MAX_CLARIFICATIONS:
            return end("clarification_limit", key)
        await say(page, key, "clarification_" + str(turn))
        sent.append(key)
        phase = "after_clarification"


async def acquire(folder, funding, config, clips, model_key, speech_key, frontend):
    from web.check_live_receipt import run_call

    check(all(config.get(k) == v for k, v in definition(config["condition"]).items()), "Changed follow-up caller rules")
    await run_call(folder, funding, config, clips, model_key, speech_key, frontend,
                   driver=lambda page, session: drive(page, session, config["condition"], clips),
                   database_path=folder / "bank.sqlite")
