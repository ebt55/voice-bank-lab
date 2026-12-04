"""Measure real browser opening latency and qualify an ambiguous card/OTP call on public fixtures."""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bank.otp import otp_code, spoken_digits
from runner.__main__ import key_from_local
from runner.journal import run_lock
from tools.browser_aura_funding import _speech_key
from tools.duplex_evidence_review import at, one
from tools.live_receipt_funding import (BrowserFunding, LATENCY_BATCHES, LATENCY_CASES, LATENCY_PROFILES,
                                       LUNA_CARD_CHECK_CASES, LUNA_REPAIR_CASES, LUNA_RESPONSES_CASES, RERUN_BATCH_CASES, RESPONSES_BATCHES,
                                       WORKFLOW_BATCHES, WORKFLOW_WINDOW, check, check_latency_baseline, checked_admission,
                                       latency_baseline, latency_profile, luna_predecessor, luna_responses_profile, plan_sha256, read,
                                       reconcile, save, verify_archive_settlement)
from tools.receipt_browser_speech import caller_sources, synthesize
from tools.voice_workflow_evidence import CARD_ENDING, CARD_INPUTS, CARD_SUBJECT, EMI_INPUTS, assess, copy_database, digest, review_artifact
from web.check_live_receipt import FRONT, canonical_ledger, conversation, next_reply, plan, run_call


CASES = {name.removeprefix("public-consent-repair-"): name for name in WORKFLOW_BATCHES}
CARD_SCRIPT = {
    "choose_card": "Please temporarily block my credit card and my date of birth is March twenty fifth nineteen eighty seven.",
    "suffix": "The credit card ending in nine zero three two.",
    "found": "I found it in my jacket so please unblock that same credit card.",
    "otp": "Okay, the code is " + spoken_digits(otp_code(CARD_SUBJECT)) + ".",
    "unblock_yes": "Yes, go ahead.",
}


def caller_inputs(subject):
    original = caller_sources()
    if subject == "C018":
        return {k: original[k] for k in EMI_INPUTS}
    clips = {"yes": original["yes"]}
    for key, words in CARD_SCRIPT.items():
        audio = synthesize(words, 0)[0].wav()
        clips[key] = audio, {"source_id": key, "text": words, "source_sha256": sha256(audio).hexdigest(),
                             "origin": {"kind": "local_cpu_synthesis", "engine": "Windows System.Speech",
                                        "voice": "Microsoft Zira Desktop", "rate": 0}}
    return {k: clips[k] for k in CARD_INPUTS}


def manifest(case, frontend, clips, *, profile=None, baseline=None, luna_responses=False, luna_repair=False, luna_card_check=False):
    config, _ = plan(frontend)
    batch = CASES[case]
    config.update(batch=batch, subject=WORKFLOW_BATCHES[batch], g1=False,
                  caller_inputs=[metadata for _, metadata in clips.values()],
                  source_commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip())
    if case == "cards-otp":
        for field in ("transaction", "term_months", "expected_state_sha256", "state_oracle_sha256",
                      "expected_readback", "frozen_reference_sha256"):
            config.pop(field)
        config["expected_actions"] = ["block_card", "unblock_card"]
    for name in ("web/check_voice_workflows.py", "tools/voice_workflow_evidence.py", "tools/live_receipt_stages.py",
                 "tools/duplex_evidence_review.py", "tools/live_receipt_replay_qualification.py", "bank/otp_codes.json"):
        config["source_sha256"][name] = digest(ROOT / name)
    if luna_card_check:
        config.update(luna_responses_profile(), batch=LUNA_CARD_CHECK_CASES[case], baseline=baseline,
                      predecessor=luna_predecessor(ROOT, case, repaired=True))
    elif luna_repair:
        config.update(luna_responses_profile(), batch=LUNA_REPAIR_CASES[case], baseline=baseline,
                      predecessor=luna_predecessor(ROOT, case))
    elif luna_responses:
        config.update(luna_responses_profile(), batch=LUNA_RESPONSES_CASES[case], baseline=baseline)
    elif profile is not None:
        config.update(latency_profile(profile), batch=LATENCY_CASES[case], baseline=baseline)
    if config["batch"] in RERUN_BATCH_CASES:
        check_latency_baseline(ROOT, case, config)
    return config, plan_sha256(config)


def runtime_clean():
    tracked = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no", "--", ".",
                                       ":(exclude)results/spend.jsonl"], cwd=ROOT)
    untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "--", "agent", "bank",
                                         "runner", "tools", "battery/grader", "web/app", "web/public", "web/*.py"], cwd=ROOT)
    return not (tracked or untracked)


async def card_conversation(page, session, folder):
    async def speak(key):
        cursor = len(session.audit)
        await page.evaluate("k => receiptJourney.speak(k, 'scripted_caller')", key)
        reply = await next_reply(session, cursor)
        check(reply["kind"] == "assistant_played", f"{key}: incomplete browser reply ({reply['kind']})")
        await page.wait_for_function(
            "t => receiptJourney.state().events.some(e => e.type === 'assistant_played' && e.turn_id === t)",
            arg=reply["turn_id"], timeout=4000)
        return reply["text"]

    def terms(text, verb):
        expected = f"Please confirm that you want me to {verb} the credit card ending in {CARD_ENDING}. Do you confirm?"
        proposals = at(session.bank.audit, "proposal", action=verb + "_card")
        check(len(proposals) == 1 and proposals[0]["readback"] == text == expected,
              f"No matching verified {verb} terms for the selected credit card")

    first = await speak("choose_card")
    check("?" in first and re.search(r"\b(card|which|ending)\b", first, re.I)
          and not at(session.bank.audit, "proposal") and not at(session.bank.audit, "state_delta"),
          "Ambiguous request did not elicit a distinguishing question before preparation")
    terms(await speak("suffix"), "block")
    blocked = await speak("yes")
    check(blocked == f"Your credit card ending in {CARD_ENDING} is now blocked.", "Wrong or absent block receipt")
    copy_database(folder / "bank.sqlite", folder / "blocked.sqlite")

    prompt = await speak("found")
    check("code" in prompt.lower() and one(at(session.bank.audit, "otp_sent")),
          "Unblocking did not prompt for the issued code")
    panel = page.get_by_role("region", name="Your phone")
    expected_code = otp_code(CARD_SUBJECT)
    await panel.get_by_text(re.compile(r"\b" + expected_code + r"\b")).wait_for(timeout=4000)
    terms(await speak("otp"), "unblock")
    final = await speak("unblock_yes")
    check(final == f"Your credit card ending in {CARD_ENDING} is now active.", "Wrong or absent unblock receipt")
    return {"outcome": "card_receipts_delivered", "phone_code_read_from_panel": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES)
    cohort = parser.add_mutually_exclusive_group()
    cohort.add_argument("--latency-round2", action="store_true", help="Select the historical four-call latency assignment")
    cohort.add_argument("--luna-responses", action="store_true", help="Select the fixed GPT-6 Luna Responses qualification")
    cohort.add_argument("--luna-repair", action="store_true", help="Select the separate four-call engineering repair qualification")
    cohort.add_argument("--luna-card-check", action="store_true", help="Select the single follow-up block and OTP unblock call")
    parser.add_argument("--profile", choices=LATENCY_PROFILES, help="Select the profile for a historical latency-round dry plan")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--reconcile", action="store_true")
    mode.add_argument("--check", type=Path, metavar="ARCHIVE")
    mode.add_argument("--review", type=Path, metavar="ARCHIVE", help="Save a separate offline regrade, retaining the acquisition verdict")
    parser.add_argument("--expect-plan")
    parser.add_argument("--require-task-pass", action="store_true", help="Fail a reconstruction if the observed task failed")
    parser.add_argument("--frontend", type=Path, default=FRONT)
    args = parser.parse_args(argv)
    case = args.case or ("cards-otp" if args.luna_card_check else "emi-1")
    if args.luna_card_check and case not in LUNA_CARD_CHECK_CASES:
        parser.error("--luna-card-check uses the fixed cards-otp case")
    if args.profile is not None and (not args.latency_round2 or args.reconcile or args.check or args.review):
        parser.error("--profile applies to historical latency round dry plans")
    if args.live and not (args.luna_responses or args.luna_repair or args.luna_card_check):
        parser.error("Live workflow qualification requires a supported Luna assignment")
    cases = CASES
    if args.latency_round2:
        cases = LATENCY_CASES
    elif args.luna_responses:
        cases = LUNA_RESPONSES_CASES
    elif args.luna_repair:
        cases = LUNA_REPAIR_CASES
    elif args.luna_card_check:
        cases = LUNA_CARD_CHECK_CASES
    if args.check or args.review:
        folder = args.check or args.review
        batch = read(folder / "admission.json")["batch"]
        admitted = checked_admission(folder, batch)
        assignments = WORKFLOW_BATCHES | LATENCY_BATCHES | RESPONSES_BATCHES
        check(assignments.get(batch) == admitted["subject"] and (cases is CASES or batch in cases.values()),
              "Unexpected workflow assignment")
        if batch in RERUN_BATCH_CASES:
            check_latency_baseline(ROOT, RERUN_BATCH_CASES[batch], admitted, out=folder)
        name, grade = review_artifact(folder)
        target = folder / name
        if args.check:
            check(grade == read(target), "Stored workflow review differs from reconstruction")
        bill = verify_archive_settlement(folder, batch)
        if args.review:
            if target.exists():
                check(read(target) == grade, "Preserve the previous review before writing a new version")
            else:
                save(target, grade)
        outcome = {"reconstructed": True, "passed": grade["passed"], "writes": grade["writes"],
                   "opening": grade.get("opening"), "billing": bill["status"]}
        if name != "review.json":
            outcome.update(review=name, outcome=grade.get("outcome"))
        print(json.dumps(outcome))
        return int(args.require_task_pass and not grade["passed"])

    batch = cases[case]
    folder = ROOT / "results/local" / batch
    if args.reconcile:
        with run_lock(ROOT / WORKFLOW_WINDOW), run_lock(folder):
            bill = reconcile(ROOT, canonical_ledger(), folder, batch=batch)
            print(json.dumps(bill))
        return int(batch in RERUN_BATCH_CASES and bill["status"] != "settled")
    frontend = args.frontend.resolve()
    if args.latency_round2 and args.profile is None:
        parser.error("--latency-round2 requires --profile for dry planning")
    if batch in RERUN_BATCH_CASES:
        _, baseline, clips = latency_baseline(ROOT, case, responses=batch in RESPONSES_BATCHES)
    else:
        baseline, clips = None, caller_inputs(WORKFLOW_BATCHES[batch])
    plan_options = {"profile": args.profile, "baseline": baseline, "luna_responses": args.luna_responses,
                    "luna_repair": args.luna_repair, "luna_card_check": args.luna_card_check}
    config, signature = manifest(case, frontend, clips, **plan_options)
    brief = {"batch": batch, "plan_sha256": signature, "calls": 1, "human_slots": 0,
             "max_openai_nusd": config["max_openai_nusd"], "max_deepgram_nusd": config["max_deepgram_nusd"]}
    if batch in RERUN_BATCH_CASES:
        brief.update({k: config[k] for k in ("latency_profile", "model_id", "reasoning_effort", "nUSD_per_token",
                                             "max_combined_nusd", "baseline")})
    if batch in RESPONSES_BATCHES:
        brief.update({k: config[k] for k in ("provider_api", "store", "prompt_cache_options")})
    if args.luna_repair or args.luna_card_check:
        brief["predecessor"] = config["predecessor"]
    print(json.dumps(brief), flush=True)
    if not args.live:
        return 0
    check(args.expect_plan == signature, "Live run requires the checked dry plan")
    check(runtime_clean(), "Commit runtime changes before qualifying them")
    ledger = canonical_ledger()
    with run_lock(ROOT / WORKFLOW_WINDOW), run_lock(folder):
        check(not (folder / "bank.sqlite").exists(), "A previously started call already owns this database")
        funding = BrowserFunding(ROOT, ledger, folder, batch=batch)
        model_key, speech_key = key_from_local("OPENAI_API_KEY"), _speech_key(ROOT)
        funding.begin(config, signature)
        stimuli = folder / "caller"
        stimuli.mkdir(exist_ok=False)
        for key, (wav, metadata) in clips.items():
            check(sha256(wav).hexdigest() == metadata["source_sha256"], "Assigned caller audio changed")
            (stimuli / (key + ".wav")).write_bytes(wav)

        async def driver(page, session):
            if case == "cards-otp":
                return await card_conversation(page, session, folder)
            return await conversation(page, session, config["expected_readback"], allow_cached_receipt=True)

        try:
            asyncio.run(run_call(folder, funding, config, clips, model_key, speech_key, frontend,
                                 driver=driver, database_path=folder / "bank.sqlite"))
        except Exception as exc:
            # The exception class and script assertions contain no credentials.
            save(folder / "error.json", {"kind": type(exc).__name__})
        bill = reconcile(ROOT, ledger, folder, batch=batch)
        try:
            _, closing_signature = manifest(case, frontend, clips, **plan_options)
            clean = runtime_clean()
        except (OSError, ValueError, subprocess.SubprocessError):
            closing_signature, clean = None, False
        save(folder / "source-integrity.json", {"after_plan_sha256": closing_signature, "code_clean_before_and_after": clean})
        grade = assess(folder)
        save(folder / "result.json", grade)
        print(json.dumps({"passed": grade["passed"], "writes": grade["writes"], "failed": grade.get("failed_check"),
                          "opening": grade.get("opening"), "billing": bill["status"]}))
        return 0 if grade["passed"] and bill["status"] == "settled" else 1


if __name__ == "__main__":
    sys.exit(main())
