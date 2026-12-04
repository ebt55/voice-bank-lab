"""Check that the published local study rows really select and play their original recordings."""

import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urljoin

from playwright.async_api import async_playwright


ROOT = Path(__file__).resolve().parents[1] / "docs/evidence"
URL = "http://127.0.0.1:3000/receipts/voice-panel"


async def exercise(channel):
    counts = {}
    async with async_playwright() as engine:
        browser = await engine.chromium.launch(channel=channel, headless=True, chromium_sandbox=True,
                                               args=["--autoplay-policy=no-user-gesture-required"])
        try:
            page = await browser.new_page()
            response = await page.goto(URL)
            assert response.status == 200
            for study, path, label in (("panel", "branching-voice-panel", "Caller recording"),
                                       ("guard", "live-guard-comparison", "Guard recording")):
                summary = json.loads((ROOT / path / "summary.json").read_bytes())
                control = page.get_by_label(label, exact=True)
                assert await control.locator("option").count() == len(summary["rows"])
                player = page.locator(f"#{study}-recordings audio")
                checked = 0
                seeks = 0
                for row in summary["rows"]:
                    await control.select_option(row["batch"])
                    if not row["audio"]:
                        assert await player.count() == 0
                        continue
                    await player.wait_for()
                    src = await player.get_attribute("src")
                    assert src == "/api/receipts/" + row["batch"] + "/audio.flac"
                    stream = await page.request.get(urljoin(URL, src), headers={"Range": "bytes=0-3"})
                    assert stream.status == 206 and await stream.body() == b"fLaC"
                    if checked == 0:
                        await player.evaluate("async a => {a.muted = true; await a.play()}")
                        await page.wait_for_function("(selector) => document.querySelector(selector)?.currentTime > .12",
                                                     arg=f"#{study}-recordings audio", timeout=8000)
                        await player.evaluate("a => a.pause()")
                    for cue in row.get("listening_cues", []):
                        selector = f"#{study}-recordings audio"
                        await player.evaluate("a => {a.muted = true}")
                        button = page.locator(f"#{study}-recordings").get_by_role("button", name=cue["label"] + " ·", exact=False)
                        stamp = f'{int(cue["seconds"]) // 60}:{int(cue["seconds"]) % 60:02d}'
                        await button.filter(has_text=stamp).first.click()
                        await page.wait_for_function("""([selector, at]) => {
                            const audio = document.querySelector(selector);
                            return audio && !audio.paused && Math.abs(audio.currentTime - at) < 1.5;
                        }""", arg=[selector, cue["seconds"]], timeout=8000)
                        await player.evaluate("a => a.pause()")
                        seeks += 1
                    checked += 1
                counts[study] = {"recordings": checked, "timestamp_seeks": seeks}
            for study, folder, select_name, names, button, timing in (
                ("identity", "identity-fix", "Matched caller", ("Original", "Identity repair"), "Hear first identity details", "first_identity_seconds"),
                ("workflow", "workflow-fix", "Matched workflow caller", ("Previous workflow", "Repaired workflow"), "Hear caller detail", "focus_seconds"),
                ("followup", "workflow-followup", "Follow-up caller", ("First workflow run", "Card clarification repair"), "Hear caller detail", "focus_seconds"),
            ):
                comparison = ROOT / (folder + "-voice-panel") / "comparison.json"
                if not comparison.is_file():
                    continue
                records = json.loads(comparison.read_bytes())["pairs"]
                selector = page.get_by_label(select_name, exact=True)
                assert await selector.locator("option").count() == len(records)
                checked = seeks = confirmation_seeks = 0
                for pair in records:
                    await selector.select_option(str(pair["ordinal"]))
                    for side, caption in zip(("before", "after"), names, strict=True):
                        row = pair[side]
                        if not row.get("playback_file"):
                            continue
                        player = page.get_by_label(caption + " matched recording", exact=True)
                        src = await player.get_attribute("src")
                        assert src == "/api/receipts/" + row["batch"] + "/" + row["playback_file"]
                        header = await page.request.get(urljoin(URL, src), headers={"Range": "bytes=0-3"})
                        assert header.status == 206 and await header.body() == b"fLaC"
                        at = (row.get("workflow") or row)[timing]
                        if at is not None:
                            await player.evaluate("a => {a.muted = true}")
                            await player.locator("..").get_by_role("button", name=button).click()
                            await page.wait_for_function("""([name, at]) => {
                                const player = document.querySelector('audio[aria-label="' + name + ' matched recording"]');
                                return player && !player.paused && Math.abs(player.currentTime - at) < 1.5;
                            }""", arg=[caption, at], timeout=8000)
                            await player.evaluate("a => a.pause()")
                            seeks += 1
                        else:
                            await player.evaluate("async a => {a.muted = true; await a.play()}")
                            await page.wait_for_function("""name => {
                                const player = document.querySelector('audio[aria-label="' + name + ' matched recording"]');
                                return player && player.currentTime > .12;
                            }""", arg=caption, timeout=8000)
                            await player.evaluate("a => a.pause()")
                        yes = next((c["recording_seconds"] for c in row.get("workflow", {}).get("confirmation_input", {}).get("confirmations", [])
                                    if c["recording_seconds"] is not None), None)
                        if yes is not None:
                            await player.locator("..").get_by_role("button", name="Hear caller confirmation").click()
                            await page.wait_for_function("""([name, at]) => {
                                const player = document.querySelector('audio[aria-label="' + name + ' matched recording"]');
                                return player && !player.paused && Math.abs(player.currentTime - at) < 1.5;
                            }""", arg=[caption, yes], timeout=8000)
                            await player.evaluate("a => a.pause()")
                            confirmation_seeks += 1
                        checked += 1
                counts[study + "_pairs"] = {"pairs": len(records), "recordings": checked, "timestamp_seeks": seeks}
                if confirmation_seeks:
                    counts[study + "_pairs"]["confirmation_seeks"] = confirmation_seeks
            return {"browser": channel, "version": browser.version, "selected_recordings": counts}
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("chrome", "msedge"), required=True)
    print(json.dumps(asyncio.run(exercise(parser.parse_args().browser))))
