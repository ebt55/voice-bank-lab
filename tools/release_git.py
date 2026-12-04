"""Read named Git trees and arbitrary object-store records without consulting the index or checkout."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import PurePosixPath
import re
import subprocess


def git(root, *args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", str(root), *args], stderr=subprocess.DEVNULL)


def commit_id(root, ref):
    result = git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40,64}", result):
        raise ValueError("Invalid source commit")
    return result


@dataclass(frozen=True)
class Entry:
    path: str
    oid: str
    size: int
    mode: str


def tree(root, ref):
    entries = []
    for line in git(root, "ls-tree", "-rlz", ref).split(b"\0"):
        if not line:
            continue
        header, name = line.split(b"\t", 1)
        mode, kind, oid, size = header.decode().split()
        path = name.decode("utf-8")
        rel = PurePosixPath(path)
        if (kind != "blob" or mode not in ("100644", "100755") or not rel.parts
                or rel.is_absolute() or ".." in rel.parts or ".git" in (p.lower() for p in rel.parts)
                or "\\" in path or ":" in path):
            raise ValueError("Unsupported source tree entry")
        entries.append(Entry(path, oid, int(size), mode))
    return entries


@contextmanager
def objects(root):
    """Read object payloads through one Git process, including packed and unreachable objects."""
    with subprocess.Popen(["git", "--no-replace-objects", "-C", str(root), "cat-file", "--batch"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        def read(oid):
            proc.stdin.write(oid.encode("ascii") + b"\n")
            proc.stdin.flush()
            checked_oid, kind, length = proc.stdout.readline().split()
            if checked_oid.decode() != oid:
                raise ValueError("Unexpected Git object identity")
            data = proc.stdout.read(int(length))
            if len(data) != int(length) or proc.stdout.read(1) != b"\n":
                raise ValueError("Truncated Git object payload")
            digest = hashlib.new("sha1" if len(oid) == 40 else "sha256")
            digest.update(kind + b" " + length + b"\0")
            digest.update(data)
            if digest.hexdigest() != oid:
                raise ValueError("Git object content does not match its identity")
            return kind.decode(), data
        try:
            yield read
        finally:
            proc.stdin.close()
