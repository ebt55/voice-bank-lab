"""Local fast-forward promotion checks using invented release repositories."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import launch, review_gate
from tools.export_public_repo import (
    PUBLIC_EXPORT_MANIFEST,
    PUBLIC_RELEASE_AUTHOR,
    PUBLIC_SNAPSHOT_EMAIL,
    PUBLIC_SNAPSHOT_SUBJECT,
    is_public_clean_export,
    promotion_message,
    snapshot_commit_id,
    verify_clean_export,
)
from tools.promote_public_export import GITHUB_API, main as promote_main, promote, verify_promotion, verify_retired_commits
from tools.release_git import commit_id, git


SNAPSHOT_TIME = 1796306700


def commit_environment():
    stamp = f"{SNAPSHOT_TIME} +0000"
    return dict(os.environ, GIT_AUTHOR_NAME=PUBLIC_RELEASE_AUTHOR, GIT_COMMITTER_NAME=PUBLIC_RELEASE_AUTHOR,
                GIT_AUTHOR_EMAIL=PUBLIC_SNAPSHOT_EMAIL, GIT_COMMITTER_EMAIL=PUBLIC_SNAPSHOT_EMAIL,
                GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)


def make_export(path: Path, *, new: bool, text: str = "New clean snapshot."):
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    manifest = path / PUBLIC_EXPORT_MANIFEST
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({
        "schema": "public-clean-export-v1", "mode": "clean_history_public_export", "source_commit": "a" * 40,
    }), encoding="utf-8")
    (path / ".gitignore").write_text(".venv/\n.work/\nweb/node_modules/\n", encoding="utf-8")
    (path / "README.md").write_text(text + "\n" if new else "Clean root.\n", encoding="utf-8")
    if new:
        executable = path / "verify.sh"
        executable.write_bytes(b"#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    else:
        (path / "retired.md").write_text("Older public record.\n", encoding="utf-8")
    git(path, "add", "--all")
    if new:
        git(path, "update-index", "--chmod=+x", "verify.sh")
        subprocess.run(["git", "-C", str(path), "-c", "commit.gpgsign=false", "-c", "i18n.commitEncoding=UTF-8",
                        "commit", "-qm", PUBLIC_SNAPSHOT_SUBJECT], check=True, capture_output=True,
                       env=commit_environment())
    else:
        git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "Clean fixture")
    if git(path, "status", "--porcelain"):
        raise AssertionError("The Git release fixture must start with a clean worktree")


def write_commit(path: Path, tree: str, parents: list[str], message: str):
    args = ["git", "-C", str(path), "-c", "commit.gpgsign=false", "commit-tree", tree]
    for parent in parents:
        args.extend(("-p", parent))
    return subprocess.run([*args, "-m", message], check=True, capture_output=True,
                          env=commit_environment()).stdout.decode().strip()


class PublicPromotionTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        parent = Path(scratch.name)
        self.base = parent / "base"
        self.snapshot = parent / "snapshot"
        self.out = parent / "promoted"
        make_export(self.base, new=False)
        make_export(self.snapshot, new=True)
        self.base_commit = commit_id(self.base, "HEAD")
        self.snapshot_commit = commit_id(self.snapshot, "HEAD")
        clean_root = patch("tools.export_public_repo.PUBLIC_CLEAN_ROOT", self.base_commit)
        clean_root.start()
        self.addCleanup(clean_root.stop)

    def promote_third_release(self):
        first = promote(self.base, self.snapshot, self.out, expected_base=self.base_commit)
        latest_snapshot = self.out.parent / "readme-update"
        latest = self.out.parent / "release-three"
        make_export(latest_snapshot, new=True, text="The reviewer video has a new link.")
        result = promote(self.out, latest_snapshot, latest, expected_base=first["promoted_head"])
        return latest, result

    def test_promoted_tree_has_exactly_one_parent_and_preserves_snapshot_modes(self):
        result = promote(self.base, self.snapshot, self.out, expected_base=self.base_commit)
        head = commit_id(self.out, "HEAD")
        snapshot_tree = git(self.snapshot, "rev-parse", "HEAD^{tree}").decode().strip()
        verified = verify_promotion(self.out, clean_root=self.base_commit, snapshot_tree=snapshot_tree)
        self.assertEqual(result["promoted_tree"], snapshot_tree)
        self.assertEqual(result["promoted_head"], head)
        self.assertEqual(verified["commit_count"], 2)
        self.assertEqual(git(self.out, "remote"), b"")
        self.assertEqual(git(self.out, "show", "-s", "--format=%an%n%P").decode().splitlines(),
                         ["Voice Bank Lab Release", self.base_commit])
        self.assertTrue(git(self.out, "ls-tree", "HEAD", "verify.sh").startswith(b"100755 blob"))
        self.assertFalse((self.out / "retired.md").exists())
        self.assertFalse((self.out / ".git/objects/info/alternates").exists())
        self.assertNotEqual(subprocess.run(
            ["git", "-C", str(self.out), "cat-file", "-e", self.snapshot_commit], capture_output=True,
        ).returncode, 0)
        self.assertEqual(verified["privacy_checks"]["tracked_worktree"]["flagged"], 0)
        self.assertEqual(verified["privacy_checks"]["all_git_objects"]["flagged"], 0)

    def test_refuses_wrong_base_and_dirty_snapshot_without_materializing_output(self):
        with self.assertRaisesRegex(ValueError, "supplied exact commit"):
            promote(self.base, self.snapshot, self.out, expected_base=self.snapshot_commit)
        (self.snapshot / "README.md").write_text("Uncommitted edit\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "clean working trees"):
            promote(self.base, self.snapshot, self.out, expected_base=self.base_commit)
        self.assertFalse(self.out.exists())
        self.assertEqual(commit_id(self.base, "HEAD"), self.base_commit)

    def test_refuses_unreachable_confidential_object_in_either_input(self):
        request = ("req_" + sha256(b"invented request reference for promotion").hexdigest()[:21]).encode()
        for path in (self.base, self.snapshot):
            with self.subTest(repo=path.name):
                with TemporaryDirectory() as isolated:
                    root = Path(isolated)
                    candidate = root / "candidate"
                    make_export(candidate, new=path == self.snapshot)
                    subprocess.run(["git", "-C", str(candidate), "hash-object", "-w", "--stdin"],
                                   input=request, check=True, capture_output=True)
                    base = candidate if path == self.base else self.base
                    snapshot = candidate if path == self.snapshot else self.snapshot
                    base_commit = commit_id(base, "HEAD")
                    with (patch("tools.export_public_repo.PUBLIC_CLEAN_ROOT", base_commit),
                          self.assertRaisesRegex(ValueError, "Public promotion privacy gate failed")):
                        promote(base, snapshot, self.out, expected_base=base_commit)
                    self.assertFalse(self.out.exists())

    def test_ordinary_clone_can_verify_three_linear_releases_with_its_origin(self):
        latest, result = self.promote_third_release()
        self.assertEqual(result["commit_count"], 3)
        self.assertEqual(result["clean_root"], self.base_commit)
        self.assertEqual(result["parent"], commit_id(self.out, "HEAD"))
        self.assertEqual(git(latest, "remote"), b"")
        clone = self.out.parent / "review-clone"
        bundle = self.out.parent / "release.bundle"
        git(latest, "bundle", "create", str(bundle), "refs/heads/main")
        git(self.out.parent, "clone", "-q", "--branch", "main", str(bundle), str(clone))
        git(clone, "remote", "set-url", "origin", "https://example.invalid/voice-bank-lab.git")
        python = clone / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True)
        python.touch()
        tsc = clone / "web/node_modules/typescript/bin/tsc"
        tsc.parent.mkdir(parents=True)
        tsc.touch()
        report = clone / ".work/review/summary.json"
        report.parent.mkdir(parents=True)
        report.write_text(json.dumps({
            "counts": {"planned": 1, "executed": 1, "passed": 1, "failed": 0, "skipped": 0, "pending": 0},
            "groups": [{"name": "python", "status": "passed", "exit": 0, "tests_run": 1}],
            "revision": commit_id(clone, "HEAD"),
        }), encoding="utf-8")

        commands = []
        run_command = subprocess.run

        def run(args, **options):
            if args[0] == str(python.resolve()):
                commands.append(args[1:])
                if args[1:] == ["-m", "tools.review_gate", "--prepare-history"]:
                    review_gate.prepare_history(fetch=True)
                return subprocess.CompletedProcess(args, 0)
            return run_command(args, **options)

        self.assertTrue(is_public_clean_export(clone))
        with (patch("tools.export_public_repo.PUBLIC_CLEAN_ROOT", self.base_commit),
              patch("tools.export_public_repo.subprocess.run", side_effect=run),
              patch("tools.review_gate.ROOT", clone),
              patch("tools.launch.ROOT", clone),
              patch("tools.launch.bootstrap", return_value=(str(python.resolve()), {})),
              patch.object(sys, "argv", ["tools/launch.py", "review"])):
            verified = verify_clean_export(clone)
            with self.assertRaises(SystemExit) as status:
                launch.main()
            self.assertEqual(status.exception.code, 0)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["commit_count"], 3)
        self.assertEqual(verified["configured_remotes"], 1)
        self.assertEqual(verified["invoking_privacy_checks"]["all_git_objects"]["flagged"], 0)
        self.assertIn(["-B", "-m", "tools.check_secrets", "--strict-public", "--git-objects"], commands)
        self.assertIn(["-m", "tools.review_gate", "--prepare-history"], commands)

    def test_verifier_rejects_unpinned_roots_and_unrelated_refs(self):
        promote(self.base, self.snapshot, self.out, expected_base=self.base_commit)
        with (patch("tools.export_public_repo.PUBLIC_CLEAN_ROOT", "0" * 40),
              self.assertRaisesRegex(ValueError, "linear chain from the approved clean root")):
            verify_clean_export(self.out)
        tree = git(self.out, "rev-parse", "HEAD^{tree}").decode().strip()
        unrelated = git(self.out, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit-tree", tree, "-m", "Unrelated fixture root").decode().strip()
        git(self.out, "update-ref", "refs/heads/unrelated", unrelated)
        with (patch("tools.export_public_repo.PUBLIC_CLEAN_ROOT", self.base_commit),
              self.assertRaisesRegex(ValueError, "linear chain from the approved clean root")):
            verify_clean_export(self.out)

    def test_verifier_rejects_merge_even_when_both_parents_are_approved(self):
        promote(self.base, self.snapshot, self.out, expected_base=self.base_commit)
        tip = commit_id(self.out, "HEAD")
        tree = git(self.out, "rev-parse", "HEAD^{tree}").decode().strip()
        merge = write_commit(self.out, tree, [tip, self.base_commit], "Fixture merge")
        git(self.out, "update-ref", "refs/heads/main", merge, tip)
        with self.assertRaisesRegex(ValueError, "linear chain from the approved clean root"):
            verify_clean_export(self.out)

    def test_verifier_rejects_direct_child_without_verified_tree_provenance(self):
        promote(self.base, self.snapshot, self.out, expected_base=self.base_commit)
        (self.out / "README.md").write_text("Unchecked local replacement.\n", encoding="utf-8")
        git(self.out, "add", "README.md")
        git(self.out, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--amend", "--no-edit", "-q")
        with (patch("tools.export_public_repo.PUBLIC_CLEAN_ROOT", self.base_commit),
              self.assertRaisesRegex(ValueError, "independently checked snapshot tree")):
            verify_clean_export(self.out)

    def test_verifier_rejects_tampered_snapshot_identity_in_intervening_commit(self):
        latest, result = self.promote_third_release()
        older_tree = git(self.out, "rev-parse", "HEAD^{tree}").decode().strip()
        bad_parent = write_commit(latest, older_tree, [self.base_commit], promotion_message("0" * 40, older_tree))
        current_tree = result["promoted_tree"]
        intact_receipt = promotion_message(snapshot_commit_id(current_tree, SNAPSHOT_TIME), current_tree)
        new_head = write_commit(latest, current_tree, [bad_parent], intact_receipt)
        git(latest, "update-ref", "refs/heads/main", new_head, result["promoted_head"])
        with self.assertRaisesRegex(ValueError, "independently checked snapshot tree"):
            verify_clean_export(latest)

    def test_invoking_verifier_scans_objects_before_running_candidate_commands(self):
        promote(self.base, self.snapshot, self.out, expected_base=self.base_commit)
        leaked = f"The account moved from {chr(36)}withheld to {chr(36)}26.54.".encode()
        subprocess.run(["git", "-C", str(self.out), "hash-object", "-w", "--stdin"],
                       input=leaked, check=True, capture_output=True)
        with (patch("tools.export_public_repo.PUBLIC_CLEAN_ROOT", self.base_commit),
              self.assertRaisesRegex(ValueError, "Invoking public verifier found private material")):
            verify_clean_export(self.out)


class FakeHost:
    """An invented public host: commit lookups by hash and a paged force-push activity feed."""

    def __init__(self, repository, commits, force_pushes=(), activity_status=200):
        self.repository = repository
        self.commits = dict(commits)
        self.force_pushes = list(force_pushes)
        self.activity_status = activity_status
        self.requests = []

    def __call__(self, url):
        self.requests.append(url)
        prefix = f"{GITHUB_API}/repos/{self.repository}/"
        if not url.startswith(prefix):
            return 404, b'{"message":"Not Found"}'
        rest = url[len(prefix):]
        if rest.startswith("activity?"):
            page = int(rest.rsplit("page=", 1)[1])
            rows = [{"activity_type": "force_push", "before": before, "after": "f" * 40}
                    for before in self.force_pushes]
            rows.append({"activity_type": "branch_creation", "before": "0" * 40, "after": "e" * 40})
            return self.activity_status, json.dumps(rows[(page - 1) * 100:page * 100]).encode()
        sha = rest.removeprefix("commits/")
        return self.commits.get(sha, 422), b"{}"


class RetiredCommitCheckTests(unittest.TestCase):
    repository = "example-owner/voice-bank-lab"

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.checkout = Path(scratch.name) / "delivered"
        make_export(self.checkout, new=False)
        self.tip = commit_id(self.checkout, "HEAD")
        self.replaced = sha256(b"invented commit replaced by a force push").hexdigest()[:40]

    def check(self, host, **options):
        return verify_retired_commits(self.checkout, repository=self.repository, fetch=host, **options)

    def test_passes_when_the_tip_is_served_and_replaced_commits_are_gone(self):
        for gone in (404, 422):
            with self.subTest(status=gone):
                host = FakeHost(self.repository, {self.tip: 200, self.replaced: gone}, [self.replaced])
                result = self.check(host)
                self.assertEqual(result["delivered_tip"], self.tip)
                self.assertEqual(result["retired_commit_statuses"], {self.replaced: gone})
                self.assertTrue(all(url.startswith(GITHUB_API) for url in host.requests))

    def test_refuses_while_the_host_still_serves_a_force_pushed_away_commit(self):
        host = FakeHost(self.repository, {self.tip: 200, self.replaced: 200}, [self.replaced])
        with self.assertRaisesRegex(ValueError, "still serves replaced commits: " + self.replaced):
            self.check(host)

    def test_explicit_retired_commit_is_checked_even_without_activity(self):
        host = FakeHost(self.repository, {self.tip: 200, self.replaced: 200})
        with self.assertRaisesRegex(ValueError, "still serves replaced commits"):
            self.check(host, retired=[self.replaced.upper()])
        with self.assertRaisesRegex(ValueError, "full hexadecimal hashes"):
            self.check(host, retired=[self.replaced[:7]])

    def test_tip_is_a_positive_control_so_a_wrong_repository_cannot_pass(self):
        host = FakeHost("someone-else/voice-bank-lab", {self.tip: 200}, [self.replaced])
        with self.assertRaisesRegex(ValueError, "delivered tip returned HTTP 404"):
            self.check(host)

    def test_rate_limits_and_server_errors_are_inconclusive_not_a_pass(self):
        host = FakeHost(self.repository, {self.tip: 200}, [self.replaced], activity_status=403)
        with self.assertRaisesRegex(ValueError, "activity feed returned HTTP 403"):
            self.check(host)
        host = FakeHost(self.repository, {self.tip: 200, self.replaced: 500}, [self.replaced])
        with self.assertRaisesRegex(ValueError, "inconclusive"):
            self.check(host)

    def test_delivered_history_cannot_be_listed_as_retired(self):
        host = FakeHost(self.repository, {self.tip: 200})
        with self.assertRaisesRegex(ValueError, "part of the delivered history"):
            self.check(host, retired=[self.tip])

    def test_nothing_to_check_is_inconclusive_until_old_commits_are_named(self):
        host = FakeHost(self.repository, {self.tip: 200, self.replaced: 404})
        with self.assertRaisesRegex(ValueError, "lists no replaced commits"):
            self.check(host)
        self.assertEqual(self.check(host, retired=[self.replaced])["retired_commit_statuses"], {self.replaced: 404})

    def test_activity_feed_pages_until_a_short_page(self):
        replaced = [sha256(str(i).encode()).hexdigest()[:40] for i in range(150)]
        host = FakeHost(self.repository, {self.tip: 200, **{sha: 404 for sha in replaced}}, replaced)
        result = self.check(host)
        self.assertEqual(result["retired_commits_checked"], 150)
        self.assertEqual(sum("activity?" in url for url in host.requests), 2)

    def test_command_line_promotion_still_requires_all_inputs(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            promote_main(["--base", str(self.checkout)])


if __name__ == "__main__":
    unittest.main()
