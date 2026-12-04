"""Inventory historical evidence and back it up or restore it in private custody on this machine."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import tarfile


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE_DIR = ROOT / "docs/evidence"
BULK_SUFFIXES = frozenset({".flac", ".wav", ".zip", ".sqlite"})
KEEP_IN_REPO = frozenset({
    "docs/evidence/frozen-v2-policy-source.zip",
    "docs/evidence/readback-number-fidelity/r1-clean-756-drop.wav",
    "docs/evidence/readback-number-fidelity/offer-r1-clean.flac",
    "docs/evidence/readback-number-fidelity/offer-r2-clean.flac",
    "docs/evidence/readback-number-fidelity/offer-r3-clean.flac",
    "docs/evidence/readback-number-fidelity/slot-06-principal.flac",
    "docs/evidence/readback-number-fidelity/slot-06-offer.flac",
    "docs/evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/audio.flac",
    "docs/evidence/paired-luna-sizing-review/acoustic/direct-pcm-recordings.zip",
    "docs/evidence/sitting1/agent-card.wav",
    "docs/evidence/sitting1/agent-mobile.wav",
    "docs/evidence/sitting1/affirmative-11-clean.wav",
    "docs/evidence/sitting1/affirmative-14-clean.wav",
    "docs/evidence/natural-callers/dob-format-ab/dob-format-ab-01.zip",
})

BULK_ANCHORS = (
    "docs/evidence/natural-callers/names/wave-01/waveforms.zip",
    "docs/evidence/branching-voice-panel/public-voice-panel-v1-r1-card/bank.sqlite",
    "docs/evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r1-hinglish/caller/confirm.wav",
    "docs/evidence/spoken-receipts/corrected/audio.flac",
)


def has_bulk_evidence(root: Path = ROOT) -> bool:
    """Return True when the optional pre-freeze bulk binary archives are present on disk."""
    return all((Path(root) / rel).is_file() for rel in BULK_ANCHORS)
DEFAULT_BUNDLE_NAME = "voice-agent-battery-private-evidence.tar.gz"
PRIVATE_MANIFEST = "private-evidence-manifest.json"
PRIVATE_SCOPE = "private_archive_only"


def private_bulk_path(path):
    return (path.startswith("docs/evidence/") and Path(path).suffix.lower() in BULK_SUFFIXES
            and path not in KEEP_IN_REPO)


def require_private_destination(root):
    path = Path(root).resolve()
    if any((p / "docs/evidence/public-export-manifest.json").is_file() for p in (path, *path.parents)):
        raise ValueError("Historical bulk evidence belongs in the separate private provenance checkout")


def _file_sha256(path: Path) -> str:
    h = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _evidence_file_paths(root: Path, evidence_rel: str) -> list[Path]:
    base = root / evidence_rel
    if not base.is_dir():
        return []
    if (root / ".git").exists():
        try:
            raw = subprocess.check_output(
                ["git", "ls-files", "-z", evidence_rel],
                cwd=root,
                stderr=subprocess.DEVNULL,
            ).decode("utf-8", errors="replace")
            rels = sorted(r for r in raw.split("\0") if r)
            return [root / rel for rel in rels if (root / rel).is_file()]
        except (subprocess.SubprocessError, OSError):
            pass
    return sorted(
        (p for p in base.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(root).as_posix(),
    )


def inventory(root: Path = ROOT, *, evidence_rel: str = "docs/evidence",
              suffixes: frozenset[str] = BULK_SUFFIXES,
              keep_in_repo: frozenset[str] = KEEP_IN_REPO) -> dict:
    """List bulk binary evidence files under docs/evidence/ without modifying the repository."""
    files = []
    excluded_files = []
    by_ext: dict[str, dict[str, int]] = {}
    evidence_total_bytes = 0
    for path in _evidence_file_paths(root, evidence_rel):
        size = path.stat().st_size
        evidence_total_bytes += size
        ext = path.suffix.lower()
        if ext not in suffixes:
            continue
        rel = path.relative_to(root).as_posix()
        if rel in keep_in_repo:
            excluded_files.append({
                "path": rel,
                "bytes": size,
                "reason": "kept_in_repo_for_clean_clone_verification",
            })
            continue
        files.append({
            "path": rel,
            "bytes": size,
            "sha256": _file_sha256(path),
        })
        bucket = by_ext.setdefault(ext, {"count": 0, "bytes": 0})
        bucket["count"] += 1
        bucket["bytes"] += size
    total_bytes = sum(f["bytes"] for f in files)
    remaining_bytes = max(0, evidence_total_bytes - total_bytes)
    manifest_core = {"schema": 1, "evidence_root": evidence_rel, "files": files}
    manifest_sha = sha256(
        json.dumps(manifest_core, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    return {
        **manifest_core,
        "file_count": len(files),
        "total_bytes": total_bytes,
        "total_mib": round(total_bytes / (1024 * 1024), 2),
        "evidence_before_bytes": evidence_total_bytes,
        "evidence_before_mib": round(evidence_total_bytes / (1024 * 1024), 2),
        "evidence_after_bytes": remaining_bytes,
        "evidence_after_mib": round(remaining_bytes / (1024 * 1024), 2),
        "excluded_files": excluded_files,
        "by_extension": by_ext,
        "manifest_sha256": manifest_sha,
    }


def _deterministic_tarinfo(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo:
    tarinfo.uid = 0
    tarinfo.gid = 0
    tarinfo.uname = ""
    tarinfo.gname = ""
    tarinfo.mtime = 0
    return tarinfo


def pack_bundle(out_dir: Path, *, root: Path = ROOT, bundle_name: str = DEFAULT_BUNDLE_NAME) -> dict:
    """Create a local private backup. Its contents include unsanitized acquisition records."""
    require_private_destination(root)
    require_private_destination(out_dir)
    if Path(bundle_name).name != bundle_name:
        raise ValueError("Private backup filename must be local to the output directory")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = inventory(root)
    bundle_path = out_dir / bundle_name
    with tarfile.open(bundle_path, "w:gz", compresslevel=6) as archive:
        for entry in plan["files"]:
            src = root / entry["path"]
            archive.add(src, arcname=entry["path"], filter=_deterministic_tarinfo)
    bundle_meta = {
        **plan,
        "visibility": PRIVATE_SCOPE,
        "packed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "bundle_file": bundle_name,
        "bundle_bytes": bundle_path.stat().st_size,
        "bundle_sha256": _file_sha256(bundle_path),
    }
    manifest_path = out_dir / PRIVATE_MANIFEST
    manifest_path.write_text(json.dumps(bundle_meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    return bundle_meta


def _check_backup(bundle, manifest, staging=None):
    if manifest.get("visibility") != PRIVATE_SCOPE:
        raise ValueError("A private backup manifest is required")
    digest = _file_sha256(bundle)
    if digest != manifest["bundle_sha256"]:
        raise ValueError("Private backup SHA-256 mismatch")
    expected = {entry["path"]: entry for entry in manifest["files"]}
    if len(expected) != len(manifest["files"]):
        raise ValueError("Duplicate private manifest entry")
    if any(not private_bulk_path(name) or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
           or chr(92) in name or ":" in name for name in expected):
        raise ValueError("Private manifest includes a path outside its archive scope")
    seen = set()
    with tarfile.open(bundle, "r:gz") as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            if not member.isfile() or name not in expected or name in seen:
                raise ValueError("Unexpected or duplicate private backup member")
            if member.size != expected[name]["bytes"]:
                raise ValueError("Private backup member size differs")
            data = archive.extractfile(member).read()
            if sha256(data).hexdigest() != expected[name]["sha256"]:
                raise ValueError("Private backup member SHA-256 differs")
            if staging is not None:
                target = staging / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            seen.add(name)
    if seen != set(expected):
        raise ValueError("Private backup is incomplete")
    return {"verified": True, "visibility": PRIVATE_SCOPE, "file_count": len(seen), "bundle_sha256": digest}


def verify_bundle(bundle_dir: Path, *, manifest_name: str = PRIVATE_MANIFEST) -> dict:
    """Verify the private bundle and each member before any restoration."""
    bundle_dir = Path(bundle_dir)
    manifest = json.loads((bundle_dir / manifest_name).read_text(encoding="utf-8"))
    name = manifest["bundle_file"]
    if Path(name).name != name:
        raise ValueError("Expected a backup filename relative to its manifest")
    return _check_backup(bundle_dir / name, manifest)


def fetch_and_unpack(source: str, *, manifest_path: Path, dest_root: Path = ROOT) -> dict:
    """Restore a verified local backup to a private checkout, preserving any different existing files."""
    root = Path(dest_root).resolve()
    require_private_destination(root)
    if "://" in source:
        raise ValueError("Private evidence restoration accepts a local backup file")
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".private-restore-") as scratch:
        stage = Path(scratch)
        verified = _check_backup(Path(source).resolve(), manifest, stage)
        missing = []
        for rec in manifest["files"]:
            target = (root / rec["path"]).resolve()
            if root not in target.parents or (target.exists() and
                    (not target.is_file() or _file_sha256(target) != rec["sha256"])):
                raise ValueError("Restoration would replace a different file or leave the private directory")
            if not target.exists():
                missing.append((stage / rec["path"], target))
        for staged, target in missing:
            target.parent.mkdir(parents=True, exist_ok=True)
            staged.rename(target)
    return {"restored": verified["file_count"], "visibility": PRIVATE_SCOPE, "bundle_sha256": verified["bundle_sha256"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="Dry-run inventory of bulk docs/evidence/ FLAC/WAV/ZIP/SQLite files")
    mode.add_argument("--has-bulk", action="store_true", help="Print whether optional legacy bulk evidence binaries exist locally")
    mode.add_argument("--pack-private", dest="pack", action="store_true", help="Back up unredacted evidence locally for private custody")
    mode.add_argument("--verify", action="store_true", help="Verify an existing release bundle directory")
    mode.add_argument("--restore-private", dest="fetch", metavar="LOCAL_FILE", help="Restore a local private backup to the private checkout")
    parser.add_argument("--out", type=Path, default=ROOT / ".work/private-evidence",
                        help="Directory for packed bundle and manifest")
    parser.add_argument("--manifest", type=Path, help="Manifest JSON path for --fetch")
    args = parser.parse_args(argv)

    if args.has_bulk:
        present = has_bulk_evidence(ROOT)
        print(json.dumps({"has_bulk_evidence": present}))
        return 0 if present else 1
    if args.plan:
        plan = inventory(ROOT)
        print(json.dumps({
            "file_count": plan["file_count"],
            "visibility": PRIVATE_SCOPE,
            "total_bytes": plan["total_bytes"],
            "total_mib": plan["total_mib"],
            "evidence_before_mib": plan["evidence_before_mib"],
            "evidence_after_mib": plan["evidence_after_mib"],
            "excluded_files": plan["excluded_files"],
            "by_extension": plan["by_extension"],
            "manifest_sha256": plan["manifest_sha256"],
        }, indent=2))
        return 0
    if args.pack:
        meta = pack_bundle(args.out, root=ROOT)
        print(json.dumps({
            "packed": True,
            "visibility": PRIVATE_SCOPE,
            "bundle_file": meta["bundle_file"],
            "file_count": meta["file_count"],
            "bundle_mib": round(meta["bundle_bytes"] / (1024 * 1024), 2),
            "bundle_sha256": meta["bundle_sha256"],
        }, indent=2))
        return 0
    if args.verify:
        print(json.dumps(verify_bundle(args.out), indent=2))
        return 0
    manifest_path = args.manifest or (args.out / PRIVATE_MANIFEST)
    print(json.dumps(fetch_and_unpack(args.fetch, manifest_path=manifest_path, dest_root=ROOT), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
