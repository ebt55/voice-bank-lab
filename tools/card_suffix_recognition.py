"""Recognize each new Aura recording independently, in a separate prepaid request window."""
import argparse
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import re
import sqlite3
from time import sleep
from uuid import uuid4

from agent.voice.core import INPUT_RATE
from agent.voice.providers import DEEPGRAM_REGION, STT_MODEL
from agent.voice.source_probe import close_probe
from battery.audio.pcm import PCM, resample
from runner import deepgram_billing as management
from runner.budget import Bound, atomic_lines, dollars, speech_cost_nusd
from runner.journal import run_lock
from runner.speech_lease import check_ticket, project_lock
from runner.waves import balance_amount
from tools.browser_aura_funding import _context, _speech_key
from tools.card_suffix_audio import TRACE_SHA256, UTTERANCES


def inputs(directory):
    plan = json.loads((directory / "plan.json").read_bytes())
    if plan["source_trace_sha256"] != TRACE_SHA256 or plan["texts"] != UTTERANCES:
        raise ValueError("Expected the fixed three-utterance Aura capture plan")
    rows = [json.loads(line) for line in (directory / "capture.jsonl").read_bytes().splitlines()]
    if [r["case"] for r in rows] != list(UTTERANCES):
        raise ValueError("Expected all three captures in their original order")
    cases = []
    for row in rows:
        name = row["case"]
        if row["wav"] != name + ".wav" or row["input_text"] != UTTERANCES[name]:
            raise ValueError("Unexpected capture identity")
        data = (directory / row["wav"]).read_bytes()
        if sha256(data).hexdigest() != row["wav_sha256"]:
            raise ValueError("Captured WAV digest changed")
        pcm = resample(PCM.from_wav(data), INPUT_RATE)
        seconds = ceil(pcm.samples / INPUT_RATE)
        if not 0 < seconds <= 24:
            raise ValueError("Speech exceeds its 24-second per-file bound")
        cases.append((name, row["wav_sha256"], pcm, Bound(deepgram=speech_cost_nusd(seconds, 0, margin=True))))
    return cases


def recognize(client, data):
    response = client.listen.v1.media.transcribe_file(
        request=data, model=STT_MODEL, language="multi", smart_format=False, punctuate=False,
        numerals=False, request_options={"max_retries": 0, "timeout": 60,
                                        "additional_headers": {"Content-Type": "audio/wav"}})
    metadata = response.metadata
    alternative = response.results.channels[0].alternatives[0]
    return {"stt_request_ids": [metadata.request_id], "model_info": metadata.model_info,
            "provider_audio_sha256": metadata.sha256, "duration": metadata.duration,
            "transcript": alternative.transcript,
            "words": [dict(word=word.word, start=word.start, end=word.end, confidence=word.confidence)
                      for word in alternative.words]}


def ticket_state(ledger, batch, ticket, bound, *, check_window=False):
    with closing(sqlite3.connect(ledger.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if check_window:
            check_ticket(db, ticket)
        row = db.execute("SELECT batch,reserved_llm,reserved_dg,reserved_tts,state,dg FROM spend WHERE ticket=?",
                         (ticket,)).fetchone()
    if row and row[:4] != ("calibration/" + batch, 0, bound.deepgram, 0):
        raise ValueError("The prepaid STT ticket differs from the diagnostic bound")
    return row[4:] if row else None


def recover_case(root, ledger, batch, ticket, bound, out, receipt, fingerprint, samples):
    """Reconcile the existing request against a prior settled reading; never upload media."""
    if (receipt.get("state") != "completed" or receipt.get("ticket") != ticket or
            receipt.get("submitted_wav_sha256") != fingerprint or receipt["meter"].get("uncertain") or
            receipt["result"].get("provider_audio_sha256") != fingerprint or
            receipt["result"].get("stt_connection_samples") != [samples]):
        raise ValueError("A request may already have been sent; its held ticket requires reconciliation")
    capture = out.parent.parent
    names = list(UTTERANCES)
    index = names.index(out.name)
    if index:
        previous = json.loads((out.parent / names[index - 1] / "billing.jsonl").read_bytes())
        if not previous.get("settled_nusd"):
            raise ValueError("No previous matched recognition closure")
        anchor = previous["closing"]
    else:
        tts = json.loads((capture / "funding/billing.json").read_bytes())
        if tts.get("status") != "matched" or not tts.get("charges_settled"):
            raise ValueError("The preceding TTS window is unsettled")
        anchor = json.loads((capture / "funding" / (tts["observation"] + "-closing.json")).read_bytes())
    original = json.loads((out / "opening.jsonl").read_bytes())
    with project_lock(ledger, exclusive=True):
        if ticket_state(ledger, batch, ticket, bound, check_window=True) != ("reserved", bound.deepgram):
            raise ValueError("Recovery requires the original outstanding ticket")
        closing_read = management.observe_balance(root)
        usage = management.observe_usage(root, anchor["utc"], closing_read["utc"], include_request_meters=True)
        report = {"opening": anchor, "dispatch_opening": original, "closing": closing_read,
                  "end_utc": closing_read["utc"], "usage": usage, "ticket": ticket}
        atomic_lines(out / "recovery-observation.json", [report])
        project = anchor["project_fingerprint"]
        rid, = receipt["result"]["stt_request_ids"]
        request_hash = sha256(rid.encode()).hexdigest()
        meters = usage.get("request_meters", [])
        drop = balance_amount(anchor)[0] - balance_amount(closing_read)[0]
        if not (project == original["project_fingerprint"] == closing_read["project_fingerprint"] == usage["project_fingerprint"]
                and balance_amount(anchor) == balance_amount(original)
                and management._time(anchor["utc"]) <= management._time(original["utc"]) < management._time(closing_read["utc"])
                and usage["start_utc"] == anchor["utc"] and usage["end_utc"] == closing_read["utc"]
                and usage.get("status") == "complete" and not usage.get("missing_fields") and not usage.get("unexpected_endpoints")
                and usage["requests_by_endpoint"] == {"listen": 1} and usage["requests"] == 1
                and usage.get("tts_characters") == 0 and len(meters) == 1
                and meters[0]["endpoint"] == "listen" and meters[0]["fingerprint"] == request_hash
                and usage["request_set_sha256"] == sha256(request_hash.encode()).hexdigest()
                and abs(Decimal(meters[0]["processed_seconds"]) - Decimal(samples)/INPUT_RATE) <= Decimal(".02")
                and Decimal(meters[0]["provider_cost_usd"]) == Decimal(usage["provider_cost_usd"]) > 0
                and 0 < drop <= bound.deepgram
                and abs(drop-dollars(usage["provider_cost_usd"])) <= dollars("0.00001")):
            raise ValueError("No unique matching posted ASR debit in the anchored window; reservation retained")
        path = out / "billing.jsonl"
        if path.exists() and not (out / "initial-window.json").exists():
            atomic_lines(out / "initial-window.json", [json.loads(path.read_bytes())])
        atomic_lines(out / "recovery-decision.json", [{**report, "settled_nusd": drop}])
        ledger.settle(ticket, Bound(deepgram=drop))
        ledger.export()
        atomic_lines(path, [{**report, "settled_nusd": drop, "settlement": "anchored_single_request"}])


def run_case(root, ledger, client, output, case):
    name, source_hash, pcm, bound = case
    out = output / name
    out.mkdir(exist_ok=True)
    data = pcm.wav()
    fingerprint = sha256(data).hexdigest()
    plan_path, attempt_path = out / "prepayment.json", out / "attempts.jsonl"
    prior = json.loads(plan_path.read_bytes()) if plan_path.exists() else None
    if prior:
        batch = prior["batch"]
        if (not re.fullmatch(r"card-suffix-listen-[0-9a-f]{32}", batch) or
                prior["source_wav_sha256"] != source_hash or prior["submitted_wav_sha256"] != fingerprint):
            raise ValueError("The recorded prepayment belongs to a different waveform")
        ticket = batch + "/" + name + "/1"
        state = ticket_state(ledger, batch, ticket, bound)
        if attempt_path.exists():
            receipt = json.loads(attempt_path.read_bytes())
            billing = out / "billing.jsonl"
            if (state and state[0] == "settled" and billing.exists() and
                    json.loads(billing.read_bytes()).get("settled_nusd") == state[1] and
                    receipt["ticket"] == ticket and receipt["state"] == "completed" and
                    receipt["submitted_wav_sha256"] == fingerprint):
                return
            if state and state[0] == "settled" and (out / "recovery-decision.json").exists():
                decision = json.loads((out / "recovery-decision.json").read_bytes())
                if (decision["ticket"] == ticket and decision["settled_nusd"] == state[1] and
                        receipt["submitted_wav_sha256"] == fingerprint and receipt["state"] == "completed"):
                    atomic_lines(billing, [decision])
                    return
            recover_case(root, ledger, batch, ticket, bound, out, receipt, fingerprint, pcm.samples)
            return
        if state == ("settled", 0):
            prior = None  # Proven unused pre-dispatch failure; issue a fresh ticket.
    elif any(out.iterdir()):
        raise ValueError("Unidentified prior STT files; refusing a duplicate request")
    if not prior:
        batch = "card-suffix-listen-" + uuid4().hex
        ticket = batch + "/" + name + "/1"
        atomic_lines(plan_path, [{"batch": batch, "source_wav_sha256": source_hash, "submitted_wav_sha256": fingerprint}])
    # reserve() takes a shared project lock. Acquire the exclusive observation lock
    # only after it returns, then recheck the same ticket and active project window.
    ledger.reserve(batch, [(ticket, bound)])
    try:
        with project_lock(ledger, exclusive=True):
            if ticket_state(ledger, batch, ticket, bound, check_window=True) != ("reserved", bound.deepgram):
                raise ValueError("No matching outstanding STT prepayment")
            opening = management.observe_balance(root)
            if balance_amount(opening)[0] < bound.deepgram:
                raise ValueError("Insufficient posted credit for the bounded file")
            atomic_lines(out / "opening.jsonl", [opening])
            # A short prerecorded POST can finish inside one UTC second. Keep
            # both edges clear of the management API's whole-second timestamps.
            sleep(2)
            attempt = {"ticket": ticket, "state": "started", "meter": {"reserved_nusd": bound.deepgram,
                       "uncertain": True}, "source_wav_sha256": source_hash, "submitted_wav_sha256": fingerprint}
            atomic_lines(attempt_path, [attempt])
            try:
                result = recognize(client, data)
                result["stt_connection_samples"] = [pcm.samples]
                attempt["result"] = result
                atomic_lines(attempt_path, [attempt])
                if (result["provider_audio_sha256"] != fingerprint or
                        abs(result["duration"] - pcm.samples / INPUT_RATE) > .02 or not result["words"]):
                    raise ValueError("Returned recognition did not verify the submitted recording")
                attempt.update(state="completed")
                attempt["meter"]["uncertain"] = False
                atomic_lines(attempt_path, [attempt])
            finally:
                sleep(2)
                end = management._now()
                closing = management.observe_balance(root)
                usage = management.observe_usage(root, opening["utc"], end, include_request_meters=True)
                atomic_lines(out / "billing.jsonl", [{"opening": opening, "end_utc": end,
                             "closing": closing, "usage": usage}])
                ledger.export()
            settlement = close_probe(root, out, ledger)
            print(json.dumps({"case": name, "transcript": result["transcript"],
                              "settled_nusd": settlement["settled_nusd"]}), flush=True)
    except BaseException:
        if not attempt_path.exists() and ticket_state(ledger, batch, ticket, bound) == ("reserved", bound.deepgram):
            ledger.settle(ticket, Bound())
            ledger.export()
        raise


def run(directory, cases, *, recovery_only=False):
    from deepgram import DeepgramClient
    from deepgram.environment import DeepgramClientEnvironment

    receipt = json.loads((directory / "funding/billing.json").read_bytes())
    if receipt.get("status") != "matched" or not receipt.get("charges_settled"):
        raise ValueError("Reconcile the original Aura window before the independent STT windows")
    root, ledger = _context()
    environment = DeepgramClientEnvironment(base=f"https://{DEEPGRAM_REGION}", production=f"wss://{DEEPGRAM_REGION}",
                                            agent=f"wss://{DEEPGRAM_REGION}", agent_rest=f"https://{DEEPGRAM_REGION}")
    client = None if recovery_only else DeepgramClient(api_key=_speech_key(root), environment=environment, follow_redirects=False)
    output = directory / "recognition"
    with run_lock(output):
        for case in cases:
            if recovery_only and not (output/case[0]/"attempts.jsonl").exists():
                continue
            run_case(root, ledger, client, output, case)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, required=True, help="Completed three-WAV capture directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Prepay and send each WAV once to the regional recognizer")
    mode.add_argument("--recover-only", action="store_true", help="Reconcile existing request receipts with management reads")
    args = parser.parse_args()
    cases = inputs(args.capture)
    if args.live or args.recover_only:
        run(args.capture, cases, recovery_only=args.recover_only)
    else:
        print(json.dumps({"requests": len(cases), "reserved_nusd": sum(case[3].deepgram for case in cases),
                          "files": [{"case": n, "input_samples": p.samples, "bound_nusd": b.deepgram}
                                    for n, _, p, b in cases]}))
