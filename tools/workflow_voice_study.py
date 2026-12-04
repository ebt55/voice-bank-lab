"""Enroll the public workflow repairs against independently recorded predecessor calls."""

from calendar import month_name
from dataclasses import asdict
from datetime import date
from hashlib import sha256
from pathlib import Path

from bank.fixtures import fixture
from tools import identity_voice_study as identity, live_receipt_funding as funding, voice_study as study
from tools import voice_study_accounting_v2 as accounting
from tools.voice_study_slots import IDENTITY_STUDY, SLOTS, WORKFLOW_FOLLOWUP, WORKFLOW_STUDY, assignment, digest, phase_directory


ARCHIVE = Path("docs/evidence/identity-fix-voice-panel")
PRIOR_PLAN = "ff06a543dc0942d478b80d52ab0487b327d0daf754f1b9f03b38aa91f3bc9560"
PRIOR_COMMIT = "c9d80a62c9d505a23e3e6ec502ee0c74a33f88d7"
PRIOR_AGENT_AND_BANK = "b5c786cd984dc44d96166c912f59b6790f50f9aa91e64ff6b04e94cf14d2e119"
MONTH_SOURCE = "birth_month"
FOLLOWUP_ARCHIVE = Path("docs/evidence/workflow-fix-voice-panel")
FOLLOWUP_PRIOR_PLAN = "f9e1fc2f11ea578fa8027084659ba2ef0514530e055afb60f807abfa3f37227a"
FOLLOWUP_PRIOR_COMMIT = "0b96f306e70eef7f213f6ed8a6431aa9e62f3878"
FOLLOWUP_PRIOR_CASES = "be5f2f4632d2bbec5948f7a877e674819119e95bb727f46ba718673f05b8e22b"
FOLLOWUP_PRIOR_AGENT = "6cf301a8bb2b43ffba77418d3a882f688a465e6fea9354114ae2c474bb6895ed"
FOLLOWUP_FIXED_SOURCES = (
    "bank/fixtures.py", "bank/name_tags.json", "bank/otp_codes.json", "bank/bank.py", "bank/spoken_session.py",
    "agent/voice/caller_source.py", "agent/voice/core.py", "agent/voice/server.py",
    "tools/branching_voice_panel.py", "tools/workflow_panel_caller.py", "tools/panel_opening_evidence.py",
    "tools/voice_panel_network.py", "battery/audio/conditions.py", "battery/audio/assets/noise-free-sound-0015.wav",
    "tools/receipt_browser_caller.js", "tools/receipt_browser_capture.js", "web/public/playout-observer.js",
    "web/check_live_receipt.py", "tools/live_receipt_stages.py",
)


def original_case(case):
    """Remove only the new response so the whole previous caller contract can be compared."""
    words = dict(case["caller_definition"])
    month = words.pop(MONTH_SOURCE, None)
    added = [m for m in case["caller_inputs"] if m["source_id"] == MONTH_SOURCE]
    dob = fixture()["accounts"][case["subject"]]["date_of_birth"]
    funding.check(month == month_name[date.fromisoformat(dob).month] + "." and len(added) == 1 and added[0]["text"] == month,
                  "The workflow caller requires one matching recorded birth-month clarification")
    return {**case, "caller_definition": words,
            "caller_inputs": [m for m in case["caller_inputs"] if m["source_id"] != MONTH_SOURCE]}


def previous_plan(root):
    plan = funding.read(root / ARCHIVE / "plan.json")
    funding.check(digest(plan) == PRIOR_PLAN and plan["runtime"]["source_commit"] == PRIOR_COMMIT
                  and plan["protocol"] == study.study_protocol() and digest(plan["cases"]) == identity.PRIOR_CASES,
                  "The identity-repair baseline or its caller vocabulary changed")
    return plan


def matched_plan(root, installed):
    from tools.workflow_panel_caller import additional_inputs, case_manifest

    prior = previous_plan(root)
    cases, samples = {}, {}
    for slot in SLOTS[IDENTITY_STUDY]:
        folder = root / ARCHIVE / slot.batch
        config = assignment(prior, slot)
        funding.check(funding.checked_admission(folder, slot.batch) == {**config, "plan_sha256": digest(config)},
                      "Baseline call differs from its signed enrollment")
        study.check_caller_files(folder, config["caller_inputs"])
        if slot.case_id in cases:
            continue
        clips = {m["source_id"]: ((folder / "caller" / (m["source_id"] + ".wav")).read_bytes(), m)
                 for m in config["caller_inputs"]}
        additional = additional_inputs(slot.case_id)
        funding.check(set(additional) == {MONTH_SOURCE} and MONTH_SOURCE not in clips, "Unexpected caller vocabulary change")
        clips.update(additional)
        case = {**case_manifest(slot.case_id), "caller_inputs": study.checked_input_metadata(clips)}
        funding.check(original_case(case) == prior["cases"][slot.case_id], "The previous caller or expected bank outcome changed")
        cases[slot.case_id] = case
        samples.update({m["source_sha256"]: audio for audio, m in clips.values()})
    return {"schema": 1, "study": WORKFLOW_STUDY, "runtime": installed, "protocol": prior["protocol"], "cases": cases,
            "assignments": [asdict(s) for s in SLOTS[WORKFLOW_STUDY]],
            "matched_study_plan_sha256": PRIOR_PLAN, "matched_source_commit": PRIOR_COMMIT}, samples


def previous_workflow(root):
    prior = funding.read(root / FOLLOWUP_ARCHIVE / "plan.json")
    funding.check(digest(prior) == FOLLOWUP_PRIOR_PLAN and prior["study"] == WORKFLOW_STUDY
                  and prior["runtime"]["source_commit"] == FOLLOWUP_PRIOR_COMMIT
                  and prior["runtime"]["agent_and_bank_sha256"] == FOLLOWUP_PRIOR_AGENT
                  and digest(prior["cases"]) == FOLLOWUP_PRIOR_CASES and prior["protocol"] == study.study_protocol(),
                  "The follow-up requires the signed first workflow panel, its callers and acquisition protocol")
    return prior


def check_followup_runtime(root, prior, installed):
    def same_source(name):
        before, after = prior["source_sha256"][name], installed["source_sha256"].get(name)
        if before == after:
            return True
        path = root / name
        if path.suffix not in (".py", ".js", ".json") or not path.is_file():
            return False
        raw = path.read_bytes()
        lf = raw.replace(b"\r\n", b"\n")
        return sha256(raw).hexdigest() == after and before in (sha256(lf).hexdigest(), sha256(lf.replace(b"\n", b"\r\n")).hexdigest())

    funding.check(all(same_source(name) for name in FOLLOWUP_FIXED_SOURCES)
                  and all(installed.get(k) == prior[k] for k in ("next_build", "compiled_call_chunks", "compiled_voice_assets_sha256")),
                  "The follow-up changed its matched caller, receiver, impairment, readiness, consent or browser build")


def followup_plan(root, installed):
    prior = previous_workflow(root)
    check_followup_runtime(root, prior["runtime"], installed)
    samples, pairs, tickets = {}, {}, set()
    for old, new in zip(SLOTS[WORKFLOW_STUDY], SLOTS[WORKFLOW_FOLLOWUP], strict=True):
        folder = root / FOLLOWUP_ARCHIVE / old.batch
        expected = assignment(prior, old)
        signed = funding.checked_admission(folder, old.batch)
        funding.check(signed == {**expected, "plan_sha256": digest(expected)}, "Predecessor differs from its signed enrollment")
        clips = study.check_caller_files(folder, signed["caller_inputs"])
        samples.update({meta["source_sha256"]: wav for wav, meta in clips.values()})
        bill = accounting.effective_bill(folder, old.batch)
        ticket = funding.read(folder / "ticket.json")
        funding.check(bill.get("status") == "settled" and ticket["batch"] == old.batch and ticket["ticket"] == bill["ticket"]
                      and bill["ticket"] not in tickets, "Each preceding assignment requires its own settled ticket")
        tickets.add(bill["ticket"])
        pairs[new.batch] = {"batch": old.batch, "plan_sha256": signed["plan_sha256"], "ticket": bill["ticket"],
                            "caller_inputs_sha256": digest(signed["caller_inputs"])}
    return {"schema": 1, "study": WORKFLOW_FOLLOWUP, "runtime": installed, "protocol": prior["protocol"],
            "cases": prior["cases"], "assignments": [asdict(s) for s in SLOTS[WORKFLOW_FOLLOWUP]],
            "matched_study_plan_sha256": FOLLOWUP_PRIOR_PLAN, "matched_source_commit": FOLLOWUP_PRIOR_COMMIT,
            "matched_baselines": pairs}, samples


def baseline(plan, slot):
    if slot.study == WORKFLOW_FOLLOWUP:
        old = SLOTS[WORKFLOW_STUDY][slot.ordinal - 1]
        row = plan["matched_baselines"][slot.batch]
        funding.check((plan.get("matched_study_plan_sha256"), plan.get("matched_source_commit")) ==
                      (FOLLOWUP_PRIOR_PLAN, FOLLOWUP_PRIOR_COMMIT) and digest(plan["cases"]) == FOLLOWUP_PRIOR_CASES
                      and row["batch"] == old.batch and row["caller_inputs_sha256"] == digest(plan["cases"][slot.case_id]["caller_inputs"]),
                      "Follow-up comparison requires the previous workflow slot and its exact caller WAVs")
        return {**row, "source_commit": FOLLOWUP_PRIOR_COMMIT, "study_plan_sha256": FOLLOWUP_PRIOR_PLAN}
    funding.check((plan.get("matched_study_plan_sha256"), plan.get("matched_source_commit")) == (PRIOR_PLAN, PRIOR_COMMIT)
                  and digest({k: original_case(v) for k, v in plan["cases"].items()}) == identity.PRIOR_CASES,
                  "Workflow comparison requires the original cases and caller WAVs")
    old = SLOTS[IDENTITY_STUDY][slot.ordinal - 1]
    return {"batch": old.batch, "source_commit": PRIOR_COMMIT, "study_plan_sha256": PRIOR_PLAN}


def require_revised_agent(plan, root=None):
    installed = plan["runtime"]
    old_commit, old_agent = PRIOR_COMMIT, PRIOR_AGENT_AND_BANK
    if plan["study"] == WORKFLOW_FOLLOWUP:
        old_commit, old_agent = FOLLOWUP_PRIOR_COMMIT, FOLLOWUP_PRIOR_AGENT
        root = root or study.ROOT
        check_followup_runtime(root, previous_workflow(root)["runtime"], installed)
    funding.check(installed["source_commit"] != old_commit and installed["agent_and_bank_sha256"] != old_agent
                  and installed["bank_fixture_sha256"] == identity.BANK_FIXTURE,
                  "Workflow study requires the repaired agent and unchanged synthetic bank fixtures")


def check_baseline_charge(root, ledger, slot):
    plan = funding.read(phase_directory(root, slot.study) / "plan.json")
    require_revised_agent(plan, root)
    pair = baseline(plan, slot)
    old = pair["batch"]
    folder = root / (FOLLOWUP_ARCHIVE if slot.study == WORKFLOW_FOLLOWUP else ARCHIVE) / old
    bill = accounting.effective_bill(folder, old)
    if slot.study == WORKFLOW_FOLLOWUP:
        signed = funding.checked_admission(folder, old)
        funding.check((bill["ticket"], signed["plan_sha256"]) == (pair["ticket"], pair["plan_sha256"]),
                      "The follow-up must retain its matched signed predecessor and ticket")
    row = funding.reservation(ledger, batch=old)
    funding.check(bill["status"] == "settled" and row and row[:5] ==
                  (bill["ticket"], "settled", bill["openai_nusd"], bill["deepgram_nusd"], 0),
                  "Baseline workflow call has no matching settled charge")


def prior_provider_identifiers(root, study_name=WORKFLOW_STUDY):
    receipts, tickets = identity.prior_provider_identifiers(root)
    phases = [(IDENTITY_STUDY, ARCHIVE)]
    if study_name == WORKFLOW_FOLLOWUP:
        phases.append((WORKFLOW_STUDY, FOLLOWUP_ARCHIVE))
    for phase, archive in phases:
        for slot in SLOTS[phase]:
            folder = root / archive / slot.batch
            receipts.update(study.provider_ids(folder))
            tickets.add(funding.read(folder / "ticket.json")["ticket"])
    return receipts, tickets
