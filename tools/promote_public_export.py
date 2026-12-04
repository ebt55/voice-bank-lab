"""Create a local fast-forward from a verified clean public root to a new clean snapshot."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from tools import check_secrets
from tools.export_public_repo import (
    PUBLIC_RELEASE_AUTHOR,
    is_public_clean_export,
    promotion_message,
    snapshot_commit_id,
    validate_public_history,
)
from tools.release_git import commit_id, git


def privacy_checks(checkout: Path) -> dict:
    checks = check_secrets.public_report(checkout)
    if any(row["flagged"] for row in checks.values()):
        raise ValueError("Public promotion privacy gate failed: " + json.dumps(checks, sort_keys=True))
    return checks


def check_checkout(checkout: Path):
    if not is_public_clean_export(checkout):
        raise ValueError("Expected an independent clean public export")
    if git(checkout, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("Public promotion requires complete Git history")
    if git(checkout, "status", "--porcelain", "--untracked-files=normal").strip():
        raise ValueError("Public promotion inputs and result must have clean working trees")


def verify_promotion(checkout: Path, *, clean_root: str, snapshot_tree: str,
                     expected_parent: str | None = None) -> dict:
    check_checkout(checkout)
    head = commit_id(checkout, "HEAD")
    count = validate_public_history(checkout, clean_root=clean_root, require_clean_root=True)
    if count < 2:
        raise ValueError("Expected at least one promotion after the clean root")
    parent = commit_id(checkout, "HEAD^")
    if expected_parent is not None and parent != expected_parent:
        raise ValueError("Promoted HEAD is not a direct child of the pinned public tip")
    if git(checkout, "rev-parse", "HEAD^{tree}").decode().strip() != snapshot_tree:
        raise ValueError("Promoted HEAD tree differs from the verified snapshot")
    if git(checkout, "remote").strip():
        raise ValueError("A locally promoted release must have zero remotes")
    return {"clean_root": clean_root, "parent": parent, "promoted_head": head, "promoted_tree": snapshot_tree,
            "commit_count": count, "privacy_checks": privacy_checks(checkout)}


def promote(base: Path, snapshot: Path, out: Path, *, expected_base: str) -> dict:
    base, snapshot, destination = (Path(path).resolve() for path in (base, snapshot, out))
    if destination.exists() or any(root in destination.parents for root in (base, snapshot)):
        raise ValueError("Choose a new destination outside both input checkouts")

    check_checkout(base)
    check_checkout(snapshot)
    base_head = commit_id(base, "HEAD")
    if base_head != expected_base:
        raise ValueError("Current public tip differs from the supplied exact commit")
    base_count = validate_public_history(base, require_clean_root=True)
    clean_root = git(base, "rev-list", "--max-parents=0", "HEAD").decode().strip()
    if validate_public_history(snapshot) != 1:
        raise ValueError("Promotion requires a standalone single-commit snapshot")
    snapshot_head = commit_id(snapshot, "HEAD")
    snapshot_tree = git(snapshot, "rev-parse", "HEAD^{tree}").decode().strip()
    timestamp = int(git(snapshot, "show", "-s", "--format=%ct", snapshot_head).decode().strip())
    if snapshot_commit_id(snapshot_tree, timestamp) != snapshot_head:
        raise ValueError("Standalone snapshot commit metadata differs from the release exporter")
    if snapshot_tree == git(base, "rev-parse", "HEAD^{tree}").decode().strip():
        raise ValueError("The new snapshot already matches the public tip")
    run_checks = {"clean_root": privacy_checks(base), "snapshot": privacy_checks(snapshot)}
    object_format = git(base, "rev-parse", "--show-object-format").decode().strip()
    if git(snapshot, "rev-parse", "--show-object-format").decode().strip() != object_format:
        raise ValueError("The inputs use different Git object formats")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="public-promotion-") as temporary:
        folder = Path(temporary)
        bridge = folder / "bridge.git"
        git(folder, "init", "--bare", "-q", "-b", "main", "--object-format=" + object_format, str(bridge))
        # Only the temporary bridge reads from the two preflighted object stores.
        stores = [
            Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects")
                 .decode().strip()).as_posix()
            for checkout in (base, snapshot)
        ]
        (bridge / "objects/info/alternates").write_bytes(("\n".join(stores) + "\n").encode())
        stamp = f"{timestamp} +0000"
        env = dict(os.environ, GIT_AUTHOR_NAME=PUBLIC_RELEASE_AUTHOR, GIT_COMMITTER_NAME=PUBLIC_RELEASE_AUTHOR,
                   GIT_AUTHOR_EMAIL="release@voice-bank-lab.invalid", GIT_COMMITTER_EMAIL="release@voice-bank-lab.invalid",
                   GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        commit = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(bridge), "-c", "commit.gpgsign=false",
             "commit-tree", snapshot_tree, "-p", base_head, "-m", promotion_message(snapshot_head, snapshot_tree)],
            env=env, check=True, capture_output=True,
        ).stdout.decode().strip()
        git(bridge, "update-ref", "refs/heads/main", commit)
        bundle = folder / "clean-history.bundle"
        git(bridge, "bundle", "create", str(bundle), "refs/heads/main")

        staged = folder / "promoted"
        git(folder, "clone", "-q", "--no-tags", "--single-branch", "--branch", "main", str(bundle), str(staged))
        git(staged, "remote", "remove", "origin")
        if (staged / ".git/objects/info/alternates").exists():
            raise ValueError("The promoted repository must carry its own Git objects")
        verified = verify_promotion(staged, clean_root=clean_root, snapshot_tree=snapshot_tree, expected_parent=base_head)
        if verified["promoted_head"] != commit or verified["commit_count"] != base_count + 1:
            raise ValueError("Promoted checkout differs from the generated release commit")
        staged.rename(destination)
    return {**verified, "snapshot_commit": snapshot_head, "input_privacy_checks": run_checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True, help="Local copy of the current clean public release")
    parser.add_argument("--base-commit", required=True, help="Exact current public main commit")
    parser.add_argument("--snapshot", type=Path, required=True, help="New independently checked one-commit export")
    parser.add_argument("--out", type=Path, required=True, help="New local directory for normal fast-forward delivery")
    args = parser.parse_args()
    print(json.dumps(promote(args.base, args.snapshot, args.out, expected_base=args.base_commit), indent=2))


if __name__ == "__main__":
    main()
