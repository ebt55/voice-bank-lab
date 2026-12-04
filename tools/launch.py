"""Bootstrap this checkout and launch the local call page. Both children stop with this process."""

import argparse
from contextlib import suppress
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".work"
ENV_DIR = ROOT / ".venv"
BROWSER_URL = "http://127.0.0.1:3000/call"


def local_python():
    return ENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def fingerprint(paths):
    digest = sha256()
    for path in paths:
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def bootstrap(*, web=False, voice=False, reports=False):
    STATE.mkdir(exist_ok=True)
    uv = shutil.which("uv")
    env = {**os.environ, "UV_CACHE_DIR": str(ROOT / ".cache/uv"), "UV_LINK_MODE":"copy",
           "npm_config_cache":str(ROOT / ".cache/npm"), "NEXT_TELEMETRY_DISABLED":"1"}
    python = str(local_python())
    if not local_python().exists():
        if not uv:
            raise RuntimeError("The local installer needs uv on PATH")
        subprocess.run([uv, "venv", str(ENV_DIR), "--python", sys.executable, "--no-python-downloads"],
                       env=env, cwd=ROOT, check=True)
    files = [ROOT / "requirements.txt"]
    if voice:
        if os.name == "nt":
            files.append(ROOT / "tools/probe/requirements-windows.txt")
        files.append(ROOT / "requirements-voice.txt")
    if reports:
        files.append(ROOT / "reports/requirements.txt")
    for req in files:
        stamp = STATE / ("deps-" + req.relative_to(ROOT).as_posix().replace("/", "-"))
        constraints = ([ROOT / "tools/probe/constraints-linux-webrtc.txt"]
                       if sys.platform == "linux" and req == ROOT / "requirements-voice.txt" else [])
        desired = fingerprint([req, *constraints]) + ":" + str(ENV_DIR.stat().st_ctime_ns)
        if not stamp.exists() or stamp.read_text() != desired:
            if not uv:
                raise RuntimeError("The local installer needs uv on PATH to sync updated dependencies")
            install = [uv, "pip", "install", "--python", python, "-r", str(req)]
            for constraint in constraints:
                install.extend(["--constraint", str(constraint)])
            subprocess.run(install, env=env, cwd=ROOT, check=True)
            stamp.write_text(desired)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if web:
        if not npm:
            raise RuntimeError("The call page needs Node and npm on PATH")
        lock = ROOT / "web/package-lock.json"
        stamp = STATE / "node-lock"
        desired = fingerprint([lock])
        if not (ROOT / "web/node_modules/next/package.json").exists() or not stamp.exists() or stamp.read_text() != desired:
            subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=ROOT/"web", env=env, check=True)
            stamp.write_text(desired)
        web_dir = ROOT / "web"
        inputs = [lock, web_dir / "package.json", web_dir / "tsconfig.json"]
        for directory in ("app", "pages", "public"):
            inputs.extend(sorted(p for p in (web_dir / directory).rglob("*") if p.is_file()))
        inputs.extend(sorted(web_dir.glob("next.config.*")))
        build_stamp = STATE / "next-build"
        build_signature = fingerprint(inputs)
        if not (web_dir / ".next/BUILD_ID").exists() or not build_stamp.exists() or build_stamp.read_text() != build_signature:
            subprocess.run([npm, "run", "build"], cwd=web_dir, env=env, check=True)
            build_stamp.write_text(build_signature)
    env["VOICE_PYTHON"] = python
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return python, env


def ensure_port_free(port):
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            raise RuntimeError(f"Port {port} is already in use. Close the earlier launcher or choose its open tab.") from None


def wait_for(url, child, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError(f"A local service exited (code {child.returncode}). See its output above.")
        try:
            with urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return response.read(65536)
        except (URLError, OSError):
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Local service did not become ready at {url}")


def stop(child):
    if child.poll() is not None:
        return
    if os.name == "nt":
        # The Node dev server can spawn a child. Terminate only our checked, still-running process tree.
        subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True)
    else:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        child.wait(5)


def parse_args(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", nargs="?", choices=("fake", "live", "setup", "report", "receipts"), default="fake")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--g1", action="store_true", help="Run an owner-authorized prefreeze microphone smoke call")
    selection = p.add_mutually_exclusive_group()
    selection.add_argument("--subject", help="Synthetic account for an exploratory microphone call")
    selection.add_argument("--case", choices=("cards","contact","installments"), help="Published natural G1 caller script")
    p.add_argument("--human-scenario", help="Reviewed dev ID for a frozen human-panel call")
    p.add_argument("--agent-version", choices=("v0", "v1"), help="Ordinary calls default to v1")
    p.add_argument("--capture-human-audio", action="store_true", help="Save the selected human task's caller audio locally")
    p.add_argument("--panel-once", action="store_true", help="Close after the selected frozen v1 human task is recorded")
    args = p.parse_args(argv)
    if args.agent_version is None:
        args.agent_version = "v0" if args.g1 or args.human_scenario else "v1"
    if args.case and not args.g1:
        p.error("--case requires --g1")
    if args.g1 and (args.mode != "live" or args.human_scenario or args.agent_version != "v0"):
        p.error("G1 uses an explicitly live exploratory v0 microphone call")
    if args.mode != "live" and (args.subject or args.human_scenario or args.capture_human_audio):
        p.error("Human task options apply only to explicitly live mode")
    if args.capture_human_audio and not args.human_scenario:
        p.error("Select a human scenario for local recording")
    if args.panel_once and (not args.human_scenario or args.agent_version != "v1" or args.mode != "live"):
        p.error("The one-call launcher needs a frozen v1 human task")
    return args


def main():
    if sys.argv[1:] == ["review"]:
        python, env = bootstrap(web=True, voice=True, reports=True)
        raise SystemExit(subprocess.run([python, "-m", "tools.review_gate", "--prepare-history"], cwd=ROOT,
                                        env=env).returncode)
    if sys.argv[1:] == ["human-panel"]:
        python, env = bootstrap(web=True, voice=True, reports=True)
        raise SystemExit(subprocess.run([python, "-m", "tools.human_panel", "--live"], cwd=ROOT, env=env).returncode)
    args = parse_args(sys.argv[1:])
    python, env = bootstrap(web=args.mode != "report", voice=args.mode in ("fake", "live", "setup"),
                            reports=args.mode != "receipts")
    if args.mode == "setup":
        print("Repository-local environment and web dependencies are ready.")
        return
    if args.mode == "report":
        subprocess.run([python, "-m", "tools.release_evidence", "workbench-report"], cwd=ROOT, env=env, check=True)
        return
    if args.mode != "receipts":
        ensure_port_free(8765)
    ensure_port_free(3000)
    flags = {} if os.name == "nt" else {"start_new_session": True}
    backend = [python, "-m", "agent.voice.server", "--port", "8765", "--agent-version", args.agent_version]
    if args.mode == "live":
        backend.append("--live")
        if args.g1:
            backend.append("--g1")
        if args.subject:
            backend.extend(["--subject", args.subject])
        if args.case:
            backend.extend(["--case", args.case])
        if args.human_scenario:
            backend.extend(["--human-scenario", args.human_scenario])
        if args.capture_human_audio:
            backend.append("--capture-human-audio")
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("Node is required for the local call page")
    children = []
    try:
        if args.mode != "receipts":
            children.append(subprocess.Popen(backend, cwd=ROOT, env=env, **flags))
            info = json.loads(wait_for("http://127.0.0.1:8765/health", children[-1]))
            if info.get("mode") != args.mode:
                raise RuntimeError("The voice backend started in an unexpected mode")
        cmd = [node, str(ROOT/"web/node_modules/next/dist/bin/next"), "start",
               "--hostname", "127.0.0.1", "--port", "3000"]
        children.append(subprocess.Popen(cmd, cwd=ROOT/"web", env=env, **flags))
        page_url = ("http://127.0.0.1:3000/receipts" if args.mode == "receipts" else
                    BROWSER_URL + ("?source=microphone" if args.mode == "live" else ""))
        wait_for(page_url, children[-1], timeout=120)
        print(f"Local {args.mode} page at {page_url}. Press Ctrl+C to stop.", flush=True)
        if not args.no_browser:
            webbrowser.open(page_url)
        while all(child.poll() is None for child in children):
            if args.panel_once:
                if str(ROOT) not in sys.path:
                    sys.path.insert(0, str(ROOT))
                from tools.human_panel import recorded
                if args.human_scenario in recorded():
                    return
            time.sleep(0.5)
        raise RuntimeError("A local service exited")
    except KeyboardInterrupt:
        pass
    finally:
        for child in reversed(children):
            stop(child)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
