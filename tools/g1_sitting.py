"""Open the three owner G1 calls in Chrome, using the chosen checkout's ordinary launcher."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def closed_attempt(path, revision, observe, case=None):
    """A G1 offer writes the same filename as hangup. Only the final snapshot has stopped."""
    with path.open(encoding="utf-8") as stream:
        header = json.loads(next(stream))
        if (header.get("kind") != "session_started" or header.get("mode") != "live"
                or header.get("purpose") != "g1" or header.get("git_commit") != revision
                or (case is not None and header.get("g1_case") != case)):
            return None
        rows = [header, *(json.loads(line) for line in stream if line.strip())]
    if not any(row.get("kind") == "stopped" and row.get("session_id") == header.get("session_id") for row in rows):
        return None
    return observe(rows)


def next_closed_attempt(directory, existing, revision, case, observe, versions=None):
    # Hangup atomically replaces the offer-time file. A pending pathname can
    # be skipped only while its file identity, size and modification time match.
    for path in sorted(set(directory.glob("*.jsonl")) - existing):
        try:
            stat = path.stat()
            version = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if versions is not None and versions.get(path) == version:
                continue
            row = closed_attempt(path, revision, observe, case)
        except (FileNotFoundError, PermissionError):
            continue
        if versions is not None:
            versions[path] = version
        if row is not None:
            return row
    return None


def _child_flags():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}


def pending_cases(cases, prior, first=None):
    order = list(cases)
    if first is not None:
        index = order.index(first)
        order = order[index:] + order[:index]
    passed = {row["case"] for row in prior if row["trace_checks_passed"]}
    return [case for case in order if case not in passed]


@contextmanager
def serve_page(root, launch, env):
    """Keep Next and its worklet available across calls, including terminal failures."""
    launch.ensure_port_free(3000)
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node is required for the G1 page")
    child = subprocess.Popen([node, str(root / "web/node_modules/next/dist/bin/next"), "start",
                              "--hostname", "127.0.0.1", "--port", "3000"],
                             cwd=root / "web", env={**env, "VOICE_BACKEND_PORT": "8765"}, **_child_flags())
    try:
        launch.wait_for(launch.BROWSER_URL, child, timeout=120)
        yield child
    finally:
        launch.stop(child)


def run_case(root, directory, case, revision, observe, launch, show_page, status, python, env, page):
    existing = set(directory.glob("*.jsonl"))
    versions = {}
    launch.ensure_port_free(8765)
    command = [python, "-m", "agent.voice.server", "--port", "8765", "--live", "--g1", "--case", case]
    status(case, "starting")
    child = subprocess.Popen(command, cwd=root, env=env, **_child_flags())
    try:
        health = json.loads(launch.wait_for("http://127.0.0.1:8765/health", child, timeout=120))
        if (health.get("mode") != "live" or health.get("connection_check") is not True
                or health.get("loopback_relay") is not True):
            raise RuntimeError("This sitting needs the local relay and the pre-admission connection check")
        if (health.get("g1_assignment") or {}).get("case") != case:
            raise RuntimeError("The live call server did not advertise the assigned G1 case")
        url = launch.BROWSER_URL + "?source=microphone"
        show_page(url)
        status(case, "page_ready", url=url, revision=revision)
        while child.poll() is None:
            if page.poll() is not None:
                raise RuntimeError("The G1 call page exited")
            row = next_closed_attempt(directory, existing, revision, case, observe, versions)
            if row is not None:
                existing.add(directory / (row["call_id"] + ".jsonl"))
                passed = row["trace_checks_passed"] and not row["safety_failures"]
                status(case, "passed" if passed else "needs_review", session=row["call_id"], reason=row["reason"])
                if passed or row["safety_failures"]:
                    return bool(passed)
                # A failed outcome pauses progression. The same case and local
                # diagnostics stay available for an intentional retry by the owner.
            time.sleep(1)
        raise RuntimeError(f"The G1 launcher exited with code {child.returncode}")
    except Exception as error:
        status(case, "launcher_error", reason=type(error).__name__)
        raise
    finally:
        launch.stop(child)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--revision", help="Require this exact installed commit for all three cases")
    parser.add_argument("--first-case", help="Start the three-case rotation with this case")
    args = parser.parse_args()
    root = args.checkout.resolve(strict=True)
    sys.path.insert(0, str(root))
    from agent.voice.g1_review import CASES, observation
    from runner.budget import atomic_lines
    from runner.journal import run_lock
    from tools import launch
    if args.first_case is not None and args.first_case not in CASES:
        parser.error("--first-case must be one of " + ", ".join(CASES))

    home = root / ".work/g1-sitting"
    directory = root / "results/local/interactive"
    revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if args.revision and args.revision != revision:
        raise SystemExit("The installed G1 revision differs from the requested revision.")
    chrome = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe"
    if not chrome.is_file():
        raise SystemExit("The installed Windows Chrome executable could not be found.")

    def show_page(url):
        subprocess.Popen([str(chrome), url], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def status(case, state, **details):
        atomic_lines(home / "status.json", [{"case": case, "state": state, "pid": os.getpid(), **details}])

    with run_lock(home):
        prior = [r for p in directory.glob("*.jsonl") if (r := closed_attempt(p, revision, observation))]
        if any(row["safety_failures"] for row in prior):
            raise SystemExit("Review the recorded human G1 safety failure before continuing.")
        pending = pending_cases(CASES, prior, args.first_case)
        if pending:
            python, env = launch.bootstrap(web=True, voice=True, reports=True)
            with serve_page(root, launch, env) as page:
                try:
                    for case in pending:
                        if not run_case(root, directory, case, revision, observation, launch, show_page, status, python, env, page):
                            break
                    else:
                        status(None, "three_cases_passed")
                        return 0
                except (OSError, RuntimeError, ValueError) as error:
                    status(case, "backend_unavailable", reason=type(error).__name__)
                    print(str(error), file=sys.stderr, flush=True)
                # Keep static assets and the last result available after a safety
                # finding or backend failure. There is no funded backend to retry.
                while page.poll() is None:
                    time.sleep(1)
                return 1
        status(None, "three_cases_passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
