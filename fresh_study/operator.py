"""Validate and qualify the explicitly selected, local four-pack custody folder."""

import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sys

from fresh_study import assets, custody, funding
from fresh_study.validation import inspect_folder
from runner.budget import atomic_lines
from runner.journal import run_lock


PACK_DIRECTORIES = ("pack-a", "pack-b", "pack-c", "pack-d")
VALIDATION_FILE = "validation.json"


def _local_root(path, operator_root):
    root, = custody.private_paths((path,), protected=(custody.ROOT, operator_root))
    custody.check(root.is_dir() and not any((parent / ".git").exists() for parent in (root, *root.parents)),
                  "Use an existing external custody directory outside Git checkouts")
    lock = root / ".run.lock"
    custody.check(not lock.is_symlink() and (not lock.exists() or lock.is_file()), "Use a regular local custody lock")
    return root


def _pack_issues(pack, ordinal, *, include_cases=False):
    issues = []
    files, cases, submitted = [], [], 0
    if pack.is_dir():
        entries = list(pack.iterdir())
        submitted = sum(entry.name.endswith(".yaml") for entry in entries)
        if submitted != 60:
            issues.append({"file": "(pack)", "reason": f"Expected 60 YAML files and found {submitted}"})
        for entry in entries:
            if entry.is_symlink() or not entry.is_file() or entry.resolve().parent != pack:
                issues.append({"file": entry.name, "reason": "Use a regular file directly in this pack"})
            elif not entry.name.endswith(".yaml") and entry.name != custody.LEGACY_VALIDATION_FILE:
                issues.append({"file": entry.name, "reason": "Unexpected file in the author pack"})
        files, cases, validation_errors = inspect_folder(pack)
        issues.extend(validation_errors)
    else:
        issues.append({"file": "(pack)", "reason": "Pack folder is missing"})
    invalid = {issue["file"] for issue in issues}
    result = sum(name not in invalid for name, _ in files), [{"pack": ordinal, **issue} for issue in issues]
    if include_cases:
        return (*result, submitted, tuple((name, case) for (name, _), case in zip(files, cases, strict=True)))
    return result


def validate(custody_root, *, operator_root=funding.CANONICAL_ROOT):
    root = _local_root(custody_root, operator_root)
    *packs, diagnostics = custody.private_paths((*(root / name for name in PACK_DIRECTORIES), root / "diagnostics"),
                                                protected=(custody.ROOT, operator_root))
    filename = diagnostics / VALIDATION_FILE
    custody.check(not filename.is_symlink() and (not filename.exists() or filename.is_file()), "Use a regular local diagnostics file")
    valid_files, issues, hashes, controls = 0, [], (), ()
    parsed_packs, control_grades = [], {}
    with run_lock(root):
        for ordinal, pack in enumerate(packs, 1):
            count, errors, _, cases = _pack_issues(pack, ordinal, include_cases=True)
            valid_files += count
            issues.extend(errors)
            parsed_packs.append(cases)
        if not issues:
            try:
                snapshot = custody.inspect_packs(packs, protected=(custody.ROOT, operator_root), diagnostics=issues,
                                                control_diagnostics=control_grades)
            except custody.CustodyError as error:
                if not issues:
                    issues.append({"file": "(study)", "reason": str(error)})
            else:
                hashes, controls = snapshot.pack_sha256, snapshot.controls
        # Keep useful control counts for partial submissions and packs after a failed gate.
        for ordinal, cases in enumerate(parsed_packs, 1):
            if ordinal not in control_grades:
                control_grades[ordinal], errors = custody.rehearse_pack(cases, ordinal)
                issues.extend(errors)
        summary = {"packs": len(packs), "valid_files": valid_files, "errors": len(issues)}
        panels = [{"pack": ordinal, **control_grades[ordinal]} for ordinal in range(1, len(packs) + 1)]
        atomic_lines(filename, [{"schema": custody.SCHEMA, **summary, "pack_sha256": hashes, "controls": controls,
                                 "control_grades": panels, "issues": issues}])
    return summary


@dataclass(frozen=True)
class _Phase:
    cache: Path
    state: Path
    note: Path

    @property
    def receipt(self):
        return self.state / custody.RESTART_RECEIPT_FILE

    def state_files(self):
        seal = self.state / custody.SEAL_FILE
        checkpoint = self.state / custody.CHECKPOINT_FILE
        allowed = {seal, checkpoint, self.receipt, self.state / ".run.lock"}
        if self.state.exists():
            entries = set(self.state.iterdir())
            custody.check(entries <= allowed and all(path.is_file() and not path.is_symlink() for path in entries),
                          "The dry-state folder contains a conflicting artifact")
        custody.check(not checkpoint.exists() or seal.is_file(), "A saved dry checkpoint has lost its seal")
        custody.check(not self.receipt.exists() or checkpoint.is_file(), "A saved dry receipt has lost its checkpoint")
        custody.check(not self.note.exists() or self.note.is_file(), "A phase acceptance note must be a regular local file")
        return seal.is_file(), checkpoint.is_file()


def _independent_review(path, pack_sha256):
    custody.check(path.is_file() and not path.is_symlink(), "Supply the independent custodian's actual review file")
    raw = path.read_bytes()
    document = json.loads(raw)
    custody.check(isinstance(document, dict) and type(document.get("schema")) is int and document["schema"] == custody.SCHEMA
                  and document.get("accepted") is True and document.get("pack_sha256") == list(pack_sha256)
                  and isinstance(document.get("review"), str) and bool(document["review"].strip()),
                  "The independent review must accept the four current pack hashes and contain review notes")
    return sha256(raw).hexdigest()


def _phase_restart(packs, stage, purpose, pack_sha256, review_sha256):
    _, has_checkpoint = stage.state_files()
    args = {"packs": packs, "cache": stage.cache, "output": stage.state, "purpose": purpose}
    observed = custody.preflight("inspect", **args)
    custody.check(tuple(observed["pack_sha256"]) == pack_sha256, "A caller pack changed after independent review")
    note = {key: observed[key] for key in custody.VALIDATION_FIELDS}
    custody._bound_json(stage.note, {**note, "accepted": True, "review_sha256": review_sha256})
    if not has_checkpoint:
        first = custody.preflight("start", **args, validation=stage.note)
        custody.check(first["status"] == "stopped_after_first_dry_wave" and first["dry_assignments_completed"] == custody.WAVE_SIZES[0]
                      and (stage.state / custody.CHECKPOINT_FILE).is_file(), "The first dry wave did not leave a durable stop")
    resumed = custody.preflight("resume", **args, validation=stage.note)
    receipt = custody.load_receipt(stage.receipt)
    custody.check(resumed["status"] == "dry_restart_complete" and resumed["dry_assignments_completed"] == len(custody.SCHEDULE)
                  and receipt.receipt_sha256 == resumed["receipt_sha256"] and receipt.purpose == purpose
                  and receipt.pack_sha256 == pack_sha256, "The saved receipt differs from the verified dry restart")
    return receipt


def qualify(custody_root, independent_review, *, operator_root=funding.CANONICAL_ROOT):
    root = _local_root(custody_root, operator_root)
    paths = (*(root / name for name in PACK_DIRECTORIES),
             *(root / name for name in ("surrogate-cache", "surrogate-state", "surrogate-acceptance.json",
                                        "final-cache", "final-state", "final-acceptance.json")), independent_review)
    *packs, fixture_cache, fixture_state, fixture_note, final_cache, final_state, final_note, review = custody.private_paths(
        paths, protected=(custody.ROOT, operator_root))
    surrogate = _Phase(fixture_cache, fixture_state, fixture_note)
    final = _Phase(final_cache, final_state, final_note)
    with run_lock(root):
        fixture_sealed, _ = surrogate.state_files()
        final_sealed, _ = final.state_files()
        custody.check(review.is_file(), "Supply the independent custodian's actual review file")
        snapshot = custody.inspect_packs(packs, protected=(custody.ROOT, operator_root))
        reviewed = _independent_review(review, snapshot.pack_sha256)
        if not fixture_sealed and not surrogate.note.exists():
            assets.prepare_fixture(packs, surrogate.cache)
        synthesis_receipt = _phase_restart(packs, surrogate, assets.SYNTHESIS, snapshot.pack_sha256, reviewed)
        custody.check(_independent_review(review, snapshot.pack_sha256) == reviewed, "The independent review changed during qualification")
        if not final_sealed and not final.note.exists():
            assets.prepare_paid(packs, final.cache, surrogate.receipt, expect_receipt=synthesis_receipt.receipt_sha256,
                                operator_root=operator_root)
        else:
            fund = funding.open_funding(synthesis_receipt, operator_root=operator_root)
            assets.verify_funded_cache(snapshot, final.cache, fund)
        custody.check(_independent_review(review, snapshot.pack_sha256) == reviewed, "The independent review changed during qualification")
        final_receipt = _phase_restart(packs, final, assets.MEASURED, snapshot.pack_sha256, reviewed)
        custody.check(final_receipt.study_sha256 == synthesis_receipt.study_sha256, "The final restart differs from the synthesized study")
        custody.check(_independent_review(review, snapshot.pack_sha256) == reviewed, "The independent review changed during qualification")
        funding.open_funding(final_receipt, operator_root=operator_root)
    return {"stage": "qualified", "assignments": len(final_receipt.slots), "caller_assets": final_receipt.caller_asset_count,
            "study_sha256": final_receipt.study_sha256, "receipt_sha256": final_receipt.receipt_sha256,
            "receipt": custody.RESTART_RECEIPT_FILE}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    validation = sub.add_parser("validate", help="Write detailed private diagnostics without using providers")
    qualification = sub.add_parser("qualify", help="Dry restart, prepare prepaid caller audio, and dry restart with final WAVs")
    for command in (validation, qualification):
        command.add_argument("--custody-root", type=Path, required=True)
        command.add_argument("--operator-root", type=Path, default=funding.CANONICAL_ROOT)
    qualification.add_argument("--independent-review", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "validate":
            result = validate(args.custody_root, operator_root=args.operator_root)
            print(json.dumps(result))
            return 1 if result["errors"] else 0
        result = qualify(args.custody_root, args.independent_review, operator_root=args.operator_root)
        print(json.dumps(result))
        return 0
    except Exception as error:
        # Diagnostics may contain private filenames or values. Never echo exception messages here.
        print(json.dumps({"stage": args.action + "_rejected", "error_type": type(error).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
