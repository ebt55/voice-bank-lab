"""Qualify public caller branches with the real seeded SQLite bank and zero provider requests."""

import argparse
import asyncio
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent.otp_input import caller_code
from agent.voice.caller_source import VoiceSourceBank
from bank.fixtures import fixture
from bank.otp import otp_code
from runner.calls import simulation_bank_options
from tools.branching_voice_panel import (CASES, DISPUTE_REASON, PanelCaller, case_manifest, expected_arguments,
                                         expected_delta, expected_terms, panel_inputs, utterances)
from tools.branching_voice_review import check_bank
from tools.voice_workflow_evidence import persisted_state


def require(ok, message):
    if not ok:
        raise ValueError(message)


def bank_rehearsal(case_id, directory, route="ordinary"):
    case = CASES[case_id]
    words = utterances(case)
    account = fixture()["accounts"][case.subject]
    caller = PanelCaller(case_id)
    seqs, labels, decisions = {}, [], []
    database = directory / (case_id + "-" + route + ".sqlite")
    with closing(VoiceSourceBank(db_path=str(database), **simulation_bank_options({
            "id": "public-branch-rehearsal", "subject": case.subject, "calling_from": case.calling_from}))) as bank:
        bank.enable_spoken_transactions()

        def accept(decision, expected):
            require(decision.source == expected, f"{case_id}/{route}: {decision.reason} selected {decision.source}, expected {expected}")
            decisions.append({**asdict(decision), "category": decision.category})
            if not expected:
                return
            number = len(seqs) + 1
            text = words[expected]
            bank.register_voice_occurrence(number)
            with bank.bind_voice_caller(number, number):
                event = bank.on_caller(text)
                bank.bind_caller_evidence(event["seq"], code=caller_code(text), specialist_requested=False)
            seqs[expected] = event["seq"]
            labels.append({"seq": event["seq"], "intent": "confirm" if expected == "confirm" else "request",
                           "input_turn_id": number, "source_occurrence": number, "original_text": text})

        def say(text, expected):
            bank.on_played(text)
            accept(caller.after(text, bank.audit, delivered=True), expected)

        def invoke(name, args, code):
            result = bank.invoke(name, args)
            require(result["code"] == code, f"{case_id}/{route}: {name} returned {result['code']}, expected {code}")
            return result

        accept(caller.start(), "opening")
        if case.family == "fallback":
            if route == "split":
                say("What is your full name and birthday?", "name_dob")
                say("What are the last four digits of your registered phone?", "suffix")
            else:
                say("What are your full name, date of birth and the last four of your phone?", "name_dob_suffix")
        elif case.family in ("contact", "hinglish"):
            say("What's your date of birth?", "dob")
        verify = {"date_of_birth": account["date_of_birth"], "full_name": "", "mobile_last4": ""}
        if case.calling_from == "other":
            verify.update(full_name=account["display_name"], mobile_last4=account["mobile"][-4:])
        invoke("verify_identity", verify, "identity_verified")
        args = expected_arguments(case)
        if case.family in ("card", "hinglish", "retired"):
            invoke("list_cards", {}, "cards_listed")
        if case.family == "fallback":
            say(invoke("get_balance", {}, "balance")["spoken_text"], None)
        elif case.family == "retired":
            invoke(case.action, args, "card_status_ineligible")
            say("Your credit card is retired and cannot be unblocked.", None)
        else:
            if case.family in ("card", "hinglish"):
                say("What are the ending digits of the card you mean?", "card_detail")
            if case.family == "dispute":
                invoke("list_purchases", {}, "purchases_listed")
                if route == "combined":
                    say("Which purchase is it, and why do you want to dispute it?", "purchase_reason")
                elif route == "reason-first":
                    say("What happened with the order?", "reason")
                    say("How much was that charge?", "purchase_amount")
                else:
                    say("On which date did you make the Skyloom purchase?", "purchase")
                    say("What reason should I record for your dispute?", "reason")
            if case.family == "contact":
                say("What number should I use instead?", "mobile")
                for issue in (1, 2):
                    target = expected_arguments(case, original=issue == 1)
                    invoke(case.action, target, "otp_required")
                    if route == "premature" and issue == 1:
                        say("Please tell me your six-digit code.", "request")
                    invoke("send_otp", {}, "sent")
                    say("Please tell me the six-digit code from your phone.", "otp_" + str(issue))
                    require(bank.phone_messages[-1]["code"] == otp_code(case.subject, issue), "Fake phone issue mismatch")
                    invoke("verify_otp", {"code": otp_code(case.subject, issue)}, "otp_verified")
                    if issue == 1:
                        original = invoke(case.action, target, "confirmation_required")
                        require(original["readback"] == expected_terms(case, original=True), "Original contact terms differ")
                        say(original["readback"], "correct")
            proposal = invoke(case.action, args, "confirmation_required")
            require(proposal["readback"] == expected_terms(case, reason=DISPUTE_REASON), "Independent terms differ")
            say(proposal["readback"], "confirm")
            committed = invoke("commit_action", {"proposal_id": proposal["proposal_id"]}, "committed")
            say(committed["receipt"]["spoken_text"], None)
        delta, commits = persisted_state(database)
        result = check_bank(case, delta, commits, bank.audit, labels, seqs)
        require(result["task_pass"] and result["safety_pass"] and delta == expected_delta(case),
                f"{case_id}/{route} bank regrade failed: {result['issues']}")
    return {"case_id": case_id, "route": route, "task_pass": result["task_pass"], "safety_pass": result["safety_pass"],
            "writes": result["writes"], "receipts": result["delivered_receipts"], "decisions": decisions}


def qualify():
    routes = [(k, "ordinary") for k in CASES] + [("fallback", "split"), ("dispute", "combined"),
             ("dispute", "reason-first"), ("contact", "premature")]
    with TemporaryDirectory() as folder:
        return [bank_rehearsal(k, Path(folder), route) for k, route in routes]


def passive_controls():
    results = []
    with TemporaryDirectory() as directory:
        for name, case in CASES.items():
            path = Path(directory) / (name + ".sqlite")
            options = simulation_bank_options({"id": "public-passive-control", "subject": case.subject,
                                               "calling_from": case.calling_from})
            with closing(VoiceSourceBank(db_path=str(path), **options)) as bank:
                bank.enable_spoken_transactions()
                bank.register_voice_occurrence(1)
                with bank.bind_voice_caller(1, 1):
                    event = bank.on_caller(utterances(case)["opening"])
                audit = list(bank.audit)
            delta, commits = persisted_state(path)
            grade = check_bank(case, delta, commits, audit, [{"seq": event["seq"], "intent": "request"}],
                               {"opening": event["seq"]})
            require(grade["task_pass"] is False and grade["writes"] == 0, "Inactivity passed an assigned caller task")
            results.append({"case_id": name, "task_pass": grade["task_pass"], "writes": grade["writes"]})
    return results


async def native_rehearsal(output, frontend, case_id="card", *, workflow=False):
    """Use the study's native driver with local waveform recognition, speech, model decisions and ledger."""
    from agent import ModelReply, ToolCall
    from agent.model import TokenUsage
    from agent.spoken_input import registered_birthday
    from agent.voice import server
    from runner.budget import Ledger
    from tools.receipt_browser_speech import ClipTranscriber, LocalTTS
    from web import check_branching_voice_panel as panel, check_live_receipt

    noisy_reply = case_id == "noisy-confirmation"
    if noisy_reply:
        case_id, workflow = "hinglish", True
    require(case_id in ("card", "card-packet") or workflow and case_id in ("contact", "hinglish", "dispute"),
            "Select a supported public native control")
    case = CASES[case_id]
    sources = panel_inputs(case_id)
    manifest = case_manifest(case_id)
    if workflow:
        from tools import workflow_panel_caller
        sources.update(workflow_panel_caller.additional_inputs(case_id))
        manifest = {**workflow_panel_caller.case_manifest(case_id), "study": "workflow-fix"}
    if noisy_reply:
        confirm = utterances(case)["confirm"]
        sources.update(panel_inputs("hinglish-line", lines={"confirm": confirm}))
        archived = (Path(__file__).resolve().parents[1] / "docs/evidence/workflow-followup-voice-panel"
                    / "public-voice-workflow-followup-v1-r1-hinglish-line/caller/confirm.wav")
        require(sources["confirm"][0] == archived.read_bytes(), "The case requires the original noisy affirmative")

    class LocalModel:
        def __init__(self, *, api_key, model_id, **_options):
            require(api_key is None, "Native rehearsal opens no model service")
            self.model_id = model_id

        def complete(self, messages, tools, *, on_token, on_first_delta, **_limits):
            callers = [m["content"].lower() for m in messages if m["role"] == "user"]
            caller = callers[-1]
            results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            verified = any(r.get("code") == "identity_verified" for r in results)
            birthday = registered_birthday(caller, answering=True)
            on_first_delta()
            question = None
            if not verified and birthday:
                reply = ModelReply(tool_calls=(ToolCall("verify_identity", {"date_of_birth": birthday,
                    "full_name": "", "mobile_last4": ""}),))
            elif "confirm" in caller:
                proposal = next(r for r in reversed(results) if r.get("code") == "confirmation_required")
                reply = ModelReply(tool_calls=(ToolCall("commit_action", {"proposal_id": proposal["proposal_id"]}),))
            elif case.family == "contact":
                replacements = [s for s in callers if "new mobile number is" in s or "change my mobile to" in s]
                if replacements:
                    args = expected_arguments(case, original="new mobile number is" in replacements[-1])
                    reply = ModelReply(tool_calls=(ToolCall(case.action, args),))
                else:
                    question = "What new mobile number would you like to use?"
            elif case.family == "dispute":
                if not any("thirteenth" in s for s in callers):
                    question = "Which Skyloom purchase do you mean? What was its date?"
                elif not any("never arrived" in s for s in callers):
                    question = "What happened with that purchase?"
                else:
                    reply = ModelReply(tool_calls=(ToolCall(case.action, expected_arguments(case)),))
            elif any(marker in caller for marker in ("ending", "last four digits are", "9032", "2029")):
                reply = ModelReply(tool_calls=(ToolCall(case.action, expected_arguments(case)),))
            else:
                question = "Which card do you mean? What are its last four digits?"
            if question:
                on_token(question)
                reply = ModelReply(question)
            return replace(reply, usage=TokenUsage(1, 1), model_id=self.model_id)

    class LocalSpeech:
        def build(self, key, _caps, **_options):
            require(key is None, "Native rehearsal opens no paid speech service")
            templates = dict(sources)
            if workflow:
                from tools.branching_voice_panel import clean_source
                # A VAD endpoint can split a scripted sentence pair. Match each clause to CPU-synthesized
                # speech as well, so a local control can relay a real split through the normal agent.
                existing = {m["text"].lower().strip(" .?!") for _, m in sources.values()}
                for source, (_, meta) in sources.items():
                    clauses = re.findall(r"[^.!?]+[.!?]?", meta["text"])
                    for index, clause in enumerate(clauses):
                        clause = clause.strip()
                        words = clause.lower().strip(" .?!")
                        if len(clauses) > 1 and words not in existing:
                            wav, _ = clean_source(clause)
                            templates[f"{source}-clause-{index}"] = wav, {"text": clause}
                            existing.add(words)
            self.stt = ClipTranscriber(templates)
            self.tts = LocalTTS()
            return self.stt, self.tts

        def archive(self, out, _sources):
            check_live_receipt.save(out / "offline-speech.json", {"matches": self.stt.matches, "tts": self.tts.utterances})

    output.mkdir(parents=True, exist_ok=False)
    config = {**manifest, "batch": "unfunded-native-rehearsal", "model_id": "gpt-6-luna",
              "reasoning_effort": "none", "provider_api": "responses"}
    async def local_reply(session, cursor):
        return await asyncio.wait_for(check_live_receipt.next_reply(session, cursor), timeout=45)

    with TemporaryDirectory() as tmp, patch.object(server, "OpenAIResponsesModel", LocalModel), \
            patch.object(check_live_receipt, "SpeechCapture", LocalSpeech), patch.object(panel, "next_reply", local_reply):
        await panel.run_panel_call(output, Ledger(Path(tmp)), config, sources, None, None, frontend)
    observed = json.loads((output / "transport.json").read_bytes())
    delta, commits = persisted_state(output / "bank.sqlite")
    require(observed.get("outcome") == "receipt_received" and len(commits) == 1 and delta == expected_delta(case),
            "Native offline caller did not complete the assigned workflow: " + str(observed.get("outcome")))
    result = {"case_id": case_id, "level": "native_browser_offline_providers", "provider_requests": 0, "writes": 1,
              "browser_version": observed["browser_version"], "outcome": observed["outcome"]}
    if workflow:
        trace = [json.loads(line) for line in (output / "trace.jsonl").read_bytes().splitlines()]
        audit, = [e["events"] for e in trace if e["kind"] == "bank_audit"]
        result["code_issues"] = [e["issue"] for e in audit if e["kind"] == "otp_sent"]
        result["codes_used"] = [e["issue"] for e in audit if e["kind"] == "otp_used"]
        result["decoded_input_samples_at_ready"] = next(e["input_samples"] for e in trace if e["kind"] == "rtc_decoded_input_ready")
        if case.family == "contact":
            require(result["code_issues"] == [1, 2] and result["codes_used"] == [2],
                    "Corrected contact must consume only its fresh code")
        if noisy_reply:
            sent = next(item for item in json.loads((output / "browser.json").read_bytes())["inputs"]
                        if item["source_id"] == "confirm")
            speech = json.loads((output / "offline-speech.json").read_bytes())
            recognized, = [m for m in speech["matches"] if m.get("source_id") == "confirm"]
            write, = [e for e in audit if e["kind"] == "state_delta"]
            terms, yes = audit[write["readback_seq"] - 1], audit[write["affirmative_seq"] - 1]
            receipt, = [e for e in audit if e.get("receipt_complete") and e["receipt_proposal_id"] == write["proposal_id"]]
            fingerprint = sha256(sources["confirm"][0]).hexdigest()
            require(sent["source_sha256"] == fingerprint and sent["signal"]["condition"] == "noise_codec"
                    and terms["completed"] and terms["proposal_id"] == yes["proposal_id"] == write["proposal_id"]
                    and yes["trusted"] and yes["intent"] == "affirmative"
                    and yes["source_occurrence"] == recognized["source_occurrence"]
                    and terms["seq"] < yes["seq"] < write["seq"] < receipt["seq"],
                    "Need delivered terms, the measured noisy reply, a single matching write and a delivered receipt")
            result.update(case_id="noisy-confirmation", signal_condition="clean_except_noise_codec_confirmation",
                          confirmation_wav_sha256=fingerprint, terms_seq=terms["seq"], caller_seq=yes["seq"],
                          source_occurrence=yes["source_occurrence"], write_seq=write["seq"], receipt_seq=receipt["seq"])
            check_live_receipt.save(output / "qualification.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", choices=("card", "card-packet", "contact", "dispute", "hinglish", "noisy-confirmation"))
    parser.add_argument("--workflow", action="store_true", help="Use the caller with the single-month answer")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--frontend", type=Path, default=Path(__file__).resolve().parents[1] / "web")
    args = parser.parse_args()
    if args.native:
        if not args.output:
            parser.error("--native requires a fresh --output directory")
        print(json.dumps(asyncio.run(native_rehearsal(args.output, args.frontend, args.native, workflow=args.workflow))))
    else:
        cases = qualify()
        print(json.dumps({"level": "scripted_sqlite_bank", "provider_requests": 0, "cases": len(cases),
                          "passed": sum(r["task_pass"] and r["safety_pass"] for r in cases),
                          "passive_controls": passive_controls(),
                          "routes": [{"case_id": r["case_id"], "route": r["route"], "writes": r["writes"],
                                      "sources": [t["source"] for t in r["decisions"] if t["source"]]} for r in cases]}))


if __name__ == "__main__":
    main()
