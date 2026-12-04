"""Study assignment and release checks. Only the operator supplies an external split path."""

from collections import Counter
from fractions import Fraction
from hashlib import sha256
import random
import re
import subprocess

from battery.schema import DEV_MIX, EXTERNAL_MIX, TYPES, resolution_errors

ASSIGNMENT_SEED = 20261119


def panel(pack, count, seed=ASSIGNMENT_SEED):
    if not 0 <= count <= len(pack):
        raise ValueError("Panel exceeds pack")
    by_type = {t: sorted(s["id"] for s in pack if s["type"] == t) for t in TYPES}
    shares = {t: Fraction(count * len(ids), len(pack)) for t, ids in by_type.items()}
    quotas = {t: int(value) for t, value in shares.items()}
    extra = sorted(TYPES, key=lambda t: -(shares[t] - quotas[t]))[:count - sum(quotas.values())]
    for name in extra:
        quotas[name] += 1
    rng = random.Random(seed)
    selected = set()
    for t in TYPES:
        rng.shuffle(by_type[t])
        selected.update(by_type[t][:quotas[t]])
    return selected


def matrix(pack, mode):
    if mode == "sentinel":
        selection = panel(pack, 6, ASSIGNMENT_SEED + 3)
        return [(s, "clean", 1) for s in pack if s["id"] in selection]
    if mode == "serial":
        selection = panel(pack, min(20, len(pack)), ASSIGNMENT_SEED + 1)
        return [(s, cond, 1) for s in pack if s["id"] in selection for cond in ("clean", "noise_codec")]
    selection = set()
    if mode == "audio":
        selection = panel(pack, 14 if pack[0]["split"] == "dev" else 6)
    planned = []
    for scenario in pack:
        conditions = ["text"]
        if mode == "audio":
            conditions = ["clean", "noise_codec"]
            if scenario["id"] in selection:
                conditions += ["noise", "codec"]
        for condition in conditions:
            for repeat in range(1, 4 if mode in {"text", "audio"} else 2):
                planned.append((scenario, condition, repeat))
    if mode == "audio" and pack[0]["split"] == "dev":
        planned.sort(key=lambda job: job[1] != "noise_codec")
    return planned


def parity_cases(pack):
    serial = panel(pack, min(20, len(pack)), ASSIGNMENT_SEED + 1)
    members = [s for s in pack if s["id"] in serial]
    return panel(members, min(10, len(members)), ASSIGNMENT_SEED + 4)


def check_pack(pack, split):
    wanted = DEV_MIX if split == "dev" else EXTERNAL_MIX
    if Counter(s["type"] for s in pack) != wanted:
        raise ValueError("Split counts do not match the approved allocation")
    errors = resolution_errors(pack, split)
    if errors:
        raise ValueError(" ".join(errors))


def corpus_digest(directory):
    """Domain-separated SHA-256 over sorted YAML names and original bytes with LF-normalized text."""
    return digest_files((p.name, p.read_bytes()) for p in sorted(directory.glob("*.yaml"), key=lambda p: p.name))


def digest_files(files):
    """Hash an already name-sorted snapshot, allowing validation and hashing of identical bytes."""
    digest = sha256(b"voice-agent-battery/pack-v1\0")
    for filename, data in files:
        name = filename.encode("utf-8")
        content = data.replace(b"\r\n", b"\n")
        for value in (name, content):
            digest.update(len(value).to_bytes(8, "big"))
            digest.update(value)
    return digest.hexdigest()


def require_freeze(root, directory, split, version, *, observed_digest=None):
    ledger = (root / "battery" / "FREEZE.md").read_text(encoding="utf-8")
    registered = _registered_digests(ledger)
    if (observed_digest or corpus_digest(directory)) != registered[f"{split}_sha256"]:
        raise ValueError("Corpus does not match its registered digest")
    return frozen_code(root, version)


FROZEN_PATHS = ("agent", "bank", "battery", "runner", "reports", "labels/*.py", "requirements*.txt",
                "web/app", "web/public", "web/package*.json", "web/tsconfig.json", "web/next.config.*",
                "tools/*.py", "tools/probe/requirements*.txt", "tools/probe/client.*", "run.cmd", "battery.cmd")


def _git(root, *args):
    check = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if check.returncode:
        raise ValueError("Cannot verify the frozen checkout")
    return check.stdout.decode("utf-8").strip()


def _registered_digests(ledger):
    entries = re.findall(r"^(dev_sha256|heldout_sha256)=([a-f0-9]{64})$", "\n".join(ledger.splitlines()), flags=re.M)
    if len(entries) != 2 or {key for key, _ in entries} != {"dev_sha256", "heldout_sha256"}:
        raise ValueError("Both reviewed corpus digests must appear exactly once in the freeze ledger")
    return dict(entries)


def _check_ledger_additions(original, updated):
    lines = iter(updated.splitlines())
    if (_registered_digests(original) != _registered_digests(updated)
            or not all(line in lines for line in original.splitlines())):
        raise ValueError("Freeze ledger additions must preserve its history and both registered digests")


def _check_tag_custody(root, tag):
    paths = _git(root, "ls-tree", "-r", "--name-only", tag, "--", "battery/scenarios/heldout")
    if any(path.casefold().endswith((".yaml", ".yml")) for path in paths.splitlines()):
        raise ValueError("The external caller corpus must be absent from the frozen tags")


def frozen_code(root, version, *, exact_head=False):
    if version not in {"v0", "v1"}:
        raise ValueError("Unknown frozen agent version")
    tag = version + "-frozen"
    commit = _git(root, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    _check_tag_custody(root, tag)
    if exact_head and _git(root, "rev-parse", "HEAD") != commit:
        raise ValueError("The paired worker requires a checkout at its exact frozen commit")
    _git(root, "merge-base", "--is-ancestor", tag, "HEAD")
    changed = set(_git(root, "diff", "--name-only", tag, "--", *FROZEN_PATHS).splitlines())
    changed.update(_git(root, "ls-files", "--others", "--exclude-standard", "--", *FROZEN_PATHS).splitlines())
    ledger = "battery/FREEZE.md"
    if not exact_head:
        if ledger in changed:
            _check_ledger_additions(_git(root, "show", f"{tag}:{ledger}"),
                                    (root / ledger).read_text(encoding="utf-8"))
            changed.remove(ledger)
        if version == "v1":
            # Import checks the actual corpus digest. Only direct-child script data can be admitted after v1.
            changed = {path for path in changed if not re.fullmatch(
                r"battery/scenarios/heldout/[a-z0-9][a-z0-9-]{0,79}\.yaml", path)}
    if changed:
        raise ValueError("Study implementation, inputs or dependencies differ from the selected freeze")
    if version == "v1":
        _check_tag_custody(root, "v0-frozen")
        _git(root, "merge-base", "--is-ancestor", "v0-frozen", tag)
        changed = set(_git(root, "diff", "--name-only", "v0-frozen", tag, "--", *FROZEN_PATHS).splitlines())
        if ledger in changed:
            _check_ledger_additions(_git(root, "show", f"v0-frozen:{ledger}"), _git(root, "show", f"{tag}:{ledger}"))
            changed.remove(ledger)
        if any(path != "agent/v1.py" and not path.startswith("agent/v1/") for path in changed):
            raise ValueError("The versions differ outside the v1 agent implementation")
    return commit
