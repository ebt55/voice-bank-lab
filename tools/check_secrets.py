"""Inspect tracked release files and optionally every Git object. Report only counts and object identities."""

import argparse
from collections import Counter
import gzip
from pathlib import Path
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import public_privacy as privacy
from tools.release_git import git, tree, objects


ENFORCED_PREFIXES = (
    "web/public/", "docs/evidence/heldout-", "docs/evidence/dev-140-",
    "docs/evidence/chrome-misbehaving-benchmark", "docs/evidence/readback-number-fidelity/",
    "docs/evidence/smoke-10-v22/", "docs/evidence/prefreeze-canary/",
    # Public exports relocate milestone notes here. They keep the strict document checks.
    "docs/history/",
)
ENFORCED_DOCS = {
    "docs/BENCHMARKS.md", "docs/VERIFICATION.md", "docs/REVIEWER-HANDOFF.md",
    "docs/PUBLIC-RELEASE-PLAN.md", "docs/listen.html",
}
LEGACY_FIELDS = re.compile(
    r'remaining_ledger_balances|project_fingerprint|"(?:api_total_usd|balances_usd|balance_before_nusd|'
    r'balance_after_nusd|opening_total_usd|closing_total_usd)"|\breq_[A-Za-z0-9]{12,}\b'
)
LEGACY_HOME = re.compile(r"(?i)(?:\b[a-z]:(?:\\{1,2}|/)users(?:\\{1,2}|/)|/(?:users|home)/)[\w.-]+")


def private_tree_finding(entry, raw):
    """Historical evidence stays private. Apply its established baseline gate on the private branch."""
    path = Path(entry)
    if path.name == ".env" or (path.name.startswith(".env.") and path.name != ".env.example"):
        return Counter(environment_file=1)
    if path.suffix in privacy.MEDIA | privacy.PRIVATE_BULK_SUFFIXES | {".zip"}:
        return Counter()
    if path.suffix == ".gz":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            return Counter(unreadable_gzip=1)
    text = raw.decode("utf-8", errors="replace")
    root_doc = "/" not in entry and path.suffix == ".md"
    public_doc = entry.startswith(("docs/", "web/public/")) or root_doc
    enforced = root_doc or entry.startswith(ENFORCED_PREFIXES) or entry in ENFORCED_DOCS
    if privacy.CREDENTIALS.search(text):
        return Counter(credential_material=1)
    path_pattern = privacy.WORKSTATION if enforced else LEGACY_HOME
    if public_doc and path_pattern.search(text):
        return Counter(paths_redacted=1)
    if public_doc and enforced and LEGACY_FIELDS.search(text):
        return Counter(private_metadata=1)
    return Counter()


def inspect_tree(root, strict_public, file_list=None, known=None):
    paths = (file_list if file_list is not None else git(root, "ls-files", "-z").decode().split("\0"))
    problems = {}
    screened = 0
    for name in filter(None, paths):
        path = root / name
        if path.is_symlink() or not path.is_file():
            problems[name] = Counter(unavailable_tracked_file=1)
            continue
        raw = path.read_bytes()
        found = privacy.findings(name, raw, known) if strict_public else private_tree_finding(name, raw)
        screened += 1
        if found:
            problems[name] = found
    return screened, problems


def inspect_objects(root, known=None):
    # --batch-all-objects also enumerates unreachable and packed records. rev-list HEAD does not.
    names = {entry.oid: entry.path for entry in tree(root, "HEAD")}
    listing = git(root, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").decode().splitlines()
    problems = {}
    with objects(root) as read:
        for oid in listing:
            kind, raw = read(oid)
            if kind == "tree":
                # Names are UTF-8. Object IDs in a Git tree are raw hash bytes.
                offset = 0
                pieces = []
                while offset < len(raw):
                    end = raw.index(b"\0", offset)
                    pieces.append(raw[offset:end].split(b" ", 1)[1])
                    offset = end + 1 + len(oid) // 2
                raw = b"\n".join(pieces)
            name = names.get(oid, "") if kind == "blob" else ""
            found = privacy.findings(name, raw, known)
            if found:
                problems[oid] = found
    return len(listing), problems


def find_problems(strict_public=False, file_list=None):
    return list(inspect_tree(Path.cwd(), strict_public, file_list)[1])


def report(scanned, problems):
    counts = Counter()
    for issues in problems.values():
        counts.update(issues)
    return {"screened": scanned, "flagged": len(problems), "classes": dict(sorted(counts.items()))}


def public_report(root):
    return {
        "tracked_worktree": report(*inspect_tree(root, True)),
        "all_git_objects": report(*inspect_objects(root)),
    }


def scan(strict_public=None, file_list=None, *, git_objects=False):
    import json
    if strict_public is None:
        strict_public = "--strict-public" in sys.argv[1:]
    root = Path.cwd()
    result = {"tracked_worktree": report(*inspect_tree(root, strict_public, file_list))}
    if git_objects:
        result["all_git_objects"] = report(*inspect_objects(root))
    print(json.dumps(result, sort_keys=True))
    return int(any(row["flagged"] for row in result.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict-public", action="store_true")
    parser.add_argument("--git-objects", action="store_true", help="Also inspect all object-store records")
    args = parser.parse_args()
    if args.git_objects and not args.strict_public:
        parser.error("--git-objects requires --strict-public")
    raise SystemExit(scan(args.strict_public, git_objects=args.git_objects))
