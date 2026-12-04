"""Bind a new held-out plan to the runner and policy code its workers actually use."""

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import sys
from types import CodeType

from battery.audio.conditions import MUSAN_NAME, MUSAN_SHA256
from runner.paired_profile import READBACK
from tools.live_receipt_funding import check, plan_sha256


SOURCE_DIRS = ("agent", "bank", "battery/audio", "battery/controls", "battery/grader", "reports", "runner", "tx_voice")
SOURCE_FILES = (
    "agent/paired_luna_caps_approval.json", "agent/paired_luna_profile.json",
    "bank/RULES.md", "bank/otp_codes.json", "requirements.txt", "requirements-voice.txt",
    "tools/export_public_repo.py", "tools/g1_cards_text.py", "tools/live_receipt_funding.py",
    "tools/package_evidence_release.py", "tools/paired_sizing_review.py", "tools/receipt_browser_speech.py",
    "tools/receipt_model_pilot.py", "tools/release_git.py", "tools/voice_profile_smokes.py",
    "web/check_call.py", "web/check_receipt_journey.py", "web/check_receipt_model_journey.py",
    READBACK,
)
NOISE_FILE = Path("battery/audio/assets") / MUSAN_NAME


def worker_source_hashes(root: Path) -> dict[str, str]:
    paths = {root / name for name in SOURCE_FILES}
    paths.update(p for directory in SOURCE_DIRS for p in (root / directory).rglob("*.py"))
    paths.update((root / "battery").glob("*.py"))
    paths.update((root / "bank/policies").glob("POL-*.md"))
    hashes = {}
    for path in sorted(paths):
        name = path.relative_to(root).as_posix()
        check(path.is_file() and path.resolve().is_relative_to(root), f"Missing or external held-out worker input: {name}")
        hashes[name] = sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    return hashes


def _module_name(relative: str) -> str:
    return relative.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


@lru_cache(maxsize=128)
def _declared_code(path: Path, expected_sha256: str) -> dict[str, CodeType]:
    source = path.read_bytes().replace(b"\r\n", b"\n")
    check(sha256(source).hexdigest() == expected_sha256, "Held-out worker source changed during verification")
    pending = [compile(source, str(path), "exec", dont_inherit=True, optimize=sys.flags.optimize)]
    functions = {}
    while pending:
        code = pending.pop()
        functions[code.co_qualname] = code
        pending.extend(c for c in code.co_consts if isinstance(c, CodeType))
    return functions


def _installed_packages() -> dict[str, str | None]:
    versions = {}
    for package in ("PyYAML", "numpy", "pipecat-ai", "deepgram-sdk", "onnxruntime", "webrtcvad-wheels",
                    "faster-whisper", "ctranslate2", "av", "aiohttp", "loguru", "huggingface-hub", "tokenizers"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = None
    return versions


@dataclass(frozen=True)
class HeldoutWorkerBinding:
    root: Path
    checkout: Path
    sources: dict[str, str]
    noise_path: Path | None
    sha256: str

    def verify(self) -> None:
        check(worker_source_hashes(self.root) == self.sources and worker_source_hashes(self.checkout) == self.sources,
              "Held-out worker sources changed after planning")
        if self.noise_path is not None:
            _verify_noise(self.root, self.checkout)

    def verify_imports(self) -> None:
        for name in self.sources:
            if not name.endswith(".py"):
                continue
            module = sys.modules.get(_module_name(name))
            if module is not None:
                origin = getattr(module, "__file__", None)
                check(origin and Path(origin).resolve() == (self.root / name).resolve(),
                      f"Loaded held-out worker module differs from the qualified checkout: {name}")

    def verify_entry(self, implementation, relative: str, qualified_name: str) -> None:
        path = (self.root / relative).resolve()
        code = getattr(implementation, "__code__", None)
        expected = _declared_code(path, self.sources[relative]).get(qualified_name)
        check(code is not None and expected is not None and Path(code.co_filename).resolve() == path and code == expected,
              f"Loaded held-out worker entry differs from the qualified checkout: {qualified_name} in {relative}")


def _verify_noise(root: Path, checkout: Path) -> None:
    for directory in (root, checkout):
        path = directory / NOISE_FILE
        check(path.is_file() and path.resolve().is_relative_to(directory) and sha256(path.read_bytes()).hexdigest() == MUSAN_SHA256,
              "Held-out worker noise WAV differs from the pinned MUSAN input")


def bind_heldout_worker(root: Path, checkout: Path, *, noisy: bool) -> HeldoutWorkerBinding:
    root, checkout = root.resolve(), checkout.resolve()
    sources = worker_source_hashes(root)
    other = worker_source_hashes(checkout)
    differences = sorted(name for name in sources.keys() | other.keys() if sources.get(name) != other.get(name))
    check(not differences, "Candidate checkout differs from the held-out worker sources: " + ", ".join(differences))
    if noisy:
        _verify_noise(root, checkout)
    fingerprint = plan_sha256({
        "sources_sha256_lf": sources,
        "noise_wav_sha256": MUSAN_SHA256 if noisy else None,
        "python": sys.version,
        "python_optimize": sys.flags.optimize,
        "packages": _installed_packages(),
    })
    return HeldoutWorkerBinding(root, checkout, sources, root / NOISE_FILE if noisy else None, fingerprint)
