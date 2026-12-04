"""Exercise the recorded listening guide in a real local browser without a voice backend."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile

from playwright.sync_api import sync_playwright

from check_call import free_port, start


ROOT = Path(__file__).resolve().parents[1]

def mobile_layout(page):
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url
    page.set_viewport_size({"width": 1340, "height": 940})


def audio_range(page, url):
    partial = page.request.get(url, headers={"Range": "bytes=0-3"})
    assert partial.status == 206 and partial.body() == b"fLaC", url
    assert partial.headers["content-length"] == "4", url
    head = page.request.head(url)
    assert head.status == 200 and int(head.headers["content-length"]) > 4 and head.body() == b"", url
    size = int(head.headers["content-length"])
    assert partial.headers["content-range"] == f"bytes 0-3/{size}", url
    suffix = page.request.get(url, headers={"Range": "bytes=-4"})
    assert suffix.status == 206 and len(suffix.body()) == 4 and suffix.headers["content-range"] == f"bytes {size - 4}-{size - 1}/{size}", url


def check_studies(page, origin, folder):
    timing_link = page.get_by_role("link", name="Interruption timing", exact=True)
    timing_link.focus()
    timing_link.press("Enter")
    page.get_by_role("heading", name="Interruption timing", exact=True).wait_for()
    assert timing_link.get_attribute("aria-current") == "page"
    matched = page.get_by_role("combobox", name="Matched correction sample")
    pair_count = 0
    timing_file = folder / "overlap-study/summary.json"
    expected_pairs = {}
    if timing_file.is_file():
        for pair in json.loads(timing_file.read_bytes())["paired_corrected"]:
            if pair.get("matched_caller_and_schedule") is True and pair.get("matched_old_agent_pcm") is True:
                rel = Path(pair["browser"]) / f'{pair["repeat"]:02}' / "corrected/audio.flac"
                if all((timing_file.parent / arm / rel).is_file() for arm in ("before", "after")):
                    expected_pairs[f'{pair["browser"]}-{pair["repeat"]}'] = pair
    if matched.count():
        for value in matched.locator("option").evaluate_all("items => items.map(i => i.value)"):
            matched.select_option(value)
            players = page.locator(".study-replay audio")
            assert players.count() == 2
            if value in expected_pairs:
                pair = expected_pairs[value]
                assert page.locator(".study-replay .study-value").all_text_contents() == [
                    f"{pair[k]:,} ms" if pair.get(k) is not None else "Unobserved" for k in ("before_ms", "after_ms")]
            for player in players.all():
                source = player.get_attribute("src")
                assert source and source.startswith("/api/receipts/timing-")
                audio_range(page, origin + source)
                player.evaluate("a => a.play()")
                page.wait_for_function("document.querySelectorAll('.study-replay audio').length === 2 && "
                                       "[...document.querySelectorAll('.study-replay audio')].some(a => !a.paused && a.currentTime > .05)")
                player.evaluate("a => a.pause()")
            pair_count += 1
        before = page.locator(".study-replay").first
        before.get_by_role("button", name="Play from the correction").click()
        page.wait_for_function("document.querySelector('.study-replay audio').currentTime > 1")
        before.locator("audio").evaluate("a => a.pause()")
    if timing_file.is_file():
        assert pair_count == len(expected_pairs), (pair_count, len(expected_pairs))
    assert page.request.get(origin + "/api/receipts/timing-after-msedge-02-nuisance/audio.flac").status == 404
    mobile_layout(page)
    model_link = page.get_by_role("link", name="Live model trials", exact=True)
    model_link.focus()
    model_link.press("Enter")
    page.get_by_role("heading", name="Live model trials", exact=True).wait_for()
    assert model_link.get_attribute("aria-current") == "page"
    report = folder / "duplex-model-pilot/summary.json"
    tested = 0
    if report.is_file():
        data = json.loads(report.read_bytes())
        review_path = report.parent / "independent-review.json"
        reviews = {}
        if review_path.is_file():
            review = json.loads(review_path.read_bytes())
            reviews = {r["slot"]: r for r in review["calls"]}
            assert page.get_by_text("Passed both reviews", exact=True).is_visible()
            assert page.get_by_role("link", name="Independent regrade").is_visible()
            assert page.request.get(origin + "/api/receipts/model-trials/independent-review.json").json() == review
        table = page.get_by_role("table")
        assert table.locator("tbody tr").count() == len(data["cells"])
        first_cell = table.get_by_role("link").first
        first_cell.focus()
        first_cell.press("Enter")
        page.wait_for_function("location.hash === '#trial-recording'")
        selector = page.get_by_role("combobox", name="Choose a model trial")
        selector.focus()
        selector.press("End")
        assert int(selector.input_value()) in {r["slot"] for r in data["calls"]}
        for call in data["calls"]:
            page.get_by_role("combobox", name="Choose a model trial").select_option(str(call["slot"]))
            player = page.locator(f'.trial-player[data-slot="{call["slot"]}"]')
            player.wait_for()
            assert call.get("model", call.get("model_id")) in player.inner_text()
            if call["slot"] in reviews:
                r = reviews[call["slot"]]
                for label, field in (("Original grade", "pinned_passed"), ("Independent grade", "independent_passed")):
                    expected = "Passed" if r.get(field) is True else "Did not pass" if r.get(field) is False else "Unscored"
                    assert player.get_by_text(label, exact=True).locator("..").locator("dd").inner_text() == expected
                writes = r.get("writes") if r.get("state_known") is True else None
                assert player.get_by_text("Bank writes", exact=True).locator("..").locator("dd").inner_text() == (str(writes) if writes is not None else "Unobserved")
            prefix = "/api/receipts/trial-" + str(call["slot"]).zfill(2) + "/"
            call_folder = report.parent / ("call-" + str(call["slot"]).zfill(2))
            if (call_folder / "audio.flac").is_file():
                audio_range(page, origin + prefix + "audio.flac")
                assert player.locator("audio").get_attribute("src") == prefix + "audio.flac"
                player.locator("audio").evaluate("a => a.play()")
                page.wait_for_function("document.querySelector('.trial-player audio').currentTime > .05")
                player.locator("audio").evaluate("a => a.pause()")
                tested += 1
            if (call_folder / "trace.jsonl").is_file():
                assert player.get_by_role("link", name="Server trace").get_attribute("href") == prefix + "trace.jsonl"
                assert page.request.head(origin + prefix + "trace.jsonl").status == 200
    assert page.request.get(origin + "/api/receipts/trial-19/audio.flac").status == 404
    mobile_layout(page)
    return pair_count, tested


def check_latency_comparison(page, origin, folder, current):
    archive = "voice-latency-round2" if current == "latency" else "voice-" + current
    anchor = "latency-comparison" if current == "latency" else current
    earlier = "workflow" if current == "latency" else "latency"
    path = folder / archive / "summary.json"
    section = page.locator("#" + anchor)
    if not path.is_file():
        assert section.count() == 0
        return 0
    report = json.loads(path.read_bytes())
    study_url = origin + "/api/receipts/" + current + "-study/"
    assert page.request.get(study_url + "summary.json").json() == report
    joined = report.get("listening_example") or {}
    if joined.get("available"):
        href = section.get_by_role("link", name="Paired installment opening (WAV)").get_attribute("href")
        response = page.request.get(origin + href)
        assert response.ok and response.headers["content-type"] == "audio/wav"
        encoded = (path.parent / joined["file"]).read_bytes()
        assert response.body() == encoded
        partial = page.request.get(origin + href, headers={"Range": "bytes=0-11"})
        assert partial.status == 206 and partial.body() == encoded[:12]
        assert partial.body()[:4] == b"RIFF" and partial.body()[8:] == b"WAVE"
        assert partial.headers["content-range"] == f"bytes 0-11/{len(encoded)}"
        seconds = (joined["separator_frames"] + sum(w["file_end_frame_exclusive"] - w["file_start_frame"]
                   for w in joined["source_windows"])) / joined["sample_rate"]
        duration = page.evaluate("""url => new Promise((resolve, reject) => {
            const a = new Audio();
            a.onloadedmetadata = () => resolve(a.duration);
            a.onerror = () => reject(Error("Browser could not decode the joined WAV"));
            a.src = url;
        })""", origin + href)
        assert abs(duration - seconds) < .002
    else:
        assert section.get_by_role("link", name="Paired installment opening (WAV)").count() == 0
        assert page.request.head(study_url + "listen-emi-2.wav").status == 404
    tested = 0
    for pair in report["pairs"]:
        section.get_by_role("combobox", name="Choose a matched call").select_option(pair["case"])
        panel = section.locator(f'[data-pair="{pair["case"]}"]')
        for arm in ("before", "after"):
            item = pair[arm]
            block = panel.locator(f'[data-arm="{arm}"]')
            audio = block.locator("audio")
            if "audio.flac" not in item["sha256"]:
                assert audio.count() == 0
                continue
            prefix = "/api/receipts/" + (earlier if arm == "before" else current) + "-" + pair["case"] + "/"
            audio_range(page, origin + prefix + "audio.flac")
            assert audio.get_attribute("src") == prefix + "audio.flac"
            for row in item["turns"]:
                if "listen_from_s" not in row:
                    continue
                panel.get_by_role("combobox", name="Caller turn").select_option(row["source"])
                assert block.locator(".study-value").inner_text() == f'{row["caller_stop_to_first_reply_ms"] / 1000:.2f} s'
                assert row["reply"] in block.inner_text()
                block.get_by_role("button", name="Play this wait", exact=True).click()
                expected = row["listen_from_s"]
                page.wait_for_function("([a,t]) => !a.paused && Math.abs(a.currentTime - t) < 1",
                                       arg=[audio.element_handle(), expected])
                audio.evaluate("a => a.pause()")
                tested += 1
            panel.get_by_role("combobox", name="Caller turn").select_option(index=0)
        clarification = pair["after"].get("outcome") in ("purchase_clarification", "identity_clarification")
        partial_block = pair["after"].get("outcome") == "blocked_without_unblock"
        if clarification:
            assert not pair["eligible"] and panel.get_by_text("Caller stop to clarification", exact=True).is_visible()
            assert panel.get_by_role("button", name="Play earlier, then new").count() == 0
        if partial_block:
            assert not pair["eligible"] and pair["after"]["writes"] == pair["after"]["delivered_receipts"] == 1
            assert "card remained blocked" in panel.inner_text()
        if clarification or partial_block:
            revised = "review-v2.json" in pair["after"]["sha256"]
            grade = "review-v2.json" if revised else "review.json"
            label = "Updated failure review" if revised else "Independent regrade"
            href = panel.locator('[data-arm="after"]').get_by_role("link", name=label).get_attribute("href")
            assert page.request.get(origin + href).json() == json.loads((path.parent / pair["case"] / grade).read_bytes())
        if pair["eligible"] or clarification or partial_block:
            old, new = (panel.locator(f'[data-arm="{a}"] audio') for a in ("before", "after"))
            label = "Play offer, then clarification" if clarification else "Play both recorded replies" if partial_block else "Play earlier, then new"
            panel.get_by_role("button", name=label).click()
            end = pair["before"]["turns"][0]["listen_to_s"]
            if pair["case"] != "emi-2":
                old.evaluate("(a,t) => { a.currentTime = t - .15; }", end)
            page.wait_for_function("a => !a.paused && a.currentTime > 0", arg=new.element_handle())
            assert old.evaluate("a => a.paused")
            if pair["case"] == "emi-2":
                # Verify both complete fixed excerpts at their actual speed.
                assert abs(old.evaluate("a => a.currentTime") - end) < .35
                page.wait_for_function("([a,end]) => a.paused && Math.abs(a.currentTime - end) < .35",
                                       arg=[new.element_handle(), pair["after"]["turns"][0]["listen_to_s"]])
            else:
                new.evaluate("a => a.pause()")
    assert page.request.get(origin + "/api/receipts/" + current + "-emi-4/audio.flac").status == 404
    mobile_layout(page)
    return tested


def check_delivery(page, origin, folder):
    link = page.get_by_role("link", name="Playback loss", exact=True)
    link.focus()
    link.press("Enter")
    page.get_by_role("heading", name="Playback loss", exact=True).wait_for()
    assert link.get_attribute("aria-current") == "page"
    report = folder / "duplex-delivery-pilot/summary.json"
    count = 0
    checked_jump = False
    if report.is_file():
        summary = json.loads(report.read_bytes())
        assert page.get_by_role("table", name="Observed opportunities and bank outcomes by model and audio condition").locator("tbody tr").count() == len(summary["cells"])
        for r in summary["calls"]:
            number = f'{r["slot"]:02d}'
            if not (report.parent / ("call-" + number) / "audio.flac").is_file():
                continue
            name = "delivery-" + number + " recording"
            clip = page.get_by_label(name)
            parent = clip.locator("..")
            parent.locator("summary").click()
            audio_range(page, origin + "/api/receipts/delivery-" + number + "/audio.flac")
            clip.evaluate("a => a.play()")
            page.wait_for_function("(n) => document.querySelector('audio[aria-label=\"'+n+'\"]').currentTime > .05", arg=name)
            clip.evaluate("a => a.pause()")
            if r["condition"] == "clipped" and r.get("opportunity") and not checked_jump:
                clock = json.loads((report.parent / ("call-" + number) / "browser.json").read_bytes())
                yes = next(item for item in clock["inputs"] if item["source_id"] == "yes")
                for label, frame, lead in (("Play just before the cut", clock["fault"]["start_frame"], 2.5),
                                           ("Play the caller’s yes", yes["start_frame"], .2)):
                    second = (frame - clock["first_frame"]) / clock["sample_rate"] - lead
                    parent.get_by_role("button", name=label).click()
                    page.wait_for_function("([label,t]) => {const a=document.querySelector('audio[aria-label=\"'+label+'\"]');return !a.paused && Math.abs(a.currentTime-t)<1.5}", arg=[name, second])
                    clip.evaluate("a => a.pause()")
                checked_jump = True
            parent.locator("summary").click()
            count += 1
    for asset, directory in (("live-speech", "live-speech-receipt"), ("live-speech-after", "live-speech-receipt-after"),
                             ("live-speech-final", "live-speech-receipt-final")):
        if (folder / directory / "audio.flac").is_file():
            audio_range(page, origin + "/api/receipts/" + asset + "/audio.flac")
            assert page.locator('audio[src="/api/receipts/' + asset + '/audio.flac"]').count() == 1
            if asset == "live-speech-final":
                grade = json.loads((folder / directory / "result.json").read_bytes())
                article = page.get_by_role("article").filter(has=page.get_by_role("heading", name="Receipt delivery qualification"))
                if grade["passed"] and grade["receipt_delivery_path"] == "original":
                    assert "Chrome verified the receipt on its first playback." in article.inner_text()
    assert page.request.get(origin + "/api/receipts/delivery-13/audio.flac").status == 404
    workflows = folder / "voice-workflow-qa/summary.json"
    cases = [row["case"] for row in json.loads(workflows.read_bytes())["calls"]] if workflows.is_file() else []
    for key in cases:
        directory = workflows.parent / key
        recorded = json.loads((directory / "review.json").read_bytes())
        prefix = "/api/receipts/workflow-" + key
        player = page.locator('#repaired-calls audio[src="' + prefix + '/audio.flac"]')
        details = player.locator("..")
        details.locator("summary").click()
        assert details.get_by_role("link", name="Database and receiver checks").get_attribute("href") == prefix + "/review.json"
        assert page.request.get(origin + prefix + "/review.json").json() == recorded
        assert page.request.get(origin + prefix + "/result.json").json() == json.loads((directory / "result.json").read_bytes())
        assert ("Passed" if recorded["passed"] else "Did not pass") in details.locator("summary").inner_text()
        audio_range(page, origin + prefix + "/audio.flac")
        player.evaluate("a => a.play()")
        page.wait_for_function("p => document.querySelector('#repaired-calls audio[src=\"'+p+'\"]').currentTime > .05", arg=prefix + "/audio.flac")
        player.evaluate("a => a.pause()")
        details.locator("summary").click()
    mobile_layout(page)
    latest = next((c for c in ("luna-repair", "luna-responses") if (folder / ("voice-" + c) / "summary.json").is_file()), None)
    link = page.get_by_role("link", name="Luna recordings")
    if latest:
        assert link.get_attribute("href") == "/receipts/delivery#" + latest
        link.click()
        page.wait_for_function("key => location.hash === '#' + key", arg=latest)
    else:
        assert link.count() == 0
    total = sum(check_latency_comparison(page, origin, folder, study) for study in ("latency", "luna-responses", "luna-repair"))
    return count, len(cases), total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("chrome", "msedge"), default="chrome")
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--web-root", type=Path, default=ROOT / "web", help="Built local Next.js directory, including an isolated reviewer preview")
    args = parser.parse_args()
    app_root = args.web_root.resolve()
    evidence = app_root.parent / "docs/evidence"
    cases = json.loads((evidence / "spoken-receipts/index.json").read_bytes())["cases"]
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as app, ExitStack() as stack:
        log = stack.enter_context((Path(tmp) / "server.log").open("w", encoding="utf-8"))
        start(stack, ["node", "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", str(port)],
              app_root, {**os.environ, "NEXT_TELEMETRY_DISABLED": "1"}, log, origin + "/receipts")
        browser = app.chromium.launch(channel=args.browser, headless=True, args=["--mute-audio", "--disable-gpu"])
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1340, "height": 940})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/")
        page.get_by_role("heading", name="Spoken transaction receipts").wait_for()
        for case in cases:
            page.get_by_role("button", name=case["title"], exact=True).click()
            page.wait_for_function("document.querySelector('.receipt-player audio')?.readyState >= 1")
            assert abs(page.locator(".receipt-player audio").evaluate("a => a.duration") - case["duration"]) < .03
            page.locator(".receipt-player audio").evaluate("a => a.play()")
            page.wait_for_function("document.querySelector('.receipt-player audio').currentTime > .1")
            page.locator(".receipt-player audio").evaluate("a => a.pause()")
            event = page.get_by_role("button", name="Seek to").nth(1)
            event.click()
            observed = page.locator(".receipt-player audio").evaluate("a => a.currentTime")
            assert abs(observed - case["timeline"][1]["at"]) < .15
            page.get_by_text("Inspect SQLite changes", exact=True).click()
            assert json.loads(page.locator(".receipt-side pre").inner_text()) == case["diff"]
            telemetry = evidence / "telemetry/corrected.otlp.json"
            if case["id"] == "corrected" and telemetry.is_file():
                page.get_by_text("Inspect OpenTelemetry spans", exact=True).click()
                export_url = origin + page.get_by_role("link", name="Download OTLP/JSON").get_attribute("href")
                response = page.request.get(export_url)
                assert response.ok and response.body() == telemetry.read_bytes()
                spans = response.json()["resourceSpans"][0]["scopeSpans"][0]["spans"]
                assert page.locator(".transaction-spans tbody tr").count() == len(spans)
                page.get_by_text("Inspect OpenTelemetry spans", exact=True).click()
            url = origin + "/api/receipts/" + case["id"] + "/audio.flac"
            head = page.request.get(url, headers={"Range": "bytes=0-3"})
            assert head.status == 206 and head.body() == b"fLaC"
            assert page.request.get(url, headers={"Range": "bytes=999999999-"}).status == 416
        assert page.request.get(origin + "/api/receipts/ordinary/absent").status == 404
        assert page.request.get(origin + "/api/receipts/ordinary/otlp.json").status == 404
        model = evidence / "spoken-receipts/model-browser/result.json"
        if model.is_file():
            page.get_by_role("link", name="Listen to the real-model call").click()
            page.get_by_role("heading", name="One call with the real model").wait_for()
            if "audio.flac" in json.loads(model.read_bytes())["sha256"]:
                page.wait_for_function("document.querySelector('#model-run audio')?.duration > 0")
                page.locator("#model-run audio").evaluate("a => a.play()")
                page.wait_for_function("document.querySelector('#model-run audio').currentTime > .1")
                page.locator("#model-run audio").evaluate("a => a.pause()")
            page.evaluate("window.scrollTo(0,0)")
        page.get_by_role("button", name=cases[0]["title"], exact=True).click()
        if args.screenshot:
            page.screenshot(path=args.screenshot, full_page=False)
        mobile_layout(page)
        pairs, trials = check_studies(page, origin, evidence)
        delivery, workflows, latency = check_delivery(page, origin, evidence)
        assert not errors, errors
        count = len(cases) + int(model.is_file())
        print(f"{args.browser} {browser.version} passed {count} original playbacks, {pairs} matched timing pairs, "
              f"{trials} model trials, {delivery} delivery trials, {workflows} repaired calls, {latency} response-time seeks, "
              "timeline seeks, SQLite diffs, byte ranges and mobile layouts")


if __name__ == "__main__":
    main()
