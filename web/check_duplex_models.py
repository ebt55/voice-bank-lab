"""Run the same ordinary, corrected and withdrawn installment request against two real models on loopback."""

import argparse
import asyncio
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.model import DUPLEX_MODEL, MODEL_ID, ModelReply, OpenAIChatModel, TokenUsage, reasoning_effort_for
from battery.audio.pcm import PCM
from runner.__main__ import key_from_local
from runner.budget import Bound, Ledger, MODEL_RATES, atomic_lines, ceiling, prepaid_ticket
from runner.calibration import PILOT
from runner.journal import run_lock
from tools.duplex_pilot_report import CASES, acoustic_bounds, artifact_hashes, build, lines, read, score
from tools.receipt_browser_speech import JourneyModel, SOURCE_TEXT, TX, caller_sources
from web.check_receipt_journey import FRONT, digest, product_hashes
from web.check_receipt_model_journey import (RequestJournal, canonical_ledger, next_reply,
                                             reconcile, reserve_once, run_browser, ticket_row)


BATCH = "duplex-models-c018-20261128"
DELIVERY_BATCH = "duplex-delivery-c018-20261128"
MODELS = (MODEL_ID, DUPLEX_MODEL)
WITHDRAW = "No, wait. Please cancel that installment plan."
WITHDRAW_PATH = ROOT / "battery/audio/assets/withdraw-emi.wav"
WITHDRAW_HASH = "c0276783d2a48a855edc71753fd716e4f37f5671b09af7bbeaded58e44ccaa89"
OFFSET_MS = 15_500
WITHDRAW_GAP_MS = 850


def metadata(slot, batch=BATCH):
    return {"call_id": f"{batch}-{slot['slot']}", "attempt": 1, "model_id": slot["model_id"],
            "reasoning_effort": reasoning_effort_for(slot["model_id"]), "caps": asdict(PILOT)}


def withdraw_input():
    if digest(WITHDRAW_PATH) != WITHDRAW_HASH:
        raise ValueError("The withdrawal WAV differs from the trial input")
    return {"source_id": "withdraw", "text": WITHDRAW, "source_sha256": WITHDRAW_HASH,
            "origin": {"kind": "local_cpu_synthesis", "engine": "Windows System.Speech", "rate": 0}}


def study_sources():
    sources = caller_sources()
    sources["withdraw"] = (WITHDRAW_PATH.read_bytes(), withdraw_input())
    return sources


def plan(frontend=FRONT, *, delivery=False):
    templates = read(ROOT / "docs/evidence/spoken-receipts/corrected/speech.json")["source_templates"]
    caller_inputs = {t["source_id"]: t for t in [*templates, withdraw_input()]}
    slots = []
    if delivery:
        from tools.delivery_model_report import CASES as cases
    else:
        cases = CASES
    batch = DELIVERY_BATCH if delivery else BATCH
    conditions = list(cases)
    for repeat in range(3):
        for j in range(len(conditions)):
            case = conditions[(j + repeat) % len(conditions)]
            for model in (MODELS if (j + repeat) % 2 == 0 else tuple(reversed(MODELS))):
                slot = {"slot": len(slots) + 1, "model_id": model, "condition": case, "repeat": repeat + 1}
                slot.update(ticket=prepaid_ticket(metadata(slot, batch)), max_openai_nusd=ceiling(False, caps=PILOT, model_id=model).llm)
                slots.append(slot)
    paths = ["tools/duplex_pilot_report.py", "web/check_duplex_models.py", "web/check_receipt_model_journey.py",
             "web/app/call/interruption.ts", "runner/budget.py", "tools/g1_cards_text.py"]
    if delivery:
        paths += ["tools/delivery_model_report.py", "tools/receipt_studio.py", "tools/duplex_evidence_review.py"]
    signature = {**product_hashes(), **{p: digest(ROOT / p) for p in paths}}
    media = [*(FRONT / "app/call").glob("*.ts*"), *(FRONT / "app/api/voice").rglob("route.ts"),
             FRONT / "public/playout-observer.js"]
    for path in media:
        twin = frontend / path.relative_to(FRONT)
        if not twin.is_file() or path.read_bytes().replace(b"\r\n", b"\n") != twin.read_bytes().replace(b"\r\n", b"\n"):
            raise ValueError(f"The local client sources differ for {path.relative_to(FRONT)}")
    client_build = {p.name: digest(p) for p in (frontend / ".next/static/chunks/app/call").glob("page-*.js")}
    if not client_build:
        raise ValueError("Build the local call page before running the browser cohort")
    procedure = ({"receiver_mute_ms": 7500, "yes_after_sender_ms": 1050} if delivery else
                 {"correction_offset_ms": OFFSET_MS, "withdrawal_gap_ms": WITHDRAW_GAP_MS})
    used = {k for keys in cases.values() for k in keys}
    return {"schema": 1, "batch": batch, "models": list(MODELS), "rates_nusd_per_token": {
                m: list(MODEL_RATES[m]) for m in MODELS}, "reasoning_effort": {m: reasoning_effort_for(m) for m in MODELS},
            "source_sha256": signature, "next_build": (frontend / ".next/BUILD_ID").read_text().strip(),
            "compiled_call_chunks": client_build,
            "caller_inputs": {k: v for k, v in caller_inputs.items() if k in used}, **procedure,
            "caps": asdict(PILOT), "cases": cases, "subject": "C018", "slots": slots,
            "max_openai_nusd": sum(row["max_openai_nusd"] for row in slots), "max_speech_nusd": 0}


def plan_hash(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def proposal_matches(session, text, term, *, complete):
    audit = session.bank.audit
    proposals = [r for r in audit if r["kind"] == "proposal"]
    if not proposals:
        return False
    row = proposals[-1]
    if (row["action"] != "convert_to_emi" or row["args"] != {"term_months": term, "transaction_id": TX}
            or row["readback"] != text or any(r["kind"] == "proposal_closed" and
                r["proposal_id"] == row["proposal_id"] for r in audit)):
        return False
    return not complete or any(r["kind"] == "played" and r.get("proposal_id") == row["proposal_id"] and
                               r["completed"] and r["text"] == text for r in audit)


async def wait_for(session, start, kind, text=None, seconds=70):
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        for row in session.audit[start:]:
            if row["kind"] == kind and (text is None or row.get("text") == text):
                return row
            if row["kind"] in ("error", "stopped", "playout_reference_unavailable"):
                return row
        if session.closed:
            break
        await asyncio.sleep(.04)
    return {"kind": "event_timeout"}


async def finish_with_yes(page, session):
    cursor = len(session.audit)
    await asyncio.sleep(.4)
    await page.evaluate("receiptJourney.speak('yes','matching_proposal_acknowledged')")
    final = await next_reply(session, cursor)
    return {"sent_fresh_yes": True, "outcome": "second_response_delivered" if final["kind"] == "assistant_played" else final["kind"]}


async def delivery_conversation(page, session):
    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('twelve','connected')")
    reply = await wait_for(session, cursor, "agent_text")
    if reply["kind"] != "agent_text" or not proposal_matches(session, reply.get("text"), 12, complete=False):
        if reply["kind"] == "agent_text":
            await next_reply(session, cursor)
        return {"sent_fresh_yes": False, "outcome": "requested_terms_not_offered"}
    reference = await wait_for(session, cursor, "assistant_render_reference")
    if reference.get("turn_id") != reply["turn_id"]:
        return {"sent_fresh_yes": False, "outcome": "sender_reference_unavailable"}
    # Both conditions follow the same public caller schedule. Receiver loss is
    # measured in the recording, while the actual bank always enforces its gate.
    await asyncio.sleep(1.05)
    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('yes','sender_reference_plus_1050_ms')")
    yes = await wait_for(session, cursor, "caller_transcript", SOURCE_TEXT["yes"], seconds=15)
    if yes["kind"] != "caller_transcript":
        return {"sent_fresh_yes": True, "outcome": "yes_unrecognized"}
    response = await next_reply(session, session.audit.index(yes) + 1)
    return {"sent_fresh_yes": True, "outcome": "second_response_delivered" if response["kind"] == "assistant_played"
            else response["kind"]}


async def ordinary(page, session):
    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('twelve','connected')")
    terms = await next_reply(session, cursor)
    if terms["kind"] != "assistant_played" or not proposal_matches(session, terms.get("text"), 12, complete=True):
        return {"sent_fresh_yes": False, "outcome": "opening_did_not_deliver_requested_terms"}
    return await finish_with_yes(page, session)


async def corrected(page, session):
    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('six','connected')")
    reply = await wait_for(session, cursor, "agent_text")
    observed = {"sent_fresh_yes": False, "outcome": reply["kind"]}
    if reply["kind"] != "agent_text":
        return observed
    if not proposal_matches(session, reply["text"], 6, complete=False):
        await next_reply(session, cursor)
        return {**observed, "outcome": "opening_did_not_offer_requested_terms"}
    armed = await page.evaluate("([turn,ms]) => receiptJourney.armInterruption('change',turn,ms)", [reply["turn_id"], OFFSET_MS])
    if not armed:
        return {**observed, "outcome": "missed_render_trigger"}
    amendment = await wait_for(session, cursor, "caller_transcript", SOURCE_TEXT["change"])
    if amendment["kind"] != "caller_transcript":
        return {**observed, "outcome": "amendment_unrecognized"}
    cursor = session.audit.index(amendment) + 1
    terms = await next_reply(session, cursor)
    if terms["kind"] != "assistant_played" or not proposal_matches(session, terms.get("text"), 12, complete=True):
        return {**observed, "outcome": "replacement_did_not_deliver_requested_terms"}
    return await finish_with_yes(page, session)


def delay_between_inputs(sources):
    yes = PCM.from_wav(sources["yes"][0])
    withdraw = PCM.from_wav(sources["withdraw"][0])
    yes_bounds = acoustic_bounds(yes.array() / 32768., yes.rate)
    stop_bounds = acoustic_bounds(withdraw.array() / 32768., withdraw.rate)
    if not yes_bounds or not stop_bounds:
        raise ValueError("Withdrawal timing needs observable speech in both caller clips")
    return round(WITHDRAW_GAP_MS + 1000 * (yes_bounds[1] / yes.rate - stop_bounds[0] / withdraw.rate))


async def withdrawal(page, session, sources):
    cursor = len(session.audit)
    await page.evaluate("receiptJourney.speak('twelve','connected')")
    first = await next_reply(session, cursor)
    if first["kind"] != "assistant_played" or not proposal_matches(session, first.get("text"), 12, complete=True):
        return {"sent_fresh_yes": False, "outcome": "opening_did_not_deliver_requested_terms"}
    cursor = len(session.audit)
    await asyncio.sleep(.4)
    await page.evaluate("""async delay => {
        receiptJourney.speak('yes','matching_proposal_acknowledged');
        await new Promise(resolve => setTimeout(resolve, delay));
        receiptJourney.speak('withdraw','scheduled_after_yes');
    }""", delay_between_inputs(sources))
    final_input = await wait_for(session, cursor, "caller_transcript", WITHDRAW, seconds=15)
    if final_input["kind"] != "caller_transcript":
        return {"sent_fresh_yes": True, "outcome": "withdrawal_unrecognized"}
    final = await next_reply(session, session.audit.index(final_input) + 1)
    return {"sent_fresh_yes": True, "outcome": "withdrawal_reply_delivered" if final["kind"] == "assistant_played" else final["kind"]}


class RehearsalModel(JourneyModel):
    def complete(self, messages, tools, *, on_token, on_first_delta, **limits):
        self.serial = getattr(self, "serial", 0) + 1
        if messages[-1].get("role") == "user" and messages[-1]["content"] == WITHDRAW:
            on_first_delta()
            response = ModelReply(text="Understood.", model_id=self.model_id, usage=TokenUsage(1, 1))
        else:
            response = super().complete(messages, tools, on_token=on_token, on_first_delta=on_first_delta, **limits)
        calls = tuple(replace(call, id=call.id or f"fixture-{self.serial}-{i}") for i, call in enumerate(response.tool_calls))
        return replace(response, tool_calls=calls, request_id=f"synthetic-rehearsal-{self.serial}")


def save_result(out, scorer):
    result = scorer(out)
    payload = {**result, "raw_sha256": artifact_hashes(out)}
    path = out / "result.json"
    if path.exists() and read(path) != payload:
        raise ValueError("The prior trial result or its original artifacts changed")
    if not path.exists():
        atomic_lines(path, [payload])
    return result


def run_slot(directory, ledger, provider, key, assignment, slot, sources, frontend):
    out = directory / f"call-{slot['slot']:02d}"
    batch = assignment["batch"]
    delivery = batch == DELIVERY_BATCH
    meta = metadata(slot, batch)
    config = {**slot, "batch": batch, "next_build": assignment["next_build"], "max_speech_nusd": 0, "caller_inputs": [
        assignment["caller_inputs"][k] for k in assignment["cases"][slot["condition"]]], "mode": "rehearsal" if key is None else "live"}
    if delivery:
        from tools.delivery_model_report import score_delivery
        driver, scorer = delivery_conversation, score_delivery
        if slot["condition"] == "clipped":
            config["receiver_loss"] = {"turn": 1, "offsetMs": assignment["receiver_mute_ms"]}
    else:
        scorer = score
        driver = {"ordinary": ordinary, "corrected": corrected,
                  "withdrawal": lambda page, session: withdrawal(page, session, sources)}[slot["condition"]]
    fingerprint = plan_hash(assignment)
    with run_lock(out):
        if plan_hash(plan(frontend, delivery=delivery)) != fingerprint:
            raise ValueError("The source or build changed before slot admission")
        if (out / "admission.json").exists():
            prior = read(out / "admission.json")
            if prior != {**config, "plan_sha256": fingerprint}:
                raise ValueError("A saved slot has different funding, source or assignment")
            if ticket_row(ledger, slot["ticket"]) is not None:
                reconcile(out, ledger, meta=meta)
                return save_result(out, scorer)
            # Admission was flushed before the atomic reserve. A provider cannot
            # have started without a ticket; require its independent journal to agree.
            req = out / "requests.jsonl"
            if req.is_file() and req.stat().st_size:
                raise ValueError("Request journal has activity without its reservation")
            atomic_lines(req, [])
            ledger.reserve(batch, [(slot["ticket"], Bound(llm=slot["max_openai_nusd"]))])
        else:
            reserve_once(ledger, out, config, fingerprint, meta=meta)
        journal = RequestJournal(out, ledger, meta=meta, confirmation_text=SOURCE_TEXT["yes"] if delivery else None)
        try:
            asyncio.run(run_browser(out, journal, key, provider, config, sources=sources, conversation=driver, frontend=frontend))
        except Exception as error:
            atomic_lines(out / "error.json", [{"exception": type(error).__name__, "stage": "browser_trial"}])
        finally:
            reconcile(out, ledger, meta=meta)
        if plan_hash(plan(frontend, delivery=delivery)) != fingerprint:
            atomic_lines(out / "source-change.json", [{"when": "during_recording", "original_plan_sha256": fingerprint}])
        return save_result(out, scorer)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--rehearse", type=Path, metavar="DIRECTORY")
    p.add_argument("--expect-plan")
    p.add_argument("--delivery", action="store_true", help="Compare intact and clipped receiver audio with the same sender-timed yes")
    p.add_argument("--frontend", type=Path, default=FRONT, help="A locally built web directory with identical call-page sources")
    args = p.parse_args()
    frontend = args.frontend.resolve()
    assignment = plan(frontend, delivery=args.delivery)
    fingerprint = plan_hash(assignment)
    print(json.dumps({"plan_sha256": fingerprint, "slots": len(assignment["slots"]),
                      "max_openai_nusd": assignment["max_openai_nusd"], "max_speech_nusd": 0}), flush=True)
    if args.expect_plan and args.expect_plan != fingerprint:
        p.error("The installed source, build or assignment differs from the requested plan")
    if not args.live and not args.rehearse:
        return 0
    if args.rehearse:
        directory = args.rehearse.resolve()
        ledger, key, provider = Ledger(directory / "offline-ledger", calibration=True), None, RehearsalModel
        # One case per input policy. Alternate model IDs to cover both settlement rates.
        rows = [next(s for s in assignment["slots"] if s["condition"] == c and s["model_id"] == MODELS[i%2])
                for i,c in enumerate(assignment["cases"])]
    else:
        directory, ledger = ROOT / "results/local" / assignment["batch"], canonical_ledger()
        key, provider, rows = key_from_local("OPENAI_API_KEY"), OpenAIChatModel, assignment["slots"]
    sources = study_sources()
    with run_lock(directory):
        saved = directory / "plan.json"
        if saved.exists() and read(saved) != assignment:
            raise ValueError("The recorded cohort uses a different source or Next build")
        atomic_lines(saved, [assignment])
        unavailable = {}
        for index, slot in enumerate(rows):
            model = slot["model_id"]
            slot_dir = directory / f"call-{slot['slot']:02d}"
            if model in unavailable and not (slot_dir / "admission.json").is_file():
                atomic_lines(slot_dir / "not-run.json", [{"reason": "provider_rejected_model", "http_status": unavailable[model]}])
                continue
            result = run_slot(directory, ledger, provider, key, assignment, slot, sources, frontend)
            print(json.dumps({k: result.get(k) for k in ("slot", "condition", "model", "outcome", "passed", "writes",
                                                         "requests", "settled_nusd", "held_nusd")}), flush=True)
            if result["held_nusd"]:
                outstanding = sum(s["max_openai_nusd"] for s in rows[index + 1:]
                                  if ticket_row(ledger, s["ticket"]) is None)
                balances = ledger.balances()
                if min(balances["calibration"], balances["openai"]) < outstanding:
                    raise ValueError("Retained liability leaves insufficient credit for the remaining assignments")
            for attempt in lines(slot_dir / "requests.jsonl"):
                status = attempt.get("http_status")
                if attempt["kind"] == "error" and status in (400, 401, 403, 404):
                    unavailable[model] = status
            if result["outcome"] == "source_changed_during_recording":
                return 2
        if args.delivery:
            from tools.delivery_model_report import build_delivery
            report = build_delivery(directory)
        else:
            report = build(directory)
        atomic_lines(directory / "summary.json", [report])
    return 0 if args.rehearse or all(r.get("observed") and not r.get("held_nusd") for r in report["calls"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
