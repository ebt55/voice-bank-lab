"""Check the documented Windows launcher from a disposable, credential-free clone."""

import os
import subprocess

from playwright.sync_api import sync_playwright

from launch import BROWSER_URL, ROOT, ensure_port_free, stop, wait_for


def check():
    if os.name != "nt" or (ROOT / ".env").exists():
        raise RuntimeError("Use a Windows test checkout with no .env file")
    ensure_port_free(3000)
    ensure_port_free(8765)
    output = ROOT / ".work/launcher-acceptance"
    output.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in {"OPENAI_API_KEY", "DEEPGRAM_API_KEY"}}
    env.update(NEXT_TELEMETRY_DISABLED="1", PYTHONUTF8="1")
    with (output / "launcher.log").open("wb") as log:
        launcher = subprocess.Popen(["cmd.exe", "/d", "/c", "run.cmd", "fake", "--no-browser"],
                                    cwd=ROOT, env=env, stdout=log, stderr=log,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            wait_for(BROWSER_URL, launcher, timeout=120)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True, args=["--disable-gpu"])
                try:
                    page = browser.new_page()
                    page.goto(BROWSER_URL)
                    page.get_by_role("button", name="Start call").click()
                    page.get_by_role("heading", name="Fixture result").wait_for(timeout=65000)
                    result = page.locator("article").last.inner_text()
                    if "Passed" not in result or "get_balance" not in result:
                        raise AssertionError("Expected a passing balance fixture through the ordinary launcher")
                    print("Clean clone: run.cmd started fake services; ordinary Edge completed the balance fixture.")
                finally:
                    browser.close()
        finally:
            stop(launcher)


if __name__ == "__main__":
    check()
