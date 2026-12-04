"""Resolve a working Node binary and show its diagnostics if a media probe fails."""

from functools import lru_cache
import json
import os
from pathlib import Path
import shutil
import subprocess


@lru_cache(maxsize=1)
def node_binary():
    explicit = os.environ.get("NODE_BINARY")
    candidates = [explicit] if explicit else [shutil.which("node.exe" if os.name == "nt" else "node")]
    if os.name == "nt" and not explicit:
        base = os.environ.get("ProgramFiles")
        if base:
            candidates.append(str(Path(base) / "nodejs" / "node.exe"))
    failures = []
    for candidate in dict.fromkeys(filter(None, candidates)):
        try:
            version = subprocess.run([candidate, "-p", "JSON.stringify(process.versions.node)"],
                                     capture_output=True, text=True, timeout=10)
            value = json.loads(version.stdout) if version.returncode == 0 and version.stdout.strip() else None
            if isinstance(value, str) and tuple(map(int, value.split(".")[:2])) >= (22, 13):
                return str(Path(shutil.which(candidate) or candidate).resolve())
            failures.append(f"{candidate} returned {value!r} (exit {version.returncode}) {version.stderr.strip()}")
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            failures.append(f"{candidate}: {exc}")
    raise RuntimeError("Node 22.13 or newer is required. Set NODE_BINARY to the executable. " + " | ".join(failures))


def node_json(arguments, *, pcm, cwd, timeout=30):
    command = [node_binary(), *arguments]
    process = subprocess.run(command, cwd=cwd, input=pcm, capture_output=True, timeout=timeout)
    error = process.stderr.decode("utf-8", errors="replace").strip()
    if process.returncode or not process.stdout.strip():
        raise RuntimeError(f"Node media probe in {cwd} exited {process.returncode} using {command[0]}. "
                           f"{error or 'No JSON was written to stdout.'}")
    try:
        return json.loads(process.stdout)
    except ValueError as exc:
        raise RuntimeError(f"Invalid probe JSON from {command[0]} in {cwd}. {error}") from exc
