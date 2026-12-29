"""Build a deterministic, single-commit public candidate from an immutable private Git revision."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import unquote

from tools import check_secrets, public_privacy
from tools.package_evidence_release import private_bulk_path
from tools.release_git import git, commit_id, tree, objects
from tools import verify_frozen_archive as frozen


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_EXPORT_MANIFEST = Path("docs/evidence/public-export-manifest.json")
PRIVATE_ACQUISITION_COMMIT = "089b3bdd2c5d767f4c7af4edc461cbd5e330928a"
PUBLIC_CLEAN_ROOT = "71b7f58605f5566072cb4b566837538bcd72a215"
PUBLIC_RELEASE_AUTHOR = "Voice Bank Lab Release"
PUBLIC_SNAPSHOT_EMAIL = "release@voice-agent-battery.invalid"
PUBLIC_SNAPSHOT_SUBJECT = "Initial clean-history public export (Option B)"
PUBLIC_PROMOTION_SUBJECT = "Publish the reviewed Voice Bank Lab release"
EXPECTED_SHARED_RUNTIME = frozen.SHARED
PROVENANCE = {
    "history_commit": "f56a319d1be1371a91dbfc748c8d79899f419a3d",
    "acquisition_commit": PRIVATE_ACQUISITION_COMMIT,
    "evidence_seal_sha256": "3800279d65189625d5c20ec996d3bb1bb2e424b05fe3b7f5ed26b58a1bbb2c35",
    "original_controller_sha256": "3119e0c1e5b974b5cb549ba1f56244d6891f5a44545f9f303910744ceb158324",
    "review_controller_sha256": "5caa13005917ae0624c1d83097fab537c0e7da96b5c059cccdc30a9ddaf6635a",
    "shared_runtime_sha256": EXPECTED_SHARED_RUNTIME,
    "legacy_acquisition_shared_runtime_sha256": "2dcd32e7b1f5546f00582c003563cd6f09f910f7b1dc8023b725ee6eef360e3f",
    "cap_table_sha256": "fb25688dc9c982c806730a4f4b8b9367c6514af900832c3cc552e05b69b0f601",
    "sizing_rows_sha256": "7b72d4c053df21bc3a7fe90a3e59099b605981b21c143757120aa98680c04e6e",
}
FROZEN_TAGS = (*frozen.FROZEN_COMMITS, "v2.1", "v2.2")
RELEASE_TOOLS = ("tools/export_public_repo.py", "tools/public_privacy.py", "tools/check_secrets.py",
                 "tools/release_git.py", "tools/package_evidence_release.py", "tools/verify_frozen_archive.py")
MARKDOWN_LINK = re.compile(r"!?\[([^\]\n]+)\]\(([^)\n]+)\)")
HTML_REFERENCE = re.compile(r"""(?:href|src)=["']([^"']+)["']""")
PRIVATE_HISTORY_LINK = re.compile(
    r"https://github\.com/[^/]+/voice-agent-battery/(?:actions/runs|blob/[0-9a-f]{7,40}/)",
)
# Milestone notes stay public but move out of the reviewer's first view of docs/.
PUBLIC_RELOCATIONS = {
    "docs/DEV-READ.md": "docs/history/DEV-READ.md",
    "docs/M0-CHECKS.md": "docs/history/M0-CHECKS.md",
    "docs/REVIEWER-HANDOFF.md": "docs/history/REVIEWER-HANDOFF.md",
}
# Private operations logs and billing rule files left out of the public root. Links to them point at the named public page.
PUBLIC_OMISSIONS = {
    "HANDOFF.md": "docs/PUBLIC-RELEASE-PLAN.md",
    "docs/evidence/fresh-rerun/amendment-1.json": "docs/FRESH-RERUN.md",
    "docs/evidence/fresh-rerun/amendment-2.json": "docs/FRESH-RERUN.md",
    "docs/evidence/fresh-rerun/amendment-3.json": "docs/FRESH-RERUN.md",
    "docs/evidence/fresh-rerun/amendment-4.json": "docs/FRESH-RERUN.md",
    "docs/evidence/fresh-rerun/first-run-settlement.json": "docs/FRESH-RERUN.md",
}
# The rerun's spending limits and billing rules. Everything about running, grading and comparing the calls stays in the public plan.
RERUN_PLAN = "docs/evidence/fresh-rerun/preregistration.json"
WITHHELD = "Withheld from the public copy. See docs/FRESH-RERUN.md for what this section covers and for the SHA-256 of the complete file."
# The export removes this record's account readings, and its digest with them.
ACCOUNT_OPENING = "docs/evidence/natural-callers/deepgram-lifetime-opening.json"
DIGEST_WITHHELD = "Withheld from the public copy."
LINK_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def public_path(path: str) -> str:
    return PUBLIC_RELOCATIONS.get(path, path)


def _exported_target(path: str, target: str) -> str | None:
    """Return the rewritten relative target, or None when the link needs no change."""
    url, space, title = target.strip().partition(" ")
    if not url or url.startswith(("#", "/", "$", "{", "<")) or LINK_SCHEME.match(url):
        return None
    local, hash_mark, fragment = url.partition("#")
    if not local:
        return None
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), unquote(local)))
    omitted = PUBLIC_OMISSIONS.get(resolved)
    destination = omitted or public_path(resolved)
    here = posixpath.dirname(public_path(path))
    if destination == resolved and here == posixpath.dirname(path):
        return None
    rewritten = posixpath.relpath(destination, here or ".")
    if local.endswith("/") and not rewritten.endswith("/"):
        rewritten += "/"
    if hash_mark and not omitted:
        rewritten += "#" + fragment
    return rewritten + (space + title if space else "")


def relocate_links(text: str, path: str) -> str:
    """Point relative Markdown links at their exported locations after relocations and omissions."""
    def rewrite(match):
        target = _exported_target(path, match[2])
        if target is None:
            return match[0]
        start = match.start(2) - match.start(0)
        return match[0][:start] + target + ")"
    return MARKDOWN_LINK.sub(rewrite, text)


def stale_relocated_references(text: str, path: str) -> list[str]:
    """List HTML references that would point at a relocated or omitted document."""
    return [ref for ref in HTML_REFERENCE.findall(text) if _exported_target(path, ref) is not None
            and posixpath.normpath(posixpath.join(posixpath.dirname(path), unquote(ref.partition("#")[0])))
            in PUBLIC_RELOCATIONS.keys() | PUBLIC_OMISSIONS.keys()]


def is_public_clean_export(root: Path = ROOT) -> bool:
    root = Path(root)
    try:
        manifest = json.loads((root / PUBLIC_EXPORT_MANIFEST).read_bytes())
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict) or manifest.get("schema") != "public-clean-export-v1" or manifest.get("mode") != "clean_history_public_export":
        return False
    return subprocess.run(["git", "-C", str(root), "cat-file", "-e", PRIVATE_ACQUISITION_COMMIT + "^{commit}"],
                          capture_output=True).returncode != 0


def promotion_message(snapshot_commit: str, snapshot_tree: str) -> str:
    return (f"{PUBLIC_PROMOTION_SUBJECT}\n\nPublic-Snapshot-Commit: {snapshot_commit}\n"
            f"Public-Snapshot-Tree: {snapshot_tree}")


def snapshot_commit_id(snapshot_tree: str, timestamp: int) -> str:
    """Compute the standalone export identity from its tree and deterministic commit metadata."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot_tree):
        raise ValueError("Invalid public snapshot tree")
    identity = f"{PUBLIC_RELEASE_AUTHOR} <{PUBLIC_SNAPSHOT_EMAIL}> {timestamp} +0000"
    raw = (f"tree {snapshot_tree}\nauthor {identity}\ncommitter {identity}\n\n"
           f"{PUBLIC_SNAPSHOT_SUBJECT}\n").encode()
    digest = sha1 if len(snapshot_tree) == 40 else sha256
    return digest(b"commit " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def validate_public_history(checkout: Path, *, clean_root: str | None = None,
                            require_clean_root: bool = False) -> int:
    if git(checkout, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("Public verification requires complete Git history")
    head = commit_id(checkout, "HEAD")
    root = PUBLIC_CLEAN_ROOT if clean_root is None else clean_root
    lines = git(checkout, "rev-list", "--parents", "--topo-order", "--all").decode().splitlines()
    ancestry = [line.split() for line in lines]
    if ancestry == [[head]] and (not require_clean_root or head == root):
        return 1
    if (not ancestry or ancestry[0][0] != head or ancestry[-1] != [root]
            or any(child[1:] != [parent[0]] for child, parent in zip(ancestry, ancestry[1:]))):
        raise ValueError("Expected a standalone public root or a linear chain from the approved clean root")

    commits = {entry[0] for entry in ancestry}
    with objects(checkout) as read:
        for commit, _ in ancestry[:-1]:
            _, raw = read(commit)
            header, _, message = raw.partition(b"\n\n")
            fields = header.splitlines()
            snapshot_tree = fields[0].removeprefix(b"tree ").decode("ascii")
            committer = next((field for field in fields if field.startswith(b"committer ")), b"")
            stamp = re.search(rb" (\d+) \+0000$", committer)
            if stamp is None:
                raise ValueError("Promoted commit does not identify its independently checked snapshot tree")
            snapshot = snapshot_commit_id(snapshot_tree, int(stamp[1]))
            if snapshot in commits or message != promotion_message(snapshot, snapshot_tree).encode() + b"\n":
                raise ValueError("Promoted commit does not identify its independently checked snapshot tree")
    return len(ancestry)


def scrub_text_payload(text: str, *, ext: str, stats: dict) -> tuple[str, bool]:
    counts = Counter()
    updated = public_privacy.clean_text(text, ext, counts)
    for key, value in (+counts).items():
        stats[key] = stats.get(key, 0) + value
    return updated, updated != text


def scrub_zip_bytes(raw: bytes, stats: dict, *, depth=0) -> tuple[bytes, bool]:
    counts = Counter()
    result = public_privacy.clean_payload("archive.zip", raw, counts, depth=depth)
    for key, value in (+counts).items():
        stats[key] = stats.get(key, 0) + value
    return result, result != raw


def source_plan(root, source):
    rev = commit_id(root, source)
    entries = tree(root, rev)
    kept = [e for e in entries if not private_bulk_path(e.path)]
    private = {e.path: e for e in entries if private_bulk_path(e.path)}
    inventory = [[e.path, e.oid, e.size] for e in sorted(private.values(), key=lambda e: e.path)]
    return kept, private, {
        "schema": "public-clean-export-plan-v2", "source_commit": rev,
        "source_tree": git(root, "rev-parse", rev + "^{tree}").decode().strip(),
        "tracked_files_total": len(entries), "retained_source_files": len(kept),
        "private_bulk_files": len(private), "private_bulk_bytes": sum(e.size for e in private.values()),
        "private_inventory_sha256": frozen.digest(inventory),
        "private_inventory_hash_rule": "SHA-256 of compact sorted JSON rows [path, Git blob id, bytes] from the source tree.",
    }


def build_plan(root: Path = ROOT, *, source="HEAD") -> dict:
    return source_plan(Path(root), source)[2]


def remove_private_exhibit_links(text, path, private):
    def public_link(match):
        title, target = match.groups()
        local = unquote(target.split("#", 1)[0].strip("<>"))
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), local))
        if resolved not in private and not PRIVATE_HISTORY_LINK.match(target):
            return match[0]
        before = match.string[:match.start()].rstrip()
        after = match.string[match.end():].strip()
        # Reference lists can omit a private exhibit. Keep the wording of an inline link
        # when its label is part of a sentence, caption, or table cell.
        if not after and (not before or before.endswith((".", "!", "?"))):
            return ""
        return title

    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if "](" not in line:
            continue
        body = line.rstrip("\r\n")
        parts = body.split(" · ")
        updated = [MARKDOWN_LINK.sub(public_link, part) for part in parts]
        if updated != parts:
            remaining = [part.rstrip() for part in updated if part.strip()]
            if (len(remaining) > 1 and updated[0] != parts[0]
                    and updated[0].rstrip().endswith((".", "!", "?"))):
                remaining[:2] = [" ".join(remaining[:2])]
            lines[i] = " · ".join(remaining) + line[len(body):]
    return "".join(lines)


def public_plan(raw):
    plan = json.loads(raw)
    for name in ("money", "settlement"):
        if name in plan:
            plan[name] = WITHHELD
    return (json.dumps(plan, indent=1, ensure_ascii=False) + "\n").encode()


def public_opening(raw):
    return raw.replace(json.loads(raw)["opening_object_sha256"].encode(), DIGEST_WITHHELD.encode())


def public_document(path, raw, private):
    text = raw.decode("utf-8")
    if path == "AGENTS.md":
        return ("# Working agreements for the public review copy\n\n"
                "Keep previews on local files or loopback. The private provenance archive retains original "
                "history, frozen tags, private billing evidence and historical recordings. Run the offline "
                "checks in [the verification guide](docs/VERIFICATION.md). The published held-out material "
                "consists of the anonymous vectors and aggregates.\n").encode()
    if path == "STATUS.md":
        return (
            "# Release and hardening record\n\n"
            "The [release manifest](docs/evidence/public-export-manifest.json) identifies this source "
            "revision. The [benchmark register](docs/BENCHMARKS.md) ties the measured cohorts to their "
            "own revisions. The [verification guide](docs/VERIFICATION.md) gives the commands and prerequisites.\n\n"
            "## 29 December 2026 · Correction to the fresh-caller study\n\n"
            "The per-call input caps in the fresh-caller study were tighter than intended. The README published "
            "on 9 December gave the 172 v2.2 and 69 v0 input-cap stops, but did not say that, and its heading "
            "said the hardened release lost. The size of the gap is uncertain because the caps stopped v2.2 "
            "more often. They do not account for all of it. In the four scenario types where a cap stopped "
            "only 2 v0 and 4 v2.2 calls, v2.2 passed 119 of 430 graded calls and v0 156 of 432. That split "
            "was made after the results were seen, and the counts stay descriptive.\n\n"
            "The billing notes wrongly said that every posted charge was an exact provider match. Only wave 14 "
            "of 14 was. [Billing note](docs/COST.md)\n\n"
            "Three pages gave the wrong wave for two of the three calls that could not be graded. "
            "The pages now also say that both versions checked the spoken numbers. The README also says that GPT "
            "and Gemini models helped both to build this project and to write or correct the scripts.\n\n"
            "A rerun with larger caps, whose plan was locked privately on 9 December and is first published "
            "here, stopped in wave 9 of 14 when a project credential expired. By the private ledger, 1,115 of "
            "1,920 assignments were attempted. The other 805 were never run or have no usable outcome. No "
            "comparative result has been read or reported, and whether the partial run will be analysed is "
            "undecided. "
            "[How the cap was enforced](docs/FRESH-RESULTS.md#how-the-input-cap-was-enforced) "
            "· [Where the rerun stopped](docs/FRESH-RERUN.md)\n\n"
            "## 8 December 2026 · Fresh-caller study\n\n"
            "On 1,920 calls with independently written, synthesized callers, the released v2.2 "
            "(\x60503ee5aa…\x60) passed 157/480 clean and 140/480 with noise plus codec. Frozen v0 passed "
            "194 and 172. Every assignment was attempted once. Three infrastructure faults stay ungraded, so "
            "the pre-registered endpoint is void and the counts are descriptive. An independent "
            "implementation matched the official report on 225/225 checks per scorer. "
            "[Results](docs/FRESH-RESULTS.md) "
            "· [Evidence](docs/evidence/fresh-study/README.md) "
            "· [Study guide](docs/FRESH-STUDY.md)\n\n"
            "## 4 December 2026 · Eight-workflow Chrome panel and response time\n\n"
            "Forty-eight serial Chrome calls ran v2.2 at \x60503ee5aa…\x60 and frozen v0 on eight public "
            "workflows. In 16 matched trials per arm v2.2 passed 8 and v0 passed 4 after a documented "
            "caller-label correction. The original grader gave 4 and 2. The graders flagged 0 of 24 assessed "
            "writes. v2.2 began its first audible reply after a median 3.681 s and a nearest-rank p95 of "
            "5.561 s on 32/32 openings. v0 took 4.670 s and 9.120 s on 15/16. Ten live text scripts on the "
            "same code passed 9/10. "
            "[Panel](docs/evidence/release-qualification/README.md#the-eight-workflow-browser-panel) "
            "· [Timing](docs/BENCHMARKS.md#time-to-first-audible-reply) "
            "· [Text calls](docs/evidence/release-qualification/corrected-text.json)\n\n"
            "## 4 December 2026 · Amount checks and export privacy\n\n"
            "Offline regressions exercise malformed comma grouping in bank-authored offers and fees. "
            "The exporter covers balance ranges with an already withheld endpoint. Its privacy checks "
            "scan tracked files and the Git object store, including embedded archives. "
            "[Read-back tests](tests/test_currency_speech.py) · [Export tests](tests/test_public_export.py)\n\n"
            "## 3 December 2026 · Spoken currency and confirmation\n\n"
            "The renderer speaks rupees and paise for offers and receipts. Offline replay of two archived "
            "offers checked the correctly spoken amount and rejected the offer that said dollars. "
            "Regression tests also refuse a transcribed question as authorization and preserve the caller's "
            "name across acknowledgments. [Currency replay](docs/evidence/readback-number-fidelity/currency-replay.json) "
            "· [Bank and voice tests](tests/test_tx_voice.py)\n\n"
            "## 2 December 2026 · Consent and caller evidence\n\n"
            "Offline checks cover withdrawal during the consent hold, fallback names grounded in caller "
            "turns, and separate bank-change and handoff consent. The public development regrade joins "
            "bank changes to their own recorded authorization events. [Voice contracts](tx_voice/README.md) "
            "· [Per-action regrade](docs/evidence/public-mutation-regrade.json)\n\n"
            "## 1 December 2026 · v2.1 and v2.2\n\n"
            "V2.1 added checks for amount roles, complete identifiers and caller-supplied identity and "
            "one-time codes. V2.2 made the bank require a matching audit verdict and bound the audit wait "
            "to eight seconds. The v2.2 public text smoke passed 9/10. The first ten Chrome pairs gave "
            "v2.2 9/10 and v0 4/10. The other ten scheduled pairs were unrun. "
            "[Read-back and identity tests](tests/test_v21_safety.py) "
            "· [Text smoke evidence](docs/evidence/smoke-10-v22/summary.json) "
            "· [Chrome evidence](docs/evidence/chrome-misbehaving-benchmark-v22/summary.json)\n"
        ).encode()
    if path in {"HANDOFF.md", "docs/PUBLIC-RELEASE-PLAN.md"}:
        # These are private operations logs. Their public counterparts link to the actual reviewer entry points.
        base = "docs/" if "/" not in path else ""
        root = "../" if "/" in path else ""
        return (f"# Public release and verification\n\nThis review copy was generated from the "
                f"source revision in the [release manifest]({base}evidence/public-export-manifest.json). "
                f"The [results]({base}BENCHMARKS.md) and [verification guide]({base}VERIFICATION.md) "
                f"describe the runnable checks and the evidence available here.\n\n"
                f"The private provenance archive retains Git history, original acquisition journals, billing "
                f"readings and historical bulk recordings.\n\n## Compare the frozen source independently\n\n"
                f"The [frozen file manifest]({base}evidence/frozen-source-manifest.json) "
                f"identifies the files behind the held-out results. The [historical v2 source]"
                f"({base}evidence/frozen-v2-policy-source.zip) contains the original policy and runner. "
                f"Run \x60python -B -m tools.verify_frozen_archive\x60 to hash them and the common runtime. "
                f"Verify a separate local tag archive with "
                f"\x60python -B -m tools.verify_frozen_archive --tag v2-frozen --archive PATH_TO_LOCAL_TAR\x60. "
                f"The [project overview]({root}README.md) links the listening room and public development evidence.\n").encode()
    text = remove_private_exhibit_links(text, path, private)
    if path == "README.md":
        text += ("\n## Release provenance\n\nThis is a clean-history export. Its [source manifest]"
                 "(docs/evidence/public-export-manifest.json) records the committed input. Frozen code "
                 "identities are in the [file manifest](docs/evidence/frozen-source-manifest.json). "
                 "The [frozen v2 source](docs/evidence/frozen-v2-policy-source.zip) contains the policy and "
                 "runner used in its held-out comparison. "
                 "Historical bulk recordings, raw billing and original journals remain private. "
                 "The [verification guide](docs/VERIFICATION.md) lists the public checks.\n")
    return text.encode()


def _remove_readonly(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def destination(out_dir, root, force):
    dest = Path(out_dir).resolve()
    source = root.resolve()
    if dest == source or dest in source.parents or dest == source / ".work":
        raise ValueError("Unsafe export destination")
    if source in dest.parents and source / ".work" not in dest.parents:
        raise ValueError("Use a separate directory or a child of the ignored .work directory")
    if dest.exists() and any(dest.iterdir()):
        if not force:
            raise FileExistsError("Choose a new export directory or use --force for an existing clean export")
        if (not is_public_clean_export(dest) or git(dest, "remote").strip()
                or git(dest, "status", "--porcelain", "--untracked-files=normal").strip()):
            raise ValueError("Replacement requires an unmodified local clean export with no remotes")
    return dest


def _write(directory, name, data):
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _json(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def assemble(staged, root, source):
    kept, private, plan = source_plan(root, source)
    rev = plan["source_commit"]
    frozen_tags = {tag: commit_id(root, "refs/tags/" + tag) for tag in FROZEN_TAGS}
    if root == ROOT and (
        frozen_tags["v2.1"] != "d5abf77c7b1fbbf27defbe03dda3a98c4b263345" or
        frozen_tags["v2.2"] != "5017006497e706d5d01ff95301ebb2f4a9e088ef"
    ):
        raise ValueError("A release reference has moved")
    frozen_manifest = frozen.build(root, rev, frozen_tags)
    moved = PUBLIC_RELOCATIONS.keys() | PUBLIC_OMISSIONS.keys()
    if moved & frozen_manifest["shared_files_lf_sha256"].keys():
        raise ValueError("Frozen shared files keep their published paths")
    if set(PUBLIC_RELOCATIONS.values()) & {e.path for e in kept}:
        raise ValueError("A relocated public document would replace a source file")
    when = int(git(root, "show", "-s", "--format=%ct", rev).decode().strip())
    with objects(root) as read:
        payloads = {e.path: read(e.oid)[1] for e in kept}
    transformer = {path: frozen.file_hash((ROOT / path).read_bytes()) for path in RELEASE_TOOLS}
    if any(path in payloads and frozen.file_hash(payloads[path]) != h for path, h in transformer.items()):
        raise ValueError("Run the release tooling from the selected committed revision")
    known = public_privacy.source_values(payloads.items())
    counts = Counter()
    failed = Counter()
    for entry in kept:
        path = entry.path
        if path in PUBLIC_OMISSIONS:
            counts["private_documents_omitted"] += 1
            continue
        raw = payloads[path]
        if path.endswith(".md"):
            raw = relocate_links(public_document(path, raw, private).decode("utf-8"), path).encode()
        elif path == RERUN_PLAN:
            raw = public_plan(raw)
        elif path == ACCOUNT_OPENING:
            raw = public_opening(raw)
        elif path.endswith(".html") and stale_relocated_references(raw.decode("utf-8", "replace"), path):
            raise ValueError("Update the HTML link to a relocated document at " + path)
        changes = Counter()
        try:
            cleaned = public_privacy.clean_payload(path, raw, changes, known)
        except public_privacy.PrivacyError as exc:
            failed[str(exc)] += 1
            continue
        if path in frozen_manifest["shared_files_lf_sha256"] and cleaned != payloads[path]:
            raise ValueError("Public transformation would change frozen shared code at " + path)
        counts.update(changes)
        if cleaned != payloads[path]:
            counts["files_scrubbed"] += 1
        if path in PUBLIC_RELOCATIONS:
            counts["documents_relocated"] += 1
        _write(staged, public_path(path), cleaned)
        if entry.mode == "100755":
            (staged / public_path(path)).chmod(0o755)
    if failed:
        raise ValueError("Source contains unclassifiable records: " + str(dict(failed)))
    generated = {frozen.MANIFEST, frozen.V2_SOURCE_ARCHIVE, PUBLIC_EXPORT_MANIFEST.as_posix()}
    historical_sources = frozen.historical_v2_source_archive(root, frozen_manifest)
    frozen_manifest["included_frozen_v2_source"] = {
        "path": frozen.V2_SOURCE_ARCHIVE, "sha256": sha256(historical_sources).hexdigest()}
    _write(staged, frozen.V2_SOURCE_ARCHIVE, historical_sources)
    _write(staged, frozen.MANIFEST, _json(frozen_manifest))
    manifest = {
        "schema": "public-clean-export-v1", "mode": "clean_history_public_export",
        "source_commit": rev, "source_tree": plan["source_tree"],
        "export_tools_lf_sha256": transformer,
        "source_commit_utc": datetime.fromtimestamp(when, timezone.utc).isoformat(timespec="seconds"),
        "frozen_tags": frozen_tags, "provenance_pins": PROVENANCE,
        "runtime_note": "shared_runtime_sha256 identifies the immutable release runtime. legacy_acquisition_shared_runtime_sha256 identifies the earlier sizing controller and resource acquisition.",
        "frozen_source_manifest": frozen.MANIFEST,
        "frozen_relative_folder_label": {"file": public_privacy.FROZEN_RELATIVE_PATH,
            "lf_sha256": public_privacy.FROZEN_RELATIVE_PATH_FILE, "allowance": "one home-relative directory label, no account name or absolute path"},
        "relocated_documents": {source: target for source, target in sorted(PUBLIC_RELOCATIONS.items())
                                if source in payloads},
        "omitted_private_documents": sorted(source for source in PUBLIC_OMISSIONS if source in payloads),
        "historical_bulk": {"visibility": "private_archive_only", "files": plan["private_bulk_files"],
                            "bytes": plan["private_bulk_bytes"], "inventory_sha256": plan["private_inventory_sha256"],
                            "hash_rule": plan["private_inventory_hash_rule"]},
        "scrub_summary": dict(sorted((+counts).items())),
    }
    _write(staged, PUBLIC_EXPORT_MANIFEST, _json(manifest))
    expected_files = sorted({public_path(e.path) for e in kept if e.path not in PUBLIC_OMISSIONS} | generated)
    findings = {"tracked_worktree": check_secrets.report(
        *check_secrets.inspect_tree(staged, True, expected_files, known=known))}
    if findings["tracked_worktree"]["flagged"]:
        raise ValueError("Pre-commit privacy gate failed: " + json.dumps(findings))
    git(staged, "init", "-q", "-b", "main")
    git(staged, "-c", "core.autocrlf=false", "add", "--force", "--all")
    for entry in kept:
        if entry.mode == "100755" and entry.path not in PUBLIC_OMISSIONS:
            git(staged, "update-index", "--chmod=+x", "--", public_path(entry.path))
    date = str(when) + " +0000"
    env = dict(os.environ, GIT_AUTHOR_NAME=PUBLIC_RELEASE_AUTHOR, GIT_COMMITTER_NAME=PUBLIC_RELEASE_AUTHOR,
               GIT_AUTHOR_EMAIL=PUBLIC_SNAPSHOT_EMAIL, GIT_COMMITTER_EMAIL=PUBLIC_SNAPSHOT_EMAIL,
               GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    subprocess.run(["git", "-C", str(staged), "-c", "commit.gpgsign=false", "-c", "i18n.commitEncoding=UTF-8",
                    "commit", "-q", "-m", PUBLIC_SNAPSHOT_SUBJECT], check=True, capture_output=True, env=env)
    if git(staged, "remote").strip() or git(staged, "rev-list", "--all", "--count").strip() != b"1":
        raise ValueError("A newly staged release must have one commit and zero remotes")
    if sorted(git(staged, "ls-files", "-z").decode().split("\0")[:-1]) != expected_files:
        raise ValueError("Candidate Git tree omits materialized files")
    findings["all_git_objects"] = check_secrets.report(*check_secrets.inspect_objects(staged, known))
    if any(r["flagged"] for r in findings.values()):
        raise ValueError("Staged public privacy gate failed: " + json.dumps(findings))
    return {"source_commit": rev, "source_tree": plan["source_tree"], "commit_count": 1,
            "export_commit": commit_id(staged, "HEAD"), "scrub_summary": manifest["scrub_summary"],
            "privacy_checks": findings}


def export_clean_repo(out_dir, *, root=ROOT, force=False, source="HEAD"):
    root = Path(root).resolve()
    dest = destination(out_dir, root, force)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix="public-stage-") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        result = assemble(staged, root, source)
        if dest.exists():
            shutil.rmtree(dest, onexc=_remove_readonly)
        staged.rename(dest)
    return {"exported": True, **result}


def verify_clean_export(out_dir, *, source=None, source_root=ROOT):
    dest = Path(out_dir).resolve()
    if not is_public_clean_export(dest):
        raise ValueError("Expected an independent clean public export")
    commit_count = validate_public_history(dest)
    if git(dest, "status", "--porcelain", "--untracked-files=normal").strip():
        raise ValueError("The public checkout must be unmodified")
    manifest = json.loads((dest / PUBLIC_EXPORT_MANIFEST).read_bytes())
    if source is not None and manifest["source_commit"] != commit_id(source_root, source):
        raise ValueError("The candidate was generated from a different source revision")
    privacy_checks = check_secrets.public_report(dest)
    if any(result["flagged"] for result in privacy_checks.values()):
        raise ValueError("Invoking public verifier found private material: " + json.dumps(privacy_checks))
    venv = dest / ".venv"
    modules = dest / "web/node_modules"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if (not python.is_file() or venv.resolve().parent != dest or not (modules / "typescript/bin/tsc").is_file()
            or modules.resolve().parent != dest / "web"
            or any(not (modules / pkg).resolve().is_relative_to(modules.resolve()) for pkg in ("typescript", "next"))):
        raise ValueError("Install the candidate's .venv and web dependencies from its lockfile as described in docs/VERIFICATION.md")
    py = str(python)
    env = dict(os.environ, VIRTUAL_ENV=str(venv), PYTHONNOUSERSITE="1", PYTHONUTF8="1", NEXT_TELEMETRY_DISABLED="1")
    env.pop("PYTHONPATH", None)
    env.pop("NODE_PATH", None)
    env.pop("PYTHONHOME", None)
    checks: list[tuple[str, list[str]]] = [
        ("installed_python", [py, "-B", "-c",
            "from pathlib import Path; import sys, numpy, yaml; v=(Path.cwd()/'.venv').resolve(); "
            "assert Path(sys.prefix).resolve()==v and all(Path(m.__file__).resolve().is_relative_to(v) "
            "for m in (numpy,yaml)), 'Candidate-local dependencies required'"]),
        ("is_clean_export", [py, "-B", "-m", "tools.export_public_repo", "--is-clean-export"]),
        ("check_secrets_strict_public", [py, "-B", "-m", "tools.check_secrets", "--strict-public", "--git-objects"]),
        ("frozen_shared_files", [py, "-B", "-m", "tools.verify_frozen_archive"]),
        (
            "shared_runtime_sha256",
            [
                py,
                "-B",
                "-c",
                (
                    "from pathlib import Path; from runner.paired_qualification import frozen_profile; "
                    "fp = frozen_profile(Path('.')); "
                    f"assert fp['shared_runtime_sha256'] == {EXPECTED_SHARED_RUNTIME!r}, fp['shared_runtime_sha256']"
                ),
            ],
        ),
        ("recompute_heldout_stats", [py, "-B", "-m", "tools.recompute_heldout_stats", "--check"]),
        ("audit_public_readbacks", [py, "-B", "-m", "tools.audit_public_readbacks", "--check"]),
        ("build_showcase_assets", [py, "-B", "-m", "tools.build_showcase_assets", "--check"]),
        ("check_readback_fidelity", [py, "-B", "-m", "tools.check_readback_fidelity", "--check"]),
        ("paired_dev_text_review", [py, "-B", "-m", "runner.paired_dev_text", "review"]),
        ("v2_eval_dev_r1_review", [py, "-B", "-m", "runner.v2_eval", "dev-text", "--review", "--batch", "dev-140-text-v2"]),
        ("v2_eval_dev_r2_review", [py, "-B", "-m", "runner.v2_eval", "dev-text", "--review", "--batch", "dev-140-text-v2-r2"]),
        ("v2_chrome_w2_check", [py, "-B", "-m", "tools.v2_chrome_benchmark", "--check"]),
        (
            "v2_chrome_v22_check",
            [
                py,
                "-B",
                "-m",
                "tools.v2_chrome_benchmark",
                "--check",
                "--summary-out",
                "docs/evidence/chrome-misbehaving-benchmark-v22/summary.json",
                "--slots-out",
                "docs/evidence/chrome-misbehaving-benchmark-v22/slots.json",
            ],
        ),
        ("public_pair_smoke_check", [py, "-B", "-m", "tools.public_pair_report", "--suite", "smoke", "--check"]),
        ("v2_live_demo_script", [py, "-B", "-m", "tools.v2_live_demo", "--print-script"]),
        ("v2_live_demo_room_noise", [py, "-B", "-m", "tools.v2_live_demo", "--room-noise-check"]),
        ("v2_live_demo_dry_run", [py, "-B", "-m", "tools.v2_live_demo", "--dry-run"]),
    ]

    checks.append(("review_gate", [py, "-B", "-m", "tools.review_gate", "--frontend", str(dest / "web")]))
    results = []
    for name, command in checks:
        proc = subprocess.run(command, cwd=dest, env=env, capture_output=True)
        if proc.returncode:
            raise RuntimeError(f"Public verifier {name} failed (exit {proc.returncode}). Run that check inside the candidate for details.")
        results.append(name)
    review = json.loads((dest / ".work/review/summary.json").read_bytes())
    groups = review["groups"]
    states = Counter(group["status"] for group in groups)
    counts = {"planned": len(groups), "executed": states["passed"] + states["failed"],
              "passed": states["passed"], "failed": states["failed"], "skipped": states["skipped"], "pending": 0}
    if (counts != review["counts"] or review["revision"] != commit_id(dest, "HEAD") or counts["failed"]
            or not counts["executed"] or any(g["exit"] != (None if g["status"] == "skipped" else 0) for g in groups)):
        raise RuntimeError("Incomplete or inconsistent review gate summary")
    skipped = [g["name"] for g in groups if g["status"] == "skipped"]
    return {"verified": True, "source_commit": manifest["source_commit"], "export_commit": commit_id(dest, "HEAD"),
            "commit_count": commit_count, "invoking_privacy_checks": privacy_checks,
            "configured_remotes": len(git(dest, "remote").splitlines()),
            "checks_passed": len(results), "checks": results, "review_group_counts": counts,
            "core_python_tests": next(g["tests_run"] for g in groups if g["name"] == "python"),
            "review_groups_skipped": skipped}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--is-clean-export", action="store_true")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--source", help="Source commit or ref resolved once, default HEAD when staging")
    parser.add_argument("--out", type=Path, help="Staging destination or an existing candidate to verify")
    parser.add_argument("--force", action="store_true", help="Replace a previous unmodified local candidate")
    parser.add_argument("--verify", action="store_true", help="Run offline checks using the candidate's installed dependencies")
    args = parser.parse_args(argv)
    if args.is_clean_export:
        clean = is_public_clean_export(ROOT)
        print(json.dumps({"is_public_clean_export": clean}))
        return 0 if clean else 1
    if args.plan:
        print(json.dumps(build_plan(ROOT, source=args.source or "HEAD"), indent=2))
        return 0
    if args.out is None:
        args.out = ROOT if args.verify and is_public_clean_export(ROOT) else ROOT / ".work/public-export"
    make = args.force or not (args.out / ".git").exists()
    if not make and not args.verify:
        raise ValueError("An export already exists. Choose a new directory, --verify or --force")
    exported = export_clean_repo(args.out, source=args.source or "HEAD", force=args.force) if make else None
    verified = verify_clean_export(args.out, source=args.source) if args.verify else None
    print(json.dumps({"exported": exported, "verified": verified}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
