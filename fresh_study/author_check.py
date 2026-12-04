"""Check one assigned fresh caller pack locally and save its private diagnostics."""

import argparse
from collections import Counter
import json
from pathlib import Path

from fresh_study import custody, operator
from runner.budget import atomic_lines
from runner.journal import run_lock


PACKS = ("a", "b", "c", "d")


def _case_issues(cases, ordinal):
    if not cases:
        return
    namespace, _ = custody.LAYOUT[ordinal - 1]
    public = [case for split in ("dev", "smoke")
              for case in custody.load_pack(custody.ROOT / "battery/scenarios" / split, split)]
    public_ids = {case["id"] for case in public}
    public_dialogues = {custody._dialogue_digest(case) for case in public}
    inventory = [(name, case, custody._dialogue_digest(case)) for name, case in cases]
    repeats = Counter(dialogue for _, _, dialogue in inventory)
    for name, case, dialogue in inventory:
        file = {"pack": ordinal, "file": name}
        identifier = case["id"]
        if not identifier.startswith(namespace) or identifier == namespace or identifier in public_ids:
            yield {**file, "reason": "Incorrect namespace or repeated scenario ID"}
        if repeats[dialogue] > 1 or dialogue in public_dialogues:
            yield {**file, "reason": "A complete caller dialogue is repeated"}


def check_pack(custody_root, pack):
    custody.check(pack in PACKS, "Select one assigned pack")
    ordinal = PACKS.index(pack) + 1
    operator_root = operator.funding.CANONICAL_ROOT
    root = operator._local_root(custody_root, operator_root)
    selected, diagnostics = custody.private_paths((root / operator.PACK_DIRECTORIES[ordinal - 1], root / "diagnostics"),
                                                  protected=(custody.ROOT, operator_root))
    output = diagnostics / f"pack-{pack}-validation.json"
    lock_directory, = custody.private_paths((diagnostics / f".pack-{pack}-validation-lock",),
                                           protected=(custody.ROOT, operator_root))
    lock = lock_directory / ".run.lock"
    custody.check(lock_directory.parent == diagnostics and (not lock_directory.exists() or lock_directory.is_dir())
                  and not lock.is_symlink() and (not lock.exists() or lock.is_file()), "Use a regular local pack lock")
    custody.check(not output.is_symlink() and (not output.exists() or output.is_file()), "Use a regular local diagnostics file")
    with run_lock(lock_directory):
        _, issues, total, cases = operator._pack_issues(selected, ordinal, include_cases=True)
        issues.extend(_case_issues(cases, ordinal))
        control_grades, rehearsal_issues = custody.rehearse_pack(cases, ordinal)
        issues.extend(rehearsal_issues)
        invalid = {issue["file"] for issue in issues}
        summary = {"passed": sum(name not in invalid for name, _ in cases), "total": total, "errors": len(issues)}
        atomic_lines(output, [{"schema": custody.SCHEMA, "pack": pack, "expected": sum(custody.PACK_COUNTS.values()),
                               **summary, "control_grades": control_grades, "issues": issues}])
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--custody-root", type=Path, required=True)
    parser.add_argument("--pack", choices=PACKS, required=True)
    args = parser.parse_args(argv)
    try:
        summary = check_pack(args.custody_root, args.pack)
    except Exception:
        # Diagnostics can contain author text and local paths.
        print(json.dumps({"passed": 0, "total": 0, "errors": 1}))
        return 2
    print(json.dumps(summary))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
