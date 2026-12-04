"""Execute the original public November 29 checks against their pinned runtime in a temporary directory."""

import asyncio
from contextlib import contextmanager, ExitStack
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from tools.receiver_acoustic_panel import ARCHIVE, ROOT


SNAPSHOT = ROOT / "tests/fixtures/noisy-confirmation-code-7cd727b.zip"
SNAPSHOT_SHA256 = "40a58b65dd202c8b77df4f07ccbb6eaedcc7fe1bbf8126528ab702cbdc41a9d1"
RUNTIME = ("agent.voice.core", "agent.voice.browser_source", "agent.voice.providers", "agent.voice.confirmation_vad")


@contextmanager
def historical_runtime():
    if sha256(SNAPSHOT.read_bytes()).hexdigest() != SNAPSHOT_SHA256:
        raise ValueError("Changed historical source snapshot")
    with TemporaryDirectory() as directory, ZipFile(SNAPSHOT) as archive, ExitStack() as restoration:
        root = Path(directory)
        def load(name):
            path = root / (name.replace(".", "/") + ".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.read(path.relative_to(root).as_posix()))
            spec = spec_from_file_location(name, path)
            if name in sys.modules:
                restoration.callback(sys.modules.__setitem__, name, sys.modules[name])
            else:
                restoration.callback(sys.modules.pop, name, None)
            module = sys.modules[name] = module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        for name in RUNTIME:
            load(name)
        yield root, load


async def historical(kind):
    if kind not in ("controls", "replay"):
        raise ValueError("Unknown historical check")
    with historical_runtime() as (root, load):
        old = load("tools.noisy_confirmation_" + kind)
        old.ROOT = root
        if kind == "replay":
            old.AREA = ROOT / "docs/evidence"
            return await old.build()
        original_archive = ARCHIVE.relative_to(ROOT)
        paths = [original_archive, Path(old.WITHDRAW), Path("battery/audio/assets") / old.MUSAN_NAME]
        for case in ("hinglish", "hinglish-line"):
            call = Path("docs/evidence/workflow-followup-voice-panel") / ("public-voice-workflow-followup-v1-r1-" + case)
            paths.extend((call / "admission.json", call / "caller/confirm.wav"))
        for path in paths:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, root / path)
        old.ARCHIVE = root / original_archive
        # The original detector dispatches its CPU-only analyzer on one executor. Keep all
        # 429 runs serial while avoiding thread scheduling on each archived 20 ms packet.
        loop = asyncio.get_running_loop()
        dispatch = loop.run_in_executor
        def run_cpu(executor, fn, *args):
            if getattr(fn, "__name__", None) != "_run_analyzer" or getattr(fn.__self__, "_executor", None) is not executor:
                return dispatch(executor, fn, *args)
            done = loop.create_future()
            done.set_result(fn(*args))
            return done
        with patch.object(loop, "run_in_executor", run_cpu):
            return await old.evaluate()
