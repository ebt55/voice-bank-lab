"""Drive the built local viewer with the existing probe's Playwright installation."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from playwright.sync_api import sync_playwright


def check(control_dir, audio_sample=False):
    root = Path(__file__).resolve().parent
    work = root.parent / ".work"
    work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as temp, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        host = f"http://127.0.0.1:{port}"
        env = {**os.environ, "VOICE_RESULTS_DIR": str(control_dir.resolve()),
               "VOICE_LABEL_CONTROLS": "1", "VOICE_LABEL_SESSION": str(Path(temp) / "review.sqlite"),
               "VOICE_PYTHON": sys.executable, "NEXT_TELEMETRY_DISABLED": "1"}
        server = subprocess.Popen(["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1",
                                   "-p", str(port)], cwd=root, env=env, stdout=subprocess.DEVNULL,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            for _ in range(100):
                try:
                    with urlopen(host + "/reports", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    if server.poll() is not None:
                        raise RuntimeError("Viewer failed to start")
                    time.sleep(.1)
            with sync_playwright() as play:
                browser = play.chromium.launch(channel="msedge", headless=True, args=["--disable-gpu"])
                page = browser.new_page()
                page.goto(host + "/reports")
                page.locator("tbody tr button").first.click()
                page.get_by_role("heading", name="Database changes").wait_for()
                if audio_sample:
                    played = page.locator("audio").evaluate("""async a => {
                      a.muted = true;
                      await a.play();
                      await new Promise((resolve, reject) => {
                        const timer = setTimeout(() => reject(Error("No decoded audio")), 5000);
                        a.addEventListener("timeupdate", () => { clearTimeout(timer); resolve(); }, {once: true});
                      });
                      const seconds = a.currentTime;
                      a.pause();
                      return seconds;
                    }""")
                    assert played > 0
                    print("Direct record opened and HTML audio decoder advanced.")
                    browser.close()
                    return
                page.get_by_label("Origin", exact=True).select_option("control")
                page.get_by_role("link", name="Blind review").click()
                page.get_by_role("button", name="No claim", exact=True).wait_for()
                initial = page.request.get(host + "/api/workbench?view=labels").json()
                assert initial["controls"] and initial["answered"] == 0
                for word in ('"judge_flagged"', '"comparison"', '"call_id"'):
                    assert word not in json.dumps(initial)
                page.get_by_role("button", name="No claim", exact=True).click()
                page.get_by_text("1 answer saved", exact=False).first.wait_for()
                page.reload()
                current = page.request.get(host + "/api/workbench?view=labels").json()
                assert current["answered"] == 1
                browser.close()
                print(f"Call drilldown and filter passed. Blind vote persisted (1/{current['total']}).")
        finally:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controls", type=Path, required=True)
    parser.add_argument("--audio-sample", action="store_true")
    args = parser.parse_args()
    check(args.controls, args.audio_sample)
