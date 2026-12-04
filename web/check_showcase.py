"""Exercise the file reader or its loopback web build with a native Chromium browser."""

from __future__ import annotations

import argparse
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import url2pathname
import json

from playwright.sync_api import sync_playwright, expect


def check_local_links(page) -> int:
    targets = page.locator("[data-reviewer]").evaluate("""root => {
      const links = Array.from(root.querySelectorAll('[href],[src],[poster]')).flatMap(el =>
        ['href','src','poster'].filter(attr => el.hasAttribute(attr)).map(attr => el.getAttribute(attr)));
      const missing = links.filter(link => link.startsWith('#') && !document.getElementById(link.slice(1)));
      if (missing.length) throw Error('Missing anchors: ' + missing.join(', '));
      return [...new Set(links.filter(link => !link.startsWith('#') && !link.startsWith('data:'))
        .map(link => new URL(link, document.baseURI).href))];
    }""")
    for url in targets:
        address = urlsplit(url)
        if address.scheme == "file":
            assert Path(url2pathname(address.path)).is_file(), url
        else:
            assert address.scheme == "http" and address.hostname in {"localhost", "127.0.0.1", "::1"}, url
            response = page.request.head(url)
            assert response.ok, (url, response.status)
    return len(targets)


def verify(browser, url: str, width: int, height: int, screenshots: Path | None) -> dict:
    page = browser.new_page(viewport={"width": width, "height": height}, reduced_motion="reduce")
    errors = []
    off_machine = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: off_machine.append(request.url)
            if urlsplit(request.url).scheme in {"https", "http"}
            and urlsplit(request.url).hostname not in {"localhost", "127.0.0.1", "::1"} else None)
    page.goto(url, wait_until="load")
    tabs = page.get_by_role("tab")
    expect(tabs).to_have_count(6)
    hero = page.locator("#first-audio")
    expect(hero).to_be_visible()
    top = hero.bounding_box()
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(screenshots / f"reader-{width}.png"))
    assert top and top["y"] >= 0 and top["y"] + top["height"] <= height, (width, top)
    overflow = page.evaluate("""() => {
      if (document.documentElement.scrollWidth <= innerWidth) return [];
      return Array.from(document.querySelectorAll('body *'))
        .filter(el => el.getBoundingClientRect().right > innerWidth && !el.closest('.case-tabs,.table-wrap'))
        .map(el => [el.tagName, el.className, Math.round(el.getBoundingClientRect().right)]).slice(0, 16);
    }""")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, overflow)
    assert hero.get_attribute("src").endswith("/normalized-1756-pass.flac")
    assert abs(hero.evaluate("el => el.duration") - 12.1) < .03
    archive = page.locator("#archival-audio")
    expect(archive).not_to_be_visible()
    assert archive.get_attribute("src").endswith("/r1-clean-756-drop.flac")
    # Real playback, including pause through native controls and exclusivity.
    hero.focus()
    hero.press("Space")
    page.wait_for_function("!document.getElementById('first-audio').paused && document.getElementById('first-audio').currentTime > 0.08")
    hero.press("Space")
    page.wait_for_function("document.getElementById('first-audio').paused")
    page.get_by_text("Hear the historical failure · raw INR", exact=True).click()
    expect(page.locator(".reveal")).to_have_attribute("open", "")
    expect(archive).to_be_visible()
    assert page.locator("#headline-756-drop .sequence").count() == 0
    page.get_by_role("link", name="Recordings", exact=True).click()
    first = tabs.nth(0)
    first.focus()
    first.press("ArrowRight")
    expected_id = "misbehaving-cancel-ab"
    expect(page.locator(".case-tabs [aria-selected=true]")).to_have_attribute("href", "#" + expected_id)
    assert urlsplit(page.url).fragment == expected_id
    page.reload(wait_until="load")
    panel = page.get_by_role("tabpanel", name="Late cancellation")
    expect(panel).to_be_visible()
    sequence = panel.get_by_role("button", name="Play both clips")
    sequence.click()
    audio_a, audio_b = page.locator("#misbehaving-cancel-ab audio").all()
    page.wait_for_function("el => !el.paused && el.currentTime > .05", arg=audio_a.element_handle())
    panel.get_by_role("button", name="Stop both clips").click()
    assert audio_a.evaluate("el => el.paused") and audio_b.evaluate("el => el.paused")
    sequence.click()
    audio_a.evaluate("el => { el.currentTime = el.duration - .12 }")
    page.wait_for_function("el => !el.paused && el.currentTime > .05", arg=audio_b.element_handle())
    panel.get_by_role("button", name="Stop both clips").click()
    assert audio_b.evaluate("el => el.paused")
    sequence.click()
    page.wait_for_function("el => !el.paused && el.currentTime > .05", arg=audio_a.element_handle())
    tabs.nth(1).focus()
    tabs.nth(1).press("End")
    assert urlsplit(page.url).fragment == "changed-term-v0-vs-v2"
    assert audio_a.evaluate("el => el.paused") and audio_b.evaluate("el => el.paused")
    tabs.last.press("Home")
    expect(first).to_be_focused()
    first.press("ArrowLeft")
    expect(tabs.last).to_be_focused()
    tabs.last.press("ArrowRight")
    expect(first).to_be_focused()
    page.go_back()
    expect(tabs.last).to_have_attribute("aria-selected", "true")
    clip = page.locator(".film video")
    clip.evaluate("el => { el.preload = 'auto'; el.load(); }")
    page.wait_for_function("el => el.readyState >= 2", arg=clip.element_handle())
    assert abs(clip.evaluate("el => el.duration") - 10.75) < .1
    clip.evaluate("el => { el.textTracks[0].mode = 'hidden' }")
    page.wait_for_function("el => el.textTracks[0]?.cues?.length === 3", arg=clip.element_handle())
    assert clip.evaluate("el => Array.from(el.textTracks[0].cues).some(cue => cue.text.includes('756.23'))")
    if width <= 740:
        strip = clip.evaluate("el => el.clientHeight - el.clientWidth * el.videoHeight / el.videoWidth")
        assert strip >= 54, (width, strip)
        if screenshots:
            clip.scroll_into_view_if_needed()
            clip.evaluate("el => { el.textTracks[0].mode = 'showing'; el.currentTime = 5.4 }")
            page.wait_for_function("el => !el.seeking", arg=clip.element_handle())
            clip.hover()
            clip.screenshot(path=str(screenshots / f"film-{width}.png"))
    paired_illustrations = {
        "live-guard-ab": ["guard-enforced-rupees", "logging-only-rupees"],
        "barge-in-ab": ["interruption-server-rupees", "interruption-receiver-rupees"],
    }
    for tab_id, slugs in paired_illustrations.items():
        page.locator(f".case-tabs a[href='#{tab_id}']").click()
        case = page.locator(f"#{tab_id}")
        players = case.locator("audio").all()
        assert [p.get_attribute("src").split("/")[-1] for p in players] == [slug + ".mp3" for slug in slugs]
        # Let both encoded files actually end. A plain local HTTP server may
        # decline range requests, making an artificial seek to EOF unreliable.
        for player in players:
            player.evaluate("el => { el.playbackRate = 8 }")
        case.get_by_role("button", name="Play both clips").click()
        for player in players:
            page.wait_for_function("el => !el.paused && el.currentTime > .05", arg=player.element_handle())
        expect(case.locator(".sequence")).to_have_attribute("aria-pressed", "false", timeout=15000)
    page.locator("a[href='#barge-in-ab']").first.click()
    barge = page.locator("#barge-in-ab")
    expect(barge).to_be_visible()
    assert "1,280 ms" in barge.inner_text() and "90 ms" in barge.inner_text()
    barge.locator(".archive-clip details summary").first.click()
    expect(barge.get_by_text("5.650 s", exact=True)).to_be_visible()
    assert barge.get_by_role("link", name="Historical FLAC").first.get_attribute("href").endswith("/barge-before-1280ms.flac")
    page.goto(url + "#completion")
    expect(page.locator("#completion")).to_have_attribute("open", "")
    expect(page.get_by_role("cell", name="128/180 (71.1%)")).to_be_visible()
    expect(page.get_by_role("cell", name="81/128 (63.3%)")).to_be_visible()
    new_cells = 0
    matched = page.locator("#matched-input")
    if matched.count():
        assert matched.get_attribute("open") is None
        page.goto(url + "#matched-input")
        expect(matched).to_have_attribute("open", "")
        link = matched.get_by_role("link", name="Paired results by scenario").get_attribute("href")
        proof = urljoin(page.url, link)
        if urlsplit(proof).scheme == "file":
            report = json.loads(Path(url2pathname(urlsplit(proof).path)).read_bytes())
        else:
            assert urlsplit(proof).netloc == urlsplit(page.url).netloc
            response = page.request.get(proof)
            assert response.ok
            report = response.json()
        for row, mode in zip(matched.locator("tbody tr").all(),
                             ("authored_text", "recognized_text", "clean_audio"), strict=True):
            arms = [report["arms"][f"{policy}_{mode}"] for policy in ("v0", "v1")]
            assert row.locator("td").all_text_contents()[1:] == [f'{arm["first_passed"]}/{arm["assigned"]}' for arm in arms]
            new_cells += len(arms)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    links = check_local_links(page) if width == 1440 else None
    assert not errors, errors
    assert not off_machine, off_machine
    page.close()
    return {"viewport": [width, height], "first_player_top": round(top["y"]), "first_player_bottom": round(top["y"] + top["height"]),
            "horizontal_overflow": False, "working_clip_seconds": 12.10, "historical_film_seconds": 10.75,
            "caption_cues": 3, "exhibits": 6, "scripted_pair_players_checked": 4,
            "play_pause_sequence_navigation": "passed", "checked_resource_links": links, "matched_input_cells": new_cells,
            "browser_errors": errors, "off_machine_requests": off_machine}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", action="append", help="Local file or loopback page. Repeat to check multiple surfaces.")
    parser.add_argument("--channel", default="chrome", help="Installed Chromium browser channel")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    urls = args.url or [(Path(__file__).resolve().parents[1] / "docs/listen.html").as_uri()]
    for url in urls:
        address = urlsplit(url)
        if address.scheme != "file" and (address.scheme != "http" or address.hostname not in {"localhost", "127.0.0.1", "::1"}):
            parser.error("Supply a local file or a loopback HTTP URL.")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel)
        try:
            surfaces = []
            for i, url in enumerate(urls, 1):
                folder = args.screenshots / str(i) if args.screenshots and len(urls) > 1 else args.screenshots
                checks = [verify(browser, url, w, h, folder) for w, h in [(1440, 900), (390, 844), (320, 740)]]
                surfaces.append({"delivery": urlsplit(url).scheme, "checks": checks})
            print(json.dumps({"browser": browser.version, "surfaces": surfaces}, indent=2))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
