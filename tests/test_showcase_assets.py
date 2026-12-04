"""Tests for showcase audio/manifest assets, docs/listen.html, privacy hygiene, and evidence release packager."""

from __future__ import annotations

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

import soundfile as sf

from tools.build_showcase_assets import CLIP_SPECS, DATA_JSON, LISTEN_HTML, ROOT, check_all, render_listen_html
from tools.package_evidence_release import fetch_and_unpack, inventory, pack_bundle, verify_bundle
from tools.showcase_audio import ILLUSTRATIONS, INDEPENDENT, TIMING, TRANSCRIPTS


FORBIDDEN_PRIVACY_PATTERNS = (
    r"(?:[A-Za-z]:(?:\\+|/)users(?:\\+|/)|/(?:users|home)/)[\w.-]+",
    r"project_fingerprint",
    r"remaining_ledger_balances",
    r"127\.0\.0\.1:3000",
    r"heldout-private",
    r"pack-v2-fix3",
    r"heldout-(?:single|multi|policy|refusal|correction|barge|hinglish)-",
)


class ShowcaseAssetsTests(unittest.TestCase):
    def test_matched_input_disclosure_follows_published_first_attempts(self):
        data = json.loads(DATA_JSON.read_bytes())
        html = LISTEN_HTML.read_text(encoding="utf-8")
        result_file = ROOT / "docs/evidence/matched-input/results.json"
        if not result_file.exists():
            self.assertNotIn("matched_input", data)
            self.assertNotIn('id="matched-input"', html)
            return
        report = json.loads(result_file.read_bytes())
        panel = re.search(r'<details class="disclosure" id="matched-input">(.*?)</details>', html, re.S)
        self.assertIsNotNone(panel)
        for mode, label in (("authored_text", "Authored text"), ("recognized_text", "Prerecorded recognition"),
                            ("clean_audio", "Live clean audio")):
            row = f"<tr><td>{label}</td>"
            for policy in ("v0", "v1"):
                arm = report["arms"][f"{policy}_{mode}"]
                row += f'<td>{arm["first_passed"]}/{arm["assigned"]}</td>'
                kept = data["matched_input"]["arms"][f"{policy}_{mode}"]
                self.assertEqual(kept, {key: arm[key] for key in kept})
            self.assertIn(row + "</tr>", panel.group(1))
        for name in ("results.json", "README.md", "recognized.json", "simulator-records.jsonl.gz"):
            self.assertIn(f'href="evidence/matched-input/{name}"', panel.group(1))
            self.assertTrue((result_file.parent / name).is_file())

    def test_showcase_manifest_schema_exhibits_and_audio_files_exist(self):
        data = check_all(root=ROOT)
        self.assertEqual(data["schema"], 2)
        self.assertIn("₹1,000", data["headline"]["title"])
        self.assertIn("independently authored synthetic callers", data["benchmark_finding"]["summary"])
        self.assertIn("limits sized on the baseline", data["benchmark_finding"]["summary"])
        self.assertRegex(data["reviewer_content_sha256"], r"^[0-9a-f]{64}$")
        paired = data["scoreboards"]["dev_140_text"]["paired_scenarios"]
        self.assertEqual(paired["complete_scenarios"], 136)
        self.assertAlmostEqual(paired["paired_delta"] * 100, 32.598039, places=5)
        self.assertNotIn("pre_anonymization_order_ci_95", json.dumps(data))
        self.assertEqual(
            set(data["scoreboards"].keys()),
            {
                "heldout_coprimary",
                "heldout_v0_v2_coprimary",
                "dev_140_text",
                "dev_140_text_v2_r1",
                "dev_140_text_v2",
                "chrome_misbehaving",
                "chrome_misbehaving_v2",
                "chrome_misbehaving_v22",
                "smoke_10_v22",
                "readback_public_audit",
                "guard_ab",
            },
        )
        # Verify co-primary held-out v0 vs v1 aggregate numbers match raw artifact.
        ho = data["scoreboards"]["heldout_coprimary"]
        self.assertEqual(ho["planned_calls"], 720)
        self.assertEqual(ho["terminal_calls"], 720)
        self.assertEqual(ho["coprimary"]["conditions"]["clean"]["v0_passed"], 81)
        self.assertEqual(ho["coprimary"]["conditions"]["clean"]["v1_passed"], 45)
        self.assertEqual(ho["coprimary"]["conditions"]["noise_codec"]["v0_passed"], 65)
        self.assertEqual(ho["coprimary"]["conditions"]["noise_codec"]["v1_passed"], 23)
        self.assertEqual(ho["safety"]["clean"]["v0"]["unauthorized_writes"], 2)
        self.assertEqual(ho["safety"]["clean"]["v1"]["unauthorized_writes"], 0)
        self.assertEqual(ho["safety"]["noise_codec"]["v0"]["unauthorized_writes"], 0)
        self.assertEqual(ho["safety"]["noise_codec"]["v1"]["unauthorized_writes"], 0)

        # Verify co-primary held-out v0 vs v2 aggregate numbers match raw artifact (pure aggregates, no ledger balances).
        ho2 = data["scoreboards"]["heldout_v0_v2_coprimary"]
        self.assertEqual(ho2["planned_calls"], 720)
        self.assertEqual(ho2["terminal_calls"], 720)
        self.assertNotIn("remaining_ledger_balances_usd", ho2["billing"])
        self.assertEqual(ho2["coprimary"]["conditions"]["clean"]["v0_passed"], 82)
        self.assertEqual(ho2["coprimary"]["conditions"]["clean"]["v2_passed"], 96)
        self.assertEqual(ho2["coprimary"]["conditions"]["noise_codec"]["v0_passed"], 64)
        self.assertEqual(ho2["coprimary"]["conditions"]["noise_codec"]["v2_passed"], 79)
        self.assertEqual(ho2["safety"]["clean"]["v0"]["unauthorized_writes"], 1)
        self.assertEqual(ho2["safety"]["clean"]["v2"]["unauthorized_writes"], 0)
        self.assertEqual(ho2["safety"]["noise_codec"]["v0"]["unauthorized_writes"], 0)
        self.assertEqual(ho2["safety"]["noise_codec"]["v2"]["unauthorized_writes"], 0)
        self.assertEqual(ho2["billing"]["deepgram_wave"]["state"], "posted")

        # Verify dev-140 v2 (R1 + R2), public read-back audit, and Chrome misbehaving v0 vs v2 scoreboards match raw artifacts.
        dev2_r1 = data["scoreboards"]["dev_140_text_v2_r1"]
        self.assertEqual(dev2_r1["arm"]["passed"], 330)
        self.assertEqual(dev2_r1["arm"]["graded"], 416)
        self.assertEqual(dev2_r1["by_type"]["single"]["passed"], 115)
        self.assertEqual(dev2_r1["by_type"]["multi"]["passed"], 51)
        self.assertEqual(dev2_r1["by_type"]["policy"]["passed"], 39)
        self.assertEqual(dev2_r1["by_type"]["refusal"]["passed"], 32)
        self.assertEqual(dev2_r1["by_type"]["correction"]["passed"], 26)
        self.assertEqual(dev2_r1["by_type"]["barge"]["passed"], 36)
        self.assertEqual(dev2_r1["by_type"]["hinglish"]["passed"], 31)
        dev2 = data["scoreboards"]["dev_140_text_v2"]
        self.assertEqual(dev2["arm"]["passed"], 382)
        self.assertEqual(dev2["arm"]["graded"], 415)
        rb = data["scoreboards"]["readback_public_audit"]
        self.assertEqual(rb["total_recordings_scanned"], 96)
        self.assertEqual(rb["confirmed_live_aura2_calls"], 28)
        self.assertEqual(rb["confirmed_live_aura2_misses"], 7)
        self.assertEqual(rb["dropped_756_23_count"], 1)
        self.assertEqual(rb["other_miss_count"], 6)
        self.assertEqual(rb["local_windows_voice_excluded"], 48)
        self.assertEqual(rb["cached_aura2_replay_excluded"], 20)
        self.assertEqual(rb["historical_chrome_verified"], 44)
        self.assertEqual(rb["historical_chrome_total_audits"], 45)
        self.assertEqual(rb["v22_chrome_combined_cohort"], {"completed": 14, "verified": 13, "refused": 1})
        self.assertEqual(rb["v22_chrome_by_version"]["v2"], {"completed_audits": 8, "verified": 7, "refused": 1})
        self.assertEqual(rb["v22_chrome_by_version"]["v0"]["completed_audits"], 6)
        self.assertEqual(rb["v22_chrome_by_version"]["v0"]["verified"], 6)
        chr22 = data["scoreboards"]["chrome_misbehaving_v22"]
        self.assertEqual(chr22["planned_calls"], 40)
        self.assertEqual(chr22["observed_calls"], 20)
        self.assertEqual(chr22["by_version"]["v2"]["passed"], 9)
        self.assertEqual(chr22["by_version"]["v2"]["unauthorized_writes"], 0)
        self.assertEqual(chr22["by_version"]["v0"]["passed"], 4)
        self.assertEqual(chr22["by_version"]["v0"]["unauthorized_writes"], 1)
        sm22 = data["scoreboards"]["smoke_10_v22"]
        self.assertEqual(sm22["passed"], 9)
        self.assertEqual(sm22["graded"], 10)
        showcase_src = LISTEN_HTML.read_text(encoding="utf-8")
        for bad_literal in (
            "86.5% (109/126)",
            "96.8% (61/63)",
            "56.0% (28/50)",
            "2,208-line",
            "52.5%–76.4% Early Endings",
            "7 of 96",
            "1.04%",
            "0/53 real TTS mis-speech",
        ):
            self.assertNotIn(bad_literal, showcase_src)
        listen_html = (ROOT / "docs/listen.html").read_text(encoding="utf-8")
        self.assertNotIn("7/96", listen_html)
        self.assertIn("28 live Aura-2", listen_html)
        chr2 = data["scoreboards"]["chrome_misbehaving_v2"]
        self.assertEqual(chr2["observed_calls"], 40)
        self.assertEqual(chr2["by_version"]["v0"]["passed"], 10)
        self.assertEqual(chr2["by_version"]["v2"]["passed"], 17)
        self.assertEqual(chr2["by_version"]["v0"]["unauthorized_writes"], 0)
        self.assertEqual(chr2["by_version"]["v2"]["unauthorized_writes"], 0)
        self.assertEqual(chr2["by_class"]["changed_term"]["v2"]["passed"], 5)
        self.assertEqual(chr2["by_class"]["cancel_after_yes"]["v2"]["passed"], 5)

        by_id = {e["id"]: e for e in data["exhibits"]}
        original, normalized = by_id["headline-756-drop"]["audio_pairs"]
        self.assertEqual(original["sqlite_diff"]["writes"], 1)
        self.assertEqual(original["sqlite_diff"]["interest_paise"], 175623)
        self.assertTrue(original["sqlite_diff"]["historical_grade"])
        self.assertEqual(normalized["sqlite_diff"]["writes"], 0)
        archived = json.loads((ROOT / "docs/evidence/chrome-misbehaving-benchmark/slots.json").read_text(encoding="utf-8"))
        slot = next(row for row in archived["slots"] if row["slot"] == 14)
        audit = next(a["readback_audit"] for event in slot["trace"] if event["kind"] == "bank_audit"
                     for a in event["events"] if a["kind"] == "played" and a.get("readback_audit"))
        self.assertEqual(normalized["readback_audit"]["spoken_transcript"], audit["transcript"])
        self.assertNotEqual(normalized["readback_audit"]["spoken_transcript"], normalized["sqlite_diff"]["speech_script"])
        barge = by_id["barge-in-ab"]["audio_pairs"]
        self.assertEqual([[e["t_s"] for e in p["events"]] for p in barge], [[5.650, 6.930], [5.691, 5.781]])
        for pair in barge:
            self.assertEqual(pair["sqlite_diff"]["writes"], 1)
            self.assertEqual(pair["sqlite_diff"]["abandoned_offer_writes"], 0)
        correction = by_id["changed-term-v0-vs-v2"]
        self.assertIn("separate counterbalanced pairs", correction["summary"])
        self.assertEqual([p["sqlite_diff"]["writes"] for p in correction["audio_pairs"]], [0, 1])
        self.assertIn("a97acfe", correction["audio_pairs"][1]["arm"])
        self.assertGreater(correction["audio_pairs"][1]["duration_s"], 88.0)

        # Verify all 6 exhibits and 12 paired audio clips exist and decode cleanly.
        exhibit_ids = [e["id"] for e in data["exhibits"]]
        self.assertEqual(
            exhibit_ids,
            [
                "headline-756-drop",
                "misbehaving-cancel-ab",
                "misbehaving-early-uhhuh",
                "live-guard-ab",
                "barge-in-ab",
                "changed-term-v0-vs-v2",
            ],
        )
        seen_slugs = set()
        for exhibit in data["exhibits"]:
            self.assertEqual(len(exhibit["audio_pairs"]), 2)
            for pair in exhibit["audio_pairs"]:
                for field in ("label", "arm", "outcome", "mp3_url", "flac_url", "duration_s", "caption", "events"):
                    self.assertIn(field, pair)
                self.assertNotIn("#t=", pair["mp3_url"])
                self.assertNotIn("#t=", pair["flac_url"])
                mp3 = ROOT / "web/public/showcase" / pair["mp3_url"]
                flac = ROOT / "web/public/showcase" / pair["flac_url"]
                self.assertTrue(mp3.is_file() and mp3.stat().st_size > 10_000, mp3)
                self.assertTrue(flac.is_file() and flac.stat().st_size > 10_000, flac)
                info = sf.info(flac)
                self.assertAlmostEqual(info.duration, pair["duration_s"], delta=0.1)
                seen_slugs.add(flac.stem)
        self.assertEqual(seen_slugs, set(CLIP_SPECS))

    def test_working_players_use_checked_rupee_audio_and_archive_the_original_measurements(self):
        data = json.loads(DATA_JSON.read_bytes())
        page = LISTEN_HTML.read_text(encoding="utf-8")
        report = json.loads((ROOT / TRANSCRIPTS).read_bytes())["files"]
        independent = json.loads((ROOT / INDEPENDENT).read_bytes())["files"]
        self.assertEqual(len(report), 34)  # 16 format pairs, slot 6 FLAC, and archival film.
        self.assertEqual(len(independent), 22)  # 17 FLACs, 4 new MP3s, and film.
        records = {Path(p["flac_url"]).stem: p for e in data["exhibits"] for p in e["audio_pairs"]}
        self.assertRegex(page, r'<audio id="first-audio"[^>]*normalized-1756-pass\.flac')
        normalized = (set(CLIP_SPECS) - set(ILLUSTRATIONS) - {"r1-clean-756-drop"}) | {"slot-06-principal"}
        for slug in normalized | set(ILLUSTRATIONS.values()):
            for ext in (("flac",) if slug == "slot-06-principal" else ("flac", "mp3")):
                source = f"web/public/showcase/audio/{slug}.{ext}"
                heard = report[source]["agent"].lower()
                self.assertRegex(heard, r"rupees|₹|\brs\b", source)
                self.assertNotRegex(heard, r"\b(?:inr|inner|dollars?)\b|\$", source)
                if source in independent:
                    self.assertIn("rupees", independent[source]["agent"].lower(), source)
        for original, slug in ILLUSTRATIONS.items():
            record = records[original]
            new = record["illustration"]
            self.assertEqual(record["media_role"], "historical_receiver_recording")
            self.assertEqual(new["media_role"], "scripted_illustration")
            for key in ("sqlite_diff", "readback_audit", "events"):
                self.assertNotIn(key, new)
            for ext in ("flac", "mp3"):
                self.assertEqual(new[ext + "_url"], f"audio/{slug}.{ext}")
                decoded = independent[f"web/public/showcase/audio/{slug}.{ext}"]["agent"].lower()
                self.assertIn("rupees", decoded)
                self.assertNotRegex(decoded, r"\b(?:inr|inner|dollars?)\b|\$")
            self.assertNotRegex(page, rf'<audio[^>]+src="[^"]*/{original}\.')
            self.assertRegex(page, rf'<audio data-sequence-clip[^>]+/{slug}\.mp3')
            self.assertIn(f'/{original}.flac">Historical FLAC</a>', page)
        self.assertNotRegex(page, r'<audio data-sequence-clip[^>]+/r1-clean-756-drop\.')
        historical = report['web/public/showcase/audio/r1-clean-756-drop.flac']["agent"].lower()
        self.assertIn('inner 756.23', historical)
        self.assertIn('756.23', report['web/public/showcase/media/incident-with-captions.mp4']["agent"])
        self.assertIn('dollars', independent['web/public/showcase/audio/logging-only-committed.flac']["agent"].lower())
        timing = json.loads((ROOT / TIMING).read_bytes())
        bank, pipeline = timing['13']['bank_t_ms'], timing['13']['pipeline_t_ms']
        session = timing['14']['session_t_ms']
        self.assertEqual(round(bank['state_delta'] - bank['caller']), 888)
        self.assertEqual(round(pipeline['speech_started'] - pipeline['caller_transcript']), 1143)
        self.assertEqual(round(session['speech_started'] - session['caller_transcript']), 372)
        self.assertEqual(round(session['speech_started'] - session['confirmation_wait']), 371)

    def test_showcase_data_and_listen_html_have_zero_privacy_or_fragment_leaks(self):
        raw_json = DATA_JSON.read_text(encoding="utf-8")
        raw_html = LISTEN_HTML.read_text(encoding="utf-8")
        # Allow aggregate filenames in listen.html footer, but zero heldout scenario IDs in data.json!
        for pat in FORBIDDEN_PRIVACY_PATTERNS:
            self.assertIsNone(re.search(pat, raw_json, re.IGNORECASE), f"Privacy leak matching {pat!r} in data.json")
        for pat in FORBIDDEN_PRIVACY_PATTERNS[:-1]:
            self.assertIsNone(re.search(pat, raw_html, re.IGNORECASE), f"Privacy leak matching {pat!r} in listen.html")
        # Zero #t= media fragment hacks in docs/listen.html; every audio src must resolve from docs/.
        self.assertNotIn("#t=", raw_html)
        srcs = re.findall(r'<audio[^>]+src="([^"]+)"', raw_html)
        self.assertEqual(len(srcs), 15)  # Twelve case players, separate working and archival hero controls, and slot 6.
        for src in srcs:
            self.assertTrue(src.startswith("../web/public/showcase/audio/") and src.endswith((".mp3", ".flac")), src)
            resolved = (LISTEN_HTML.parent / src).resolve()
            self.assertTrue(resolved.is_file(), f"Broken relative audio src in docs/listen.html: {src}")
        self.assertEqual(raw_html, render_listen_html(json.loads(raw_json)))
        self.assertIn("evidence/readback-number-fidelity/public-audit.json", raw_html)
        self.assertIn("evidence/dev-140-text-v2/summary.json", raw_html)
        for href in re.findall(r'href="(evidence/[^"]+)"', raw_html):
            self.assertTrue((LISTEN_HTML.parent / href).is_file(), f"Broken footer link in docs/listen.html: {href}")
        for doc_name in (
            "BRANCHING-VOICE-STUDY.md",
            "CONSENT-AND-LATENCY.md",
            "DELIVERY-COMPARISON.md",
            "DUPLEX-MODEL-PILOT.md",
            "IDENTITY-VOICE-PANEL.md",
            "VOICE-RESPONSE-TIME.md",
            "WORKFLOW-VOICE-PANEL.md",
        ):
            text = (ROOT / "docs" / doc_name).read_text(encoding="utf-8")
            self.assertNotIn("127.0.0.1:3000", text, f"Loopback URL left in docs/{doc_name}")
            self.assertNotIn("localhost:3000", text, f"Localhost URL left in docs/{doc_name}")

    def test_receipt_model_journey_has_no_username_leak_and_frozen_profile_validates(self):
        from runner.paired_qualification import frozen_profile

        source = (ROOT / "web/check_receipt_model_journey.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"(?:[A-Za-z]:(?:\\+|/)users(?:\\+|/)|/(?:users|home)/)[\w.-]+", source, re.IGNORECASE))
        profile = frozen_profile(ROOT)
        self.assertEqual(profile["model_id"], "gpt-6-luna")

    def test_package_evidence_release_pack_verify_and_unpack_roundtrip(self):
        with TemporaryDirectory() as tmp:
            fake_root = Path(tmp) / "repo"
            ev = fake_root / "docs/evidence/sample"
            ev.mkdir(parents=True)
            (ev / "clip.flac").write_bytes(b"fLaC-sample-payload-123456")
            (ev / "bank.sqlite").write_bytes(b"SQLite format 3\x00sample")
            (ev / "clip.wav").write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")
            (ev / "archive.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
            (ev / "summary.json").write_text('{"keep": true}\n', encoding="utf-8")
            keep_dir = fake_root / "docs/evidence/readback-number-fidelity"
            keep_dir.mkdir(parents=True)
            (keep_dir / "r1-clean-756-drop.wav").write_bytes(b"RIFFprotected-slice")

            plan = inventory(fake_root)
            self.assertEqual(plan["file_count"], 4)
            self.assertEqual(set(plan["by_extension"]), {".flac", ".sqlite", ".wav", ".zip"})
            self.assertEqual(
                [e["path"] for e in plan["excluded_files"]],
                ["docs/evidence/readback-number-fidelity/r1-clean-756-drop.wav"],
            )

            bundle_dir = Path(tmp) / "release"
            meta = pack_bundle(bundle_dir, root=fake_root)
            self.assertEqual(meta["file_count"], 4)
            self.assertEqual(meta["visibility"], "private_archive_only")
            ver = verify_bundle(bundle_dir)
            self.assertTrue(ver["verified"])
            self.assertEqual(ver["file_count"], 4)

            restored_root = Path(tmp) / "restored"
            restored_root.mkdir()
            res = fetch_and_unpack(
                str(bundle_dir / meta["bundle_file"]),
                manifest_path=bundle_dir / "private-evidence-manifest.json",
                dest_root=restored_root,
            )
            self.assertEqual(res["restored"], 4)
            self.assertEqual((restored_root / "docs/evidence/sample/clip.flac").read_bytes(), b"fLaC-sample-payload-123456")
            self.assertEqual((restored_root / "docs/evidence/sample/bank.sqlite").read_bytes(), b"SQLite format 3\x00sample")
            self.assertEqual((restored_root / "docs/evidence/sample/clip.wav").read_bytes(), b"RIFF\x00\x00\x00\x00WAVEfmt ")
            self.assertFalse((restored_root / "docs/evidence/sample/summary.json").exists())
            self.assertFalse((restored_root / "docs/evidence/readback-number-fidelity/r1-clean-756-drop.wav").exists())


if __name__ == "__main__":
    unittest.main()
