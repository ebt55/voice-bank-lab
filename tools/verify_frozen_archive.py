"""Verify frozen source against a local tag tarball or the shared runtime in a clean release."""

import argparse
import ast
from hashlib import sha256
import io
import json
from pathlib import Path, PurePosixPath
import tarfile
import zipfile


MANIFEST = "docs/evidence/frozen-source-manifest.json"
V2_SOURCE_ARCHIVE = "docs/evidence/frozen-v2-policy-source.zip"
SHARED = "b1bf0b533d5196d5e21990c524167c351c4a1797f528ee4c8b559e0f3d10ccf0"
V2_FROZEN = "27046570b0533ff12a2324e6b667aa5a8621ac35abe527326b2ce90acbbadf25"
CONTROLLER = "runner/paired_qualification.py"
ACQUISITION_CONTROLLER = "3119e0c1e5b974b5cb549ba1f56244d6891f5a44545f9f303910744ceb158324"
REVIEW_CONTROLLER = "5caa13005917ae0624c1d83097fab537c0e7da96b5c059cccdc30a9ddaf6635a"
FROZEN_COMMITS = {
    "v0-frozen": "f4f8eb3a5c0ffe69a2976c20078e6d8a8d0c0e6c",
    "v1-frozen": "f4f8eb3a5c0ffe69a2976c20078e6d8a8d0c0e6c",
    "v2-frozen": "0a44018f6e676fed8fb1b2c0f801a93ab077759f",
}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def file_hash(raw):
    return sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def v2_paths(paths):
    return sorted(p for p in paths if (p.startswith("tx_voice/") and p.endswith(".py")) or p == "runner/v2_eval.py")


def historical_file_map(root, ref, tag):
    from tools.release_git import tree, objects
    entries = {e.path: e for e in tree(root, ref)}
    with objects(root) as read:
        def data(name):
            return read(entries[name].oid)[1]
        admission = json.loads(data("docs/evidence/public-smoke-paired-luna-text-v1/admission.json"))
        names = {s for s in admission["profile"]["source_sha256_lf"]
                 if s != "agent/v1.py" and not s.startswith("agent/v1/")}
        names.update(s for s in entries if s.startswith(("agent/", "bank/", "battery/grader/", "battery/controls/"))
                     and s.endswith(".py") and s != "agent/v1.py" and not s.startswith("agent/v1/"))
        module = ast.parse(data(CONTROLLER))
        sources = next(ast.literal_eval(n.value) for n in module.body if isinstance(n, ast.Assign)
                       and any(isinstance(a, ast.Name) and a.id == "SOURCES" for a in n.targets))
        names.update(sources)
        names.update(s for s in entries if s.startswith("battery/audio/") and s.endswith(".py") and s.count("/") == 2)
        shared = {s: file_hash(data(s)) for s in sorted(names)}
        read_shared = {**shared, CONTROLLER: ACQUISITION_CONTROLLER}
        if len(shared) != 100 or shared[CONTROLLER] != REVIEW_CONTROLLER or digest(read_shared) != SHARED:
            raise ValueError("Frozen shared-runtime file set or canonical acquisition identity disagrees")
        v2 = {s: file_hash(data(s)) for s in v2_paths(entries)} if tag == "v2-frozen" else {}
        if v2 and digest(v2) != V2_FROZEN:
            raise ValueError("Frozen v2 code file set disagrees with the released aggregate")
        return shared, v2


def build(root, source, frozen_tags):
    from tools.release_git import tree, objects
    by_tag = {}
    shared = None
    for tag, expected in FROZEN_COMMITS.items():
        ref = frozen_tags[tag]
        if not ref or not ref.startswith(expected):
            raise ValueError("A frozen reference is missing or changed")
        if tag == "v1-frozen" and by_tag["v0-frozen"]["commit"] == ref:
            observed, v2 = shared, {}
        else:
            observed, v2 = historical_file_map(root, ref, tag)
        if shared is not None and observed != shared:
            raise ValueError("Shared source bytes differ across frozen tags")
        shared = observed
        by_tag[tag] = {"commit": ref, "additional_v2_files_lf_sha256": v2}
    entries = {e.path: e for e in tree(root, source)}
    with objects(root) as read:
        current = {s: file_hash(read(entries[s].oid)[1]) for s in v2_paths(entries)}
        if any(file_hash(read(entries[s].oid)[1]) != expected for s, expected in shared.items()):
            raise ValueError("Source revision changes a frozen shared-runtime file")
    return {
        "schema": 1, "source_commit": source, "shared_runtime_sha256": SHARED,
        "shared_files_lf_sha256": shared, "frozen_v2_code_sha256": V2_FROZEN,
        "release_v2_code_sha256": digest(current), "release_v2_files_lf_sha256": current, "tags": by_tag,
        "hash_rule": "File SHA-256 after CRLF to LF. The shared aggregate substitutes the original acquisition controller identity for the reviewed controller. The v2 aggregate covers tx_voice/*.py recursively and runner/v2_eval.py.",
    }


def historical_v2_source_archive(root, manifest):
    """The clean tree already contains all 100 common files. Ship the 12 historical v2-specific files."""
    from tools.release_git import tree, objects
    tag = manifest["tags"]["v2-frozen"]
    entries = {e.path: e for e in tree(root, tag["commit"])}
    out = io.BytesIO()
    with objects(root) as read, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, expected in sorted(tag["additional_v2_files_lf_sha256"].items()):
            raw = read(entries[name].oid)[1]
            if file_hash(raw) != expected:
                raise ValueError("Frozen v2 source bytes disagree")
            # Stored entries with fixed attributes give the same bytes across Windows and POSIX.
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, raw)
    return out.getvalue()


def check_included_v2_source(root, manifest):
    raw = (root / V2_SOURCE_ARCHIVE).read_bytes()
    info = manifest["included_frozen_v2_source"]
    if info["path"] != V2_SOURCE_ARCHIVE or sha256(raw).hexdigest() != info["sha256"]:
        raise ValueError("Included frozen v2 source archive differs")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        observed = {entry.filename: file_hash(archive.read(entry)) for entry in archive.infolist()}
        if (len(observed) != len(archive.infolist()) or digest(observed) != V2_FROZEN
                or observed != manifest["tags"]["v2-frozen"]["additional_v2_files_lf_sha256"]):
            raise ValueError("Included policy files disagree with the historical held-out v2 hash")
    return len(observed)


def verify_files(manifest, *, root=None, archive=None, tag=None):
    expected = dict(manifest["shared_files_lf_sha256"])
    shared_identity = {**expected, CONTROLLER: ACQUISITION_CONTROLLER}
    if (len(expected) != 100 or expected.get(CONTROLLER) != REVIEW_CONTROLLER or
            digest(shared_identity) != SHARED or manifest["shared_runtime_sha256"] != SHARED):
        raise ValueError("Invalid shared-runtime manifest")
    if archive is not None:
        frozen_tag = manifest["tags"][tag]
        additional = frozen_tag["additional_v2_files_lf_sha256"]
        if (frozen_tag["commit"] != FROZEN_COMMITS[tag] or (tag == "v2-frozen" and
                (digest(additional) != V2_FROZEN or manifest["frozen_v2_code_sha256"] != V2_FROZEN))):
            raise ValueError("Invalid frozen tag manifest")
        expected.update(additional)
        seen = {}
        with tarfile.open(archive, "r:*") as tar:
            for member in tar:
                parts = PurePosixPath(member.name).parts
                candidates = ("/".join(parts), "/".join(parts[1:]))
                name = next((p for p in candidates if p in expected), None)
                if name is None:
                    continue
                if not member.isfile() or name in seen:
                    raise ValueError("Duplicate or non-file frozen source member")
                seen[name] = file_hash(tar.extractfile(member).read())
    else:
        additional = manifest["release_v2_files_lf_sha256"]
        if digest(additional) != manifest["release_v2_code_sha256"]:
            raise ValueError("Invalid release v2 manifest")
        expected.update(additional)
        seen = {name: file_hash((root / name).read_bytes()) for name in expected}
    if expected != seen:
        raise ValueError("Frozen source verification failed")
    result = {"verified_files": len(seen), "tag": tag, "shared_runtime_sha256": manifest["shared_runtime_sha256"]}
    if archive is None:
        result["included_frozen_v2_files"] = check_included_v2_source(root, manifest)
        result["frozen_v2_code_sha256"] = V2_FROZEN
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path(MANIFEST))
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--tag", choices=FROZEN_COMMITS)
    args = parser.parse_args()
    if bool(args.archive) != bool(args.tag):
        parser.error("--archive and --tag go together")
    print(json.dumps(verify_files(json.loads(args.manifest.read_bytes()), root=Path.cwd(),
                                  archive=args.archive, tag=args.tag)))
