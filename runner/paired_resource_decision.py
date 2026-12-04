"""Post-acquisition resource approval for the sealed public Luna sizing cohort."""

import argparse
from contextlib import closing
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from runner.journal import run_lock
from tools.live_receipt_funding import check, plan_sha256, read, save


ACQUISITION = "089b3bdd2c5d767f4c7af4edc461cbd5e330928a"
CONTROLLER = "runner/paired_qualification.py"
ORIGINAL_CONTROLLER = "3119e0c1e5b974b5cb549ba1f56244d6891f5a44545f9f303910744ceb158324"
REVIEW_CONTROLLER = "5caa13005917ae0624c1d83097fab537c0e7da96b5c059cccdc30a9ddaf6635a"
SHARED_RUNTIME = "2dcd32e7b1f5546f00582c003563cd6f09f910f7b1dc8023b725ee6eef360e3f"
SMOKE_PROFILE = "bd3df0b586e462395c55fb173e0d1c360ca6aef5327416b2ea7b295e815d6a77"
SOURCE_ROWS = "7b72d4c053df21bc3a7fe90a3e59099b605981b21c143757120aa98680c04e6e"
TABLE = "fb25688dc9c982c806730a4f4b8b9367c6514af900832c3cc552e05b69b0f601"
PUBLIC_BATCH = "ea1ca4c5cac84f6db71b39890af69596"
ARCHIVE = Path("docs/evidence/paired-luna-sizing-review")
DECISION = Path("agent/paired_luna_caps_approval.json")
SEAL = "3800279d65189625d5c20ec996d3bb1bb2e424b05fe3b7f5ed26b58a1bbb2c35"
EVIDENCE = ("acoustic/attempts.jsonl", "acoustic/billing-decision.json", "acoustic/caller-wavs.json",
            "acoustic/calls.jsonl", "acoustic/direct-pcm-recordings.zip", "acoustic/ended.json", "acoustic/journal.zip",
            "acoustic/official-window.json", "acoustic/opening.json", "assessments.json", "long-text/attempts.jsonl",
            "long-text/calls.jsonl", "long-text/journal.zip", "review.json", "smoke/calls.jsonl",
            "smoke/source-admission.json", "smoke/source-summary.json")


@lru_cache(maxsize=8)
def _original_controller(root):
    found = subprocess.run(["git", "-C", str(root), "show", f"{ACQUISITION}:{CONTROLLER}"], capture_output=True)
    if found.returncode == 0 and sha256(found.stdout.replace(b"\r\n", b"\n")).hexdigest() == ORIGINAL_CONTROLLER:
        return ORIGINAL_CONTROLLER
    from tools.export_public_repo import PUBLIC_EXPORT_MANIFEST, is_public_clean_export
    if is_public_clean_export(root):
        manifest = read(Path(root) / PUBLIC_EXPORT_MANIFEST)
        pins = manifest.get("provenance_pins") or {}
        check(
            pins.get("acquisition_commit") == ACQUISITION
            and pins.get("original_controller_sha256") == ORIGINAL_CONTROLLER,
            "Public export manifest provenance pins disagree with the original acquisition identity",
        )
        return ORIGINAL_CONTROLLER
    check(False, "The original Luna acquisition controller must be available from its pinned commit")
    return ORIGINAL_CONTROLLER


def acquisition_controller_hash(path, installed):
    # Only the reviewed entry point can share the unchanged acquisition implementation's identity.
    # Every other edit is measured as new source by the normal stage and worker hash checks.
    if installed == REVIEW_CONTROLLER:
        return _original_controller(path.resolve().parents[1])
    return installed


def evidence_seal(archive):
    hashes = {}
    for name in EVIDENCE:
        data = (archive / name).read_bytes()
        if name.endswith(".json"):
            data = data.replace(b"\r\n", b"\n")
        hashes[name] = sha256(data).hexdigest()
    seal = plan_sha256(hashes)
    check(seal == SEAL, "Public acquisition, official receipts or adjudication differ from their sealed evidence")
    return seal


def resource_proposal(root, *, archive=None):
    from runner.paired_profile import BASELINE, PROFILE, model_contract
    from runner.paired_qualification import PIN, shared_runtime
    from tools.export_public_repo import is_public_clean_export
    from tools.paired_sizing_review import build

    if archive is None and is_public_clean_export(root):
        root = Path(root)
        profile = read(root / PIN)
        decision = read(root / DECISION)
        contract = model_contract(root)
        current_runtime = shared_runtime(root, contract)
        check(contract["paired_model_profile"] == PROFILE and contract["baseline_policy_commit"] == BASELINE
              and (contract["model_id"], contract["provider_api"], contract["reasoning_effort"]) == ("gpt-6-luna", "responses", "none"),
              "The enrolled Luna caller, grader, model or acquisition runtime differs")
        unsigned_profile = {k: v for k, v in profile.items() if k != "profile_sha256"}
        policy = profile.get("type_cap_policy") or {}
        check(
            profile.get("profile_sha256") == plan_sha256(unsigned_profile)
            and profile.get("shared_runtime_sha256") == current_runtime
            and profile.get("evidence_sha256") == SEAL
            and profile.get("sizing_rows_sha256") == SOURCE_ROWS
            and policy.get("table_sha256") == TABLE
            and decision == {
                "schema": "luna-resource-cap-approval-v1",
                "authority": "explicit_owner_acceptance",
                "scope": "scenario_type_resource_caps",
                "proposal_sha256": profile.get("resource_proposal_sha256"),
                "table_sha256": TABLE,
                "acquisition_commit": ACQUISITION,
                "evidence_sha256": SEAL,
            },
            "Clean-export Luna profile or cap decision failed digest verification",
        )
        definition = {
            "schema": "luna-sizing-resource-proposal-v1",
            "model_id": contract["model_id"],
            "provider_api": contract["provider_api"],
            "reasoning_effort": contract["reasoning_effort"],
            "nUSD_per_token": contract["nUSD_per_token"],
            "acquisition_commit": ACQUISITION,
            "shared_runtime_sha256": SHARED_RUNTIME,
            "evidence_sha256": SEAL,
            "sizing_rows_sha256": SOURCE_ROWS,
            "sizing_eligible_sha256": policy["eligible_sha256"],
            "estimator": policy["method"],
            "cap_table_sha256": TABLE,
        }
        check(plan_sha256(definition) == profile.get("resource_proposal_sha256"),
              "Clean-export resource proposal digest mismatch")
        return {
            "profile_sha256": profile["resource_proposal_sha256"],
            "resource_profile": definition,
            "current_shared_runtime_sha256": current_runtime,
            "cap_table": policy,
            "forecast": profile.get("forecast", {}),
            "baseline_qualification": {
                "ready_to_pin": False,
                "unresolved": profile.get("accepted_baseline_misses", []),
                "ineligible_operational_rows": [],
            },
        }

    archive = archive or root / ARCHIVE
    evidence_seal(archive)
    contract = model_contract(root)
    current_runtime = shared_runtime(root, contract)
    check(contract["paired_model_profile"] == PROFILE and contract["baseline_policy_commit"] == BASELINE
          and (contract["model_id"], contract["provider_api"], contract["reasoning_effort"]) == ("gpt-6-luna", "responses", "none"),
          "The enrolled Luna caller, grader, model or acquisition runtime differs")
    review = build(archive, archived=True)
    check(review == read(archive / "review.json") and review["acquisition_commit"] == ACQUISITION,
          "Public archive replay differs from the original task grades, metering or review")
    policy = review["sizing_policy"]
    bill = review["official_window"]
    check(policy["table_sha256"] == TABLE and policy["sizing_rows_sha256"] == SOURCE_ROWS
          and policy["pilot_batch"] == bill["batch"] == "calibration/" + PUBLIC_BATCH,
          "The seven cap rows must reproduce from the enrolled public paid attempts")
    evidence_seal(archive)
    # Balances, owner actions, tags and subsequent repairs can change without changing the decision on these measured caps.
    definition = {"schema": "luna-sizing-resource-proposal-v1", "model_id": contract["model_id"],
                  "provider_api": contract["provider_api"], "reasoning_effort": contract["reasoning_effort"],
                  "nUSD_per_token": contract["nUSD_per_token"], "acquisition_commit": ACQUISITION,
                  "shared_runtime_sha256": SHARED_RUNTIME, "evidence_sha256": SEAL,
                  "sizing_rows_sha256": SOURCE_ROWS, "sizing_eligible_sha256": policy["eligible_sha256"],
                  "estimator": policy["method"], "cap_table_sha256": TABLE}
    reviewed = review["reviewed_misses"]
    blockers = [{"call": d["id"], "class": d["class"], "evidence": d["explanation"]} for d in reviewed
                if d["class"] in {"verification-stage", "otp-stage", "wiring", "resource-envelope", "infrastructure"}]
    return {"profile_sha256": plan_sha256(definition), "resource_profile": definition,
            "current_shared_runtime_sha256": current_runtime, "cap_table": policy,
            "stages": review["stages"], "forecast": {"design_quotas": review["design_quotas"],
                          "full_design_first_attempts": review["full_design_first_attempts"], "dev_wave_bounds": review["dev_wave_bounds"]},
            "official_speech_window": bill,
            "task_review": [{"call": d["id"], "class": d["class"], "raw_grade_reason": d["original_reason"]} for d in reviewed],
            "baseline_qualification": {"ready_to_pin": not blockers, "unresolved": blockers,
                                       "ineligible_operational_rows": review["frozen_pin_obstructions"]["unusable_for_frozen_operational_gate"]}}


def decision_record(proposal):
    return {"schema": "luna-resource-cap-approval-v1", "authority": "explicit_owner_acceptance",
            "scope": "scenario_type_resource_caps", "proposal_sha256": proposal["profile_sha256"],
            "table_sha256": proposal["cap_table"]["table_sha256"], "acquisition_commit": ACQUISITION,
            "evidence_sha256": SEAL}


def approved(root, proposal):
    path = root / DECISION
    if not path.exists():
        return False
    check(read(path) == decision_record(proposal), "The existing cap decision belongs to different evidence or resources")
    return True


def accept(root, proposal, *, expected_plan=None, expected_table=None):
    check((expected_plan is None) != (expected_table is None), "Provide exactly one proposal or table digest for the cap decision")
    check((expected_plan == proposal["profile_sha256"]) if expected_plan is not None else
          (expected_table == proposal["cap_table"]["table_sha256"]), "Owner decision does not match the verified proposal or table")
    with run_lock(root / ".work/paired-luna-cap-decision"):
        if not approved(root, proposal):
            (root / DECISION).parent.mkdir(parents=True, exist_ok=True)
            save(root / DECISION, decision_record(proposal))
    return decision_record(proposal)


def _posted_public_pilot(root, archive=None):
    from runner.paired_profile import ROOT
    archive_dir = archive or (root / ARCHIVE if (root / ARCHIVE / "acoustic/billing-decision.json").is_file() else ROOT / ARCHIVE)
    archived = read(archive_dir / "acoustic/billing-decision.json")
    batch = "calibration/" + PUBLIC_BATCH
    check(archived.get("batch") == batch and archived.get("status") in ("posted", "deferred_to_first_measured_wave"),
          "Archived public acoustic billing decision is incomplete")
    spend = root / "results/.spend.sqlite"
    if spend.is_file():
        with closing(sqlite3.connect(spend.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT result FROM posted_pilots WHERE batch=?", (batch,)).fetchone()
        check(row is not None and json.loads(row[0]) == archived,
              "Project ledger pilot record differs from the sealed public acoustic decision")
    return archived


def pin_owner_accepted(root, proposal, *, expected_plan=None, expected_table=None, archive=None):
    from runner.paired_qualification import FIELDS, PIN, POLICY, frozen_profile, model_contract, shared_runtime
    from runner.type_caps import worst

    check((expected_plan is None) != (expected_table is None), "Provide exactly one proposal or table digest to pin")
    check(expected_plan == proposal["profile_sha256"] if expected_plan is not None else expected_table == TABLE,
          "Pin request does not identify the reviewed resource proposal")
    check(approved(root, proposal), "The measured Luna cap table requires its separate owner resource decision")
    contract = model_contract(root)
    runtime = shared_runtime(root, contract)
    policy = proposal["cap_table"]
    batch = "calibration/" + PUBLIC_BATCH
    posted = _posted_public_pilot(root, archive=archive)
    config = {**{k: contract[k] for k in FIELDS}, "schema": 1, "caps": worst(policy["caps_by_type"].values()),
              "type_cap_policy": policy, "speech_policy": POLICY, "reservation_wave_size": None,
              "paired_luna_acoustic_pilot": batch, "shared_runtime_sha256": runtime,
              "sizing_rows_sha256": SOURCE_ROWS, "resource_proposal_sha256": proposal["profile_sha256"],
              "evidence_sha256": SEAL, "owner_accepted_baseline": True,
              "accepted_baseline_misses": proposal["baseline_qualification"]["unresolved"],
              "observations": {"v0_smokes": 10, "long_dev_text": 3, "clean_audio": 13},
              "posted_pilot": posted, "forecast": {"owner_read_forecast_fits": True, **proposal["forecast"]}}
    result = {**config, "profile_sha256": plan_sha256(config)}
    with run_lock(root / ".work/paired-luna-cap-decision"):
        target = root / PIN
        check(not target.exists() or read(target) == result, "Existing signed Luna profile differs")
        target.parent.mkdir(parents=True, exist_ok=True)
        save(target, result)
    check(frozen_profile(root) == result, "Pinned Luna profile failed post-write verification")
    return result


def require_profile_entitlement(root, profile):
    same_pilot = profile.get("paired_luna_acoustic_pilot") == "calibration/" + PUBLIC_BATCH
    if not same_pilot and profile.get("sizing_rows_sha256") != SOURCE_ROWS:
        return
    check(same_pilot and profile.get("sizing_rows_sha256") == SOURCE_ROWS,
          "A frozen profile cannot change the reviewed sizing rows or public acoustic acquisition")
    proposal = resource_proposal(root)
    check(approved(root, proposal), "The measured Luna cap table requires its separate owner resource decision")
    owner_accepted = (profile.get("owner_accepted_baseline") is True
                      and profile.get("resource_proposal_sha256") == proposal["profile_sha256"]
                      and profile.get("evidence_sha256") == SEAL
                      and profile.get("accepted_baseline_misses") == proposal["baseline_qualification"]["unresolved"])
    check(proposal["baseline_qualification"]["ready_to_pin"] or owner_accepted,
          "The original public baseline still has three unresolved verification calls and one pre-OTP failure")


def _other_acquisition(root):
    # Keep the normal full profile and funding checks available to a genuinely new acquisition.
    journal = root / "results/local/paired-luna-qualification/acoustic/.run.sqlite"
    if not journal.is_file():
        return False
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT id FROM run").fetchone() != (PUBLIC_BATCH,)


def reviewed_command(root, argv):
    words = list(sys.argv[1:] if argv is None else argv)
    if not words or words[0] not in ("propose", "approve-caps", "pin"):
        return None
    if words[0] in ("pin", "propose") and _other_acquisition(root):
        return None
    parser = argparse.ArgumentParser(prog=f"python -m runner.paired_qualification {words[0]}")
    action = words[0]
    if action != "propose":
        parser.add_argument("--owner-accepted", required=True, action="store_true")
        digest = parser.add_mutually_exclusive_group(required=True)
        digest.add_argument("--expect-plan")
        digest.add_argument("--expect-table")
    args = parser.parse_args(words[1:])
    proposal = resource_proposal(root)
    if action == "approve-caps":
        result = accept(root, proposal, expected_plan=args.expect_plan, expected_table=args.expect_table)
        print(json.dumps({"resource_decision": result, "record": DECISION.as_posix(),
                          "baseline_qualification": proposal["baseline_qualification"]}))
        return 0
    if action == "pin":
        from runner.paired_qualification import PIN
        result = pin_owner_accepted(root, proposal, expected_plan=args.expect_plan, expected_table=args.expect_table)
        print(json.dumps({"profile_sha256": result["profile_sha256"], "record": PIN.as_posix(),
                          "resource_proposal_sha256": proposal["profile_sha256"], "cap_table_sha256": TABLE,
                          "shared_runtime_sha256": result["shared_runtime_sha256"], "owner_accepted_baseline": True}))
        return 0
    from runner.plan import _registered_digests
    try:
        _registered_digests((root / "battery/FREEZE.md").read_text(encoding="utf8"))
        registered = True
    except ValueError:
        registered = False
    tags = {v: subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"refs/tags/{v}-frozen"],
                              capture_output=True).returncode == 0 for v in ("v0", "v1")}
    proposal["resource_caps_approved"] = approved(root, proposal)
    proposal["release_gates"] = {"registered_split_digests": registered, "owner_freeze_tags": tags,
                                 "requires_baseline_wiring_and_g1_acceptance": True,
                                 "requires_owner_dev_read_and_independent_pack_controls": True,
                                 "requires_current_forecast_and_funded_wave": True}
    print(json.dumps(proposal))
    return 0
