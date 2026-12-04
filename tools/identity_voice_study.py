"""Pair each identity-repair call with its original public Chrome enrollment and archived caller WAVs."""

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from bank.fixtures import fixture
from tools import live_receipt_funding as funding, voice_study as study
from tools import voice_study_accounting_v2 as accounting
from tools.voice_study_slots import IDENTITY_STUDY, SLOTS, assignment, digest, phase_directory


ARCHIVE = Path("docs/evidence/branching-voice-panel")
PRIOR_COMMIT = "ee4b238dace166f4f3df723a5769839a424134ce"
PRIOR_PLAN = "bd3d82f2c96ae5bb852449e72e3955c57945fc1c5f7a5e9364dc3d3d33ddac34"
PRIOR_CASES = "d220bbce794c56ed80d24f085f69dc0bfbe6dcd2f2f19bfcbcde4bd990d6a91d"
PRIOR_ROWS = "7ab563b9475652306aa3c1fd48402275b345635af3027fe411cee747918463e8"
PRIOR_AGENT_AND_BANK = "02e503f470cd3148d31022902a004dcbee9d8545039ffc7ab919eae55f927de8"
BANK_FIXTURE = "a6efcea4c29039101055b2f7b5c24fe10a7cbfeb4fa20abfcf96131c7136062d"
CALLER_AND_RECEIVER = "e0631045ebe554d4dd208509bf4d3da26f4801038df837d0ef3f8272e8215c05"
FIXED_SOURCES = ("bank/fixtures.py", "bank/otp_codes.json", "bank/name_tags.json", "tools/branching_voice_panel.py",
                 "web/check_branching_voice_panel.py", "tools/voice_panel_network.py", "tools/receipt_browser_caller.js",
                 "tools/receipt_browser_capture.js", "web/public/playout-observer.js")
ORIGINAL_FILES = ("admission.json", "audio.flac", "uplink.flac", "bank.sqlite", "browser.json", "caller-decisions.json",
                  "ended.json", "error.json", "meter.json", "network.json", "opening.json", "result.json", "decision.json",
                  "settlement.json", "source-integrity.json", "speech.json", "ticket.json", "trace.jsonl", "transport.json",
                  *accounting.ARCHIVE_FILES)


def normalized_sources(root, names):
    return digest({k: sha256((root / k).read_bytes().replace(b"\r\n", b"\n")).hexdigest() for k in names})


def runtime_fingerprints(root, sources):
    agent_files = [k for k in sources if k.startswith(("agent/", "bank/")) and k.endswith(".py")]
    return {"agent_and_bank_sha256": normalized_sources(root, agent_files),
            "fixed_caller_and_receiver_sha256": normalized_sources(root, FIXED_SOURCES),
            "bank_fixture_sha256": digest(fixture())}


def published_rows(root):
    archive = root / ARCHIVE
    prior = funding.read(archive / "plan.json")
    funding.check(digest(prior) == PRIOR_PLAN and prior["runtime"]["source_commit"] == PRIOR_COMMIT
                  and digest(prior["cases"]) == PRIOR_CASES and prior["protocol"] == study.study_protocol(),
                  "The original public panel plan, model or cost envelope differs from the published acquisition")
    rows, wavs = {}, {}
    for old, new in zip(SLOTS["panel"], SLOTS[IDENTITY_STUDY], strict=True):
        folder = archive / old.batch
        expected = assignment(prior, old)
        signed = funding.checked_admission(folder, old.batch)
        funding.check(signed == {**expected, "plan_sha256": digest(expected)}, "Original slot differs from its signed panel assignment")
        clips = {}
        for meta in signed["caller_inputs"]:
            key = meta["source_id"]
            # The prior plan and its source IDs are pinned before they can select any local path.
            audio = (folder / "caller" / (key + ".wav")).read_bytes()
            clips[key] = audio, meta
        funding.check(study.checked_input_metadata(clips) == signed["caller_inputs"],
                      "Matched caller WAVs or source metadata differ from the recorded slot")
        wavs.update({meta["source_sha256"]: audio for audio, meta in clips.values()})
        names = [n for n in ORIGINAL_FILES if (folder / n).is_file()]
        names.extend(p.name for pattern in ("*-closing.json", "*-usage.json") for p in sorted(folder.glob(pattern)))
        hashes = {n: study.file_hash(folder / n) for n in names}
        funding.verify_archive_settlement(folder, old.batch)
        bill = accounting.effective_bill(folder, old.batch)
        funding.check(bill["status"] == "settled", "The original slot lacks a verified posted charge")
        rows[new.batch] = {"batch": old.batch, "ticket": bill["ticket"], "plan_sha256": signed["plan_sha256"],
                           "evidence_sha256": digest(hashes), "database_sha256": hashes["bank.sqlite"],
                           "acquisition_result_sha256": hashes["result.json"], "caller_inputs_sha256": digest(signed["caller_inputs"]),
                           "openai_nusd": bill["openai_nusd"], "deepgram_nusd": bill["deepgram_nusd"]}
    return prior, rows, wavs


def matched_plan(root, installed):
    prior, rows, wavs = published_rows(root)
    funding.check(digest(rows) == PRIOR_ROWS, "The published acquisition rows, accounts, recordings or funding evidence changed")
    for slot in SLOTS["panel"][:8]:
        case = prior["cases"][slot.case_id]
        funding.check({k: v for k, v in case.items() if k != "caller_inputs"} == study.case_definition(slot),
                      "The current caller definition differs from the paired public panel")
    funding.check(installed["fixed_caller_and_receiver_sha256"] == CALLER_AND_RECEIVER
                  and installed["bank_fixture_sha256"] == BANK_FIXTURE,
                  "The public caller, receiver observation or seeded bank changed")
    return {"schema": 1, "study": IDENTITY_STUDY, "runtime": installed, "protocol": prior["protocol"], "cases": prior["cases"],
            "assignments": [asdict(s) for s in SLOTS[IDENTITY_STUDY]], "matched_study_plan_sha256": PRIOR_PLAN,
            "matched_source_commit": PRIOR_COMMIT, "matched_baselines": rows}, wavs


def matched_baseline(plan, slot):
    rows = plan.get("matched_baselines", {})
    prior = SLOTS["panel"][slot.ordinal - 1]
    funding.check((plan.get("matched_study_plan_sha256"), plan.get("matched_source_commit")) == (PRIOR_PLAN, PRIOR_COMMIT)
                  and digest(plan["cases"]) == PRIOR_CASES and digest(rows) == PRIOR_ROWS
                  and rows[slot.batch]["batch"] == prior.batch
                  and rows[slot.batch]["caller_inputs_sha256"] == digest(plan["cases"][slot.case_id]["caller_inputs"]),
                  "The repaired assignment must bind its original slot, caller WAVs and acquisition evidence")
    return {**rows[slot.batch], "study_plan_sha256": PRIOR_PLAN, "source_commit": PRIOR_COMMIT}


def require_revised_agent(plan):
    runtime = plan["runtime"]
    funding.check(runtime["source_commit"] != PRIOR_COMMIT and runtime["agent_and_bank_sha256"] != PRIOR_AGENT_AND_BANK
                  and runtime["fixed_caller_and_receiver_sha256"] == CALLER_AND_RECEIVER and runtime["bank_fixture_sha256"] == BANK_FIXTURE,
                  "The repair study requires revised agent or bank code and the original accounts, caller and receiver")


def check_baseline_charge(root, ledger, slot):
    plan = funding.read(phase_directory(root, IDENTITY_STUDY) / "plan.json")
    require_revised_agent(plan)
    prior = matched_baseline(plan, slot)
    row = funding.reservation(ledger, batch=prior["batch"])
    funding.check(row is not None and row[:5] == (prior["ticket"], "settled", prior["openai_nusd"], prior["deepgram_nusd"], 0),
                  "The matched original public ticket or its posted amount differs from the canonical ledger")


def prior_provider_identifiers(root):
    receipts, tickets = set(), set()
    for phase, archive in (("panel", ARCHIVE), ("guard", Path("docs/evidence/live-guard-comparison"))):
        for slot in SLOTS[phase]:
            folder = root / archive / slot.batch
            receipts.update(study.provider_ids(folder))
            tickets.add(funding.read(folder / "ticket.json")["ticket"])
    return receipts, tickets
