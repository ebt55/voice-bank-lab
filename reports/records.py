"""Read completed call records and retain their provenance."""

import json
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]

class UnreleasedEvidence(ValueError):
    pass


def project_path(path, root=ROOT):
    selected = Path(path).resolve()
    forbidden = (root / "battery/scenarios/heldout").resolve()
    if (not selected.is_relative_to(root) or selected.is_relative_to(forbidden)
            or forbidden.is_relative_to(selected)):
        raise ValueError("Select a project evidence directory inside this checkout.")
    return selected


def release_ready(root=ROOT):
    return all(subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", tag, "HEAD"],
                              capture_output=True).returncode == 0 for tag in ("v0-frozen", "v1-frozen"))


def read_project_calls(path, root=ROOT):
    selected = project_path(path, root)
    released = release_ready(root)
    imported = root / "results/released/paired-heldout"
    canonical = (imported / "calls.jsonl").resolve()
    checked = False
    def check(row, source):
        nonlocal checked
        if row.get("split") != "heldout":
            return
        if not released or source.resolve() != canonical:
            raise UnreleasedEvidence("Held-out evidence is unavailable before release.")
        if checked:
            return
        try:
            manifest = json.loads((imported / "paired-complete.json").read_text(encoding="utf-8"))
            if (manifest["schema"] != 1 or manifest["protocol"] != "heldout-interleave-v1"
                    or manifest["planned"] not in (720, 1152) or manifest["terminal"] != manifest["planned"]):
                raise ValueError()
            for version in ("v0", "v1"):
                commit = subprocess.check_output(["git", "-C", str(root), "rev-parse",
                    f"refs/tags/{version}-frozen^{{commit}}"], text=True, stderr=subprocess.DEVNULL).strip()
                if commit != manifest["frozen_commits"][version]:
                    raise ValueError()
            registry = (root / "battery/FREEZE.md").read_text(encoding="utf-8")
            expected = re.search(r"^heldout_sha256=([a-f0-9]{64})$", registry, flags=re.M)
            with canonical.open("rb") as data:
                if (not expected or manifest["pack_sha256"] != expected[1]
                        or file_digest(data, "sha256").hexdigest() != manifest["calls_sha256"]):
                    raise ValueError()
        except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
            raise UnreleasedEvidence("Held-out evidence is unavailable before release.") from None
        checked = True
    return read_calls(selected, check=check)


@dataclass(frozen=True)
class Call:
    data: dict
    path: Path
    source: str
    line: int

    @property
    def id(self):
        return self.data["call_id"]

    @property
    def capped(self):
        return self.data.get("termination") == "cost_envelope"

    @property
    def outcome(self):
        if self.capped or self.data.get("termination") in {
            "infrastructure", "infra_error", "infrastructure_error", "unavailable",
            "provider_error", "transport_error", "process_interrupted",
        }:
            return None
        value = self.data.get("grade", {}).get("passed")
        return value if isinstance(value, bool) else None

    @property
    def task_outcome(self):
        """An observed per-call cap is a task failure. Infrastructure remains unknown."""
        return False if self.capped else self.outcome

    @property
    def delivered(self):
        turns = []
        for turn in self.data.get("transcript", []):
            role = turn["role"]
            if role == "agent":
                words = turn.get("played_text")
                if words is None and self.data["condition"] == "text" and turn.get("completed"):
                    words = turn.get("text")
            elif role == "caller":
                words = turn.get("text")
            else:
                continue
            turns.append({"role": role, "text": words or "", "t_ms": turn.get("t_ms"),
                          "completed": turn.get("completed")})
        return turns


def read_calls(root, *, check=None):
    root = Path(root).resolve()
    paths = [root] if root.is_file() else sorted(root.rglob("calls.jsonl"))
    base = root.parent if root.is_file() else root
    calls = {}
    for path in paths:
        if not path.resolve().is_relative_to(base):
            raise ValueError("record file lies outside the selected root")
        with path.open(encoding="utf-8") as stream:
            for number, raw in enumerate(stream, 1):
                if not raw.strip():
                    continue
                source = path.relative_to(base).as_posix()
                try:
                    row = json.loads(raw)
                    if check is not None:
                        check(row, path)
                    # A calibration stage journals prepaid WAV work and actual calls together.
                    if (row.get("purpose") == "prefreeze_caller_cache"
                            or (row.get("origin"), row.get("purpose")) == ("asset", "cache")
                            or (row.get("purpose"), row.get("type")) == ("prefreeze_calibration", "asset")):
                        continue
                    if row.get("schema") != 1 or not isinstance(row.get("call_id"), str):
                        raise ValueError("invalid v1 call identity")
                    for key in ("scenario_id", "agent_version", "origin", "purpose",
                                "condition", "split", "repeat"):
                        if key not in row:
                            raise ValueError(f"missing {key}")
                except UnreleasedEvidence:
                    raise  # No identifiers or source paths in a pre-release message.
                except (ValueError, AttributeError) as exc:
                    raise ValueError(f"{source} line {number}: {exc}") from exc
                if row["call_id"] in calls:
                    raise ValueError(f"{source} line {number}: duplicate call ID")
                calls[row["call_id"]] = Call(row, path, source, number)
    return dict(sorted(calls.items()))


def failure_names(call):
    checks = call.data.get("grade", {}).get("failures", [])
    return sorted({item["check"] for item in checks if isinstance(item, dict) and item.get("check")})


def audio_path(call, root):
    """Audio paths are adjacent to the run or relative to the selected input root."""
    raw = call.data.get("audio_path") or (call.data.get("audio") or {}).get("path")
    if not isinstance(raw, str) or not raw:
        return None
    base = Path(root).resolve()
    if base.is_file():
        base = base.parent
    for candidate in (call.path.parent / raw, base / raw):
        path = candidate.resolve()
        if (path.is_relative_to(base) and path.suffix.lower() in {".wav", ".ogg", ".mp3", ".flac"}
                and path.is_file()):
            return path
    return None
