"""Release integrity, archive privacy and isolated public-install regressions. All sensitive examples are invented."""

from __future__ import annotations

from collections import Counter
import gzip
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_DNS, uuid5
import zipfile

from tools import build_showcase_assets, check_secrets, export_public_repo
from tools import public_privacy as privacy
from tools.release_git import commit_id


ROOT = Path(__file__).resolve().parents[1]


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class PublicExportTests(unittest.TestCase):
    def setUp(self):
        invented = sha256(b"invented privacy regression values").hexdigest()
        self.request = "req_" + invented[:26]
        self.response = "resp_" + invented[:28]
        self.speech_id = str(uuid5(NAMESPACE_DNS, "disposable.example.invalid"))
        self.fingerprint = invented[:16]
        self.reading = f"{31 + 7}.{157 * 349}"
        self.machine = "D:" + "\\".join(["", "Users", "synthetic-reviewer", "example"])
        self.other_home = "/" + "/".join(["Users", "synthetic-reviewer", "project"])

    def test_strict_covers_code_prose_compressed_archives_and_database_rows(self):
        db = sqlite3.connect(":memory:")
        try:
            db.execute("create table receipts (request_id text, evidence text)")
            db.execute("insert into receipts values (?, ?)", (self.request, self.speech_id))
            database = db.serialize()
        finally:
            db.close()
        sample = {"project_fingerprint": self.fingerprint, "opening_deepgram_usd": self.reading,
                  "stt_request_ids": [self.speech_id], "response_id": self.response}
        body = json.dumps(sample).encode()
        cases = {
            "tests/example.py": ("case = " + repr({"project_fingerprint": self.fingerprint})).encode(),
            "runner/account.py": ("a = " + repr(self.response)).encode(),
            "tools/diagnostic.txt": self.machine.encode(),
            "other/file.txt": self.other_home.encode(),
            "notes/report.md": f"The provider balance fell from \x24{self.reading} to \x24{self.reading}.".encode(),
            "notes/credits.md": ("The owner confirmed " + chr(36) + self.reading + " of OpenAI credit.").encode(),
            "results/file.json": body,
            "data/payload.jsonl.gz": gzip.compress(body),
            "docs/evidence/example.zip": _make_zip({"child.zip": _make_zip({"rows.json.gz": gzip.compress(body)})}),
            "tools/data.sqlite": database,
            "tools/test-fixture.zip": _make_zip({"db.sqlite": database}),
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, data in cases.items():
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            scanned, problems = check_secrets.inspect_tree(root, True, list(cases))
            self.assertEqual(scanned, len(cases))
            self.assertEqual(set(problems), set(cases))
            counts = check_secrets.report(scanned, problems)["classes"]
            for kind in ("req_ids_anonymized", "resp_ids_anonymized", "uuid_ids_anonymized",
                         "balance_or_fingerprint_fields_removed", "paths_redacted", "prose_balance_readings_removed"):
                self.assertGreater(counts[kind], 0)

    def test_scrub_preserves_costs_and_repeated_joins_in_nested_archives(self):
        sample = {
            "project_fingerprint": self.fingerprint, "source": "Deepgram project balances",
            "opening_usd": self.reading, "total_usd": self.reading, "grants": [{"amount": self.reading}],
            "remaining_ledger_balances_usd": {"speech": self.reading},
            "actual_debit_nusd": 37015, "balance_drop_nusd": 746, "bank": {"balance": 200},
            "request_id": self.request, "response_id": self.response, "mirror": self.request,
            "stt_request_ids": [self.speech_id], "file": self.machine,
        }
        wav = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00"
        raw = _make_zip({"clip.wav": wav, "nested.zip": _make_zip(
            {"records.jsonl.gz": gzip.compress(json.dumps(sample).encode() + b"\n")})})
        stats = {}
        clean, changed = export_public_repo.scrub_zip_bytes(raw, stats)
        self.assertTrue(changed)
        self.assertEqual(privacy.findings("evidence.zip", clean), {})
        with zipfile.ZipFile(io.BytesIO(clean)) as outer:
            self.assertEqual(outer.read("clip.wav"), wav)
            with zipfile.ZipFile(io.BytesIO(outer.read("nested.zip"))) as nested:
                record = json.loads(gzip.decompress(nested.read("records.jsonl.gz")))
        self.assertEqual(record["actual_debit_nusd"], 37015)
        self.assertEqual(record["balance_drop_nusd"], 746)
        self.assertEqual(record["bank"], {"balance": 200})
        for field in ["project_fingerprint", "opening_usd", "total_usd", "grants", "remaining_ledger_balances_usd"]:
            self.assertNotIn(field, record)
        self.assertEqual(record["request_id"], record["mirror"])
        self.assertEqual(record["response_id"], privacy.pseudonym("resp", self.response))
        self.assertTrue(record["response_id"].startswith("resp_"))
        self.assertIsNone(privacy.PROVIDER_ID.search(record["response_id"]))
        self.assertEqual(record["stt_request_ids"], [privacy.pseudonym("dg", self.speech_id)])
        self.assertNotIn("synthetic-reviewer", record["file"])
        self.assertEqual(clean, export_public_repo.scrub_zip_bytes(raw, {})[0])

    def test_compact_dev_writer_keeps_public_join_keys_and_posts(self):
        from runner.paired_dev_text import export_compact_calls
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "public-dev"
            src.mkdir()
            row = {"response_id": self.response, "provider_receipts": [{"response_id": self.response}],
                   "project_fingerprint": self.fingerprint, "closing_usd": self.reading, "posted_nusd": 1234}
            (src / "calls.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
            target = export_compact_calls(src, root / "public")
            self.assertEqual(privacy.findings(target.name, target.read_bytes()), {})
            clean = json.loads(gzip.decompress(target.read_bytes()))
            self.assertEqual(clean["response_id"], clean["provider_receipts"][0]["response_id"])
            self.assertTrue(clean["response_id"].startswith("resp_"))
            self.assertEqual(clean["posted_nusd"], 1234)
            self.assertNotIn("project_fingerprint", clean)
            self.assertNotIn("closing_usd", clean)

    def test_historical_planning_input_is_scrubbed_by_column(self):
        usd = chr(36)
        funding = usd + self.reading
        public = usd + "17"
        rupee_input = "INR " + "6,321"
        lines = [
            "| Source | Owner's planning input | Proposed project ceiling |",
            "| --- | --- | --- |",
            f"| OpenAI API | {funding}, expires in December. Exact remaining balance unverified. | "
            f"**{public} total**, including {usd}2 for calibration. Use this balance for the selected model. |",
            f"| Google Cloud | About {rupee_input}. Grant type unverified. | **{usd}0**. |",
            f"| Operator's cash | Project ceiling {rupee_input}. | **INR 0 planned**. |",
            f"| Other provider | About {usd}7–13 each. | {public} |",
            f"| Another source | Around 6,543 rupees. Expiry unverified. | {public} |",
            f"| Remaining credit | Roughly 987 in a private account. | {public} |",
        ]
        source = "\n".join(lines).encode()
        self.assertTrue(privacy.findings("docs/COST.md", source))
        cleaned = privacy.clean_payload("docs/COST.md", source, Counter())
        output = cleaned.decode().splitlines()
        for original, scrubbed in zip(lines[2:], output[2:], strict=True):
            self.assertEqual(original.split("|")[3], scrubbed.split("|")[3])
            self.assertIn("[balance withheld]", scrubbed.split("|")[2])
        self.assertNotIn(funding, cleaned.decode())
        self.assertNotIn(rupee_input, cleaned.decode())
        self.assertNotIn("–13", cleaned.decode())
        self.assertNotIn("6,543", cleaned.decode())
        self.assertNotIn("987", cleaned.decode())
        self.assertEqual(privacy.findings("docs/COST.md", cleaned), {})

    def test_private_readings_and_public_costs_can_share_a_sentence_or_table(self):
        usd = chr(36)
        opening, closing = usd + self.reading, usd + "26.54321"
        charge, debit, cap = usd + "0.0173", usd + "0.0427", usd + "19"
        lines = [
            f"The provider balance fell from {opening} to {closing}, an actual debit of {debit}.",
            f"The {charge} OpenAI charge and {debit} speech debit reconciled to usage and balance readings.",
            f"The calibration ledger showed {closing} available in the {cap} calibration scope.",
            f"The owner confirmed {opening} of OpenAI credit, and the calls cost {charge}.",
            f"The {opening} OpenAI and {closing} Deepgram credits support gross project ceilings of {cap}.",
            "",
            "| Test | Closing balance | Posted debit |",
            "| --- | --- | --- |",
            f"| Opening replay | {closing} | {debit} |",
        ]
        clean = privacy.clean_payload("study.md", "\n".join(lines).encode(), Counter()).decode()
        self.assertNotIn(opening, clean)
        self.assertNotIn(closing, clean)
        for evidence in (charge, debit, cap):
            self.assertEqual(clean.count(evidence), "\n".join(lines).count(evidence))
        self.assertEqual(privacy.findings("study.md", clean.encode()), {})

    def test_each_mixed_balance_frame_is_scrubbed_and_idempotent(self):
        usd = chr(36)
        start = usd + self.reading
        end = usd + "26.54"
        public_debit = usd + "0.04567"
        legacy_marker = usd + "withheld"
        marker = privacy.BALANCE_WITHHELD
        readings = json.dumps({"closing_usd": self.reading}).encode()
        known = privacy.source_values([("readings.json", readings)])
        self.assertIsNotNone(known)
        frames = [
            "The speech account moved from {} to {}, after which the charge posted.",
            "The project balance fell from {} to {}, and the debit reconciled.",
            "Its isolated opening and closing project balances were {} and {}.",
            "Its balance went from {} to {}. Each closing reading matched the next opening.",
        ]
        cases = [
            ("source discovery", start, end, known, 1),
            ("legacy marker", legacy_marker, end, None, 1),
            ("masked opening", marker, end, None, 0),
            ("masked closing", end, marker, None, 0),
            ("USD marker", end, "USD WITHHELD", None, 1),
            ("emphasized", f"**{legacy_marker}**", f"**{end}**", None, 1),
        ]
        for frame in frames:
            for name, left, right, known_readings, normalized in cases:
                with self.subTest(frame=frame, case=name):
                    suffix = f" The actual debit was {public_debit}."
                    raw = (frame.format(left, right) + suffix).encode()
                    counts = Counter()
                    actual = privacy.clean_payload("notes.md", raw, counts, known_readings)
                    masked = f"**{marker}**" if name == "emphasized" else marker
                    self.assertEqual(actual, (frame.format(masked, masked) + suffix).encode())
                    expected_counts = Counter(
                        prose_balance_readings_removed=1,
                        prose_balance_markers_normalized=normalized,
                        source_values_removed=int(known_readings is not None),
                    )
                    self.assertEqual(+counts, +expected_counts)
                    self.assertEqual(privacy.findings("notes.md", actual, known_readings), {})
                    self.assertEqual(privacy.clean_payload("notes.md", actual, Counter(), known_readings), actual)

    def test_strict_scanner_flags_unknown_mixed_readings_inside_archives(self):
        usd = chr(36)
        raw = f"The readings were bookended by {usd}withheld and {usd}26.54.".encode()
        hypothetical = {"unresolved_mixed_balance_readings": 1}
        self.assertEqual(privacy.clean_payload("operator.md", raw, Counter()), raw)
        self.assertEqual(privacy.findings("operator.md", raw), hypothetical)
        for name, archived in {
            "operator.md.gz": gzip.compress(raw),
            "operator.zip": _make_zip({"nested.md.gz": gzip.compress(raw)}),
        }.items():
            with self.subTest(name=name):
                self.assertEqual(privacy.findings(name, archived), hypothetical)

    def test_private_links_are_removed_without_removing_public_measurements(self):
        private = {"docs/evidence/archived.wav", "docs/evidence/archived.sqlite"}
        raw = (
            "The candidate received the offer in 2.75 seconds. [Original WAV](evidence/archived.wav) · "
            "[Public timing](evidence/timing.json) · [Original database](evidence/archived.sqlite)\n\n"
            "The [archived database](evidence/archived.sqlite) showed one write. "
            "[Grade](evidence/grade.json)\n\n"
            "The original script played to completion. [Private CI](https://github.com/example/"
            "voice-agent-battery/actions/runs/42)\n"
        ).encode()
        actual = export_public_repo.public_document("docs/STUDY.md", raw, private)
        self.assertEqual(actual, (
            "The candidate received the offer in 2.75 seconds. [Public timing](evidence/timing.json)\n\n"
            "The archived database showed one write. [Grade](evidence/grade.json)\n\n"
            "The original script played to completion.\n"
        ).encode())

    def test_mock_bank_speech_survives_export_alongside_provider_balance_readings(self):
        speech = "Your available balance is " + "123.45."
        record = {
            "transcript": [{"role": "agent", "text": speech, "played_text": speech}],
            "audit": [{"kind": "played", "text": speech, "completed": True}],
            "bank": {"available_balance_paise": 12345, "balance": 3},
            "settlement": {"closing_usd": self.reading, "actual_debit_nusd": 741, "balance_drop_nusd": 646},
            "operator_note": "The provider balance was " + self.reading + ".",
        }
        raw = json.dumps(record).encode() + b"\n"
        cleaned = privacy.clean_payload("evidence/smoke.jsonl", raw, Counter())
        result = json.loads(cleaned)
        self.assertEqual(result["transcript"], record["transcript"])
        self.assertEqual(result["audit"], record["audit"])
        self.assertEqual(result["bank"], record["bank"])
        self.assertEqual(result["settlement"], {"actual_debit_nusd": 741, "balance_drop_nusd": 646})
        self.assertNotIn(self.reading, result["operator_note"])
        self.assertEqual(privacy.findings("evidence/smoke.jsonl", cleaned), {})

    def test_frozen_home_relative_label_exception_is_bound_to_path_and_bytes(self):
        raw = (ROOT / privacy.FROZEN_RELATIVE_PATH).read_bytes()
        self.assertEqual(privacy.findings(privacy.FROZEN_RELATIVE_PATH, raw), {})
        self.assertGreater(privacy.findings("another/source.py", raw)["paths_redacted"], 0)
        self.assertGreater(privacy.findings(privacy.FROZEN_RELATIVE_PATH, raw + b"# changed")["paths_redacted"], 0)

    def test_source_binds_to_git_tree_and_all_objects_include_unreachable_blobs(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            source.mkdir()
            def git(where, *args, data=None):
                return subprocess.check_output(["git", "-C", str(where), *args], input=data, stderr=subprocess.DEVNULL)
            git(source, "init", "-q", "-b", "main")
            (source / "README.md").write_text("First public version.\n", encoding="utf-8")
            (source / "STATUS.md").write_text("Private operations notes.\n", encoding="utf-8")
            (source / "evidence.json").write_text(json.dumps({
                "response_id": self.response, "closing_usd": self.reading,
            }), encoding="utf-8")
            usd = chr(36)
            payload = f"The account moved from {usd}{self.reading} to {usd}26.54. The debit was {usd}0.77.\n".encode()
            (source / "docs").mkdir()
            (source / "docs/COST.md").write_bytes(payload)
            (source / "evidence.zip").write_bytes(_make_zip({"cost.md.gz": gzip.compress(payload, mtime=0)}))
            executable = source / "verify.sh"
            executable.write_bytes(b"#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
            git(source, "add", "--all")
            git(source, "update-index", "--chmod=+x", "verify.sh")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "source")
            for tag in export_public_repo.FROZEN_TAGS:
                git(source, "tag", tag)
            rev = commit_id(source, "HEAD")
            (source / "README.md").write_text("Staged edit\n", encoding="utf-8")
            git(source, "add", "README.md")
            (source / "README.md").write_text("Also unstaged\n", encoding="utf-8")
            (source / "untracked.txt").write_text("Untracked\n", encoding="utf-8")
            mock_manifest = {"shared_files_lf_sha256": {}, "source_commit": rev}
            example_archive = _make_zip({"simulated.py": b"fixture = True\n"})
            with (patch("tools.verify_frozen_archive.build", return_value=mock_manifest),
                  patch("tools.verify_frozen_archive.historical_v2_source_archive", return_value=example_archive)):
                a = export_public_repo.export_clean_repo(base / "a", root=source, source=rev)
                b = export_public_repo.export_clean_repo(base / "b", root=source, source=rev)
            self.assertEqual(a["export_commit"], b["export_commit"])
            self.assertEqual(a["source_commit"], rev)
            snapshot_tree = git(base / "a", "rev-parse", "HEAD^{tree}").decode().strip()
            stamp = int(git(base / "a", "show", "-s", "--format=%ct", "HEAD"))
            self.assertEqual(export_public_repo.snapshot_commit_id(snapshot_tree, stamp), a["export_commit"])
            self.assertIn("First public version", (base / "a/README.md").read_text(encoding="utf-8"))
            self.assertFalse((base / "a/untracked.txt").exists())
            self.assertTrue(git(base / "a", "ls-tree", "HEAD", "verify.sh").startswith(b"100755 blob"))
            self.assertEqual(git(base / "a", "status", "--porcelain"), b"")
            expected = ("The account moved from [balance withheld] to [balance withheld]. "
                        f"The debit was {usd}0.77.\n").encode()
            self.assertEqual((base / "a/docs/COST.md").read_bytes(), expected)
            with zipfile.ZipFile(base / "a/evidence.zip") as archive:
                self.assertEqual(gzip.decompress(archive.read("cost.md.gz")), expected)
            status = (base / "a/STATUS.md").read_text(encoding="utf-8")
            self.assertIn("1 December 2026", status)
            self.assertIn("docs/evidence/chrome-misbehaving-benchmark-v22/summary.json", status)
            self.assertNotIn("Private operations notes", status)
            self.assertEqual(a["privacy_checks"]["tracked_worktree"], {
                "screened": 9, "flagged": 0, "classes": {},
            })
            self.assertEqual(a["privacy_checks"]["all_git_objects"]["flagged"], 0)
            self.assertEqual(a["scrub_summary"]["prose_balance_readings_removed"], 2)
            self.assertEqual(check_secrets.inspect_tree(base / "a", True)[1], {})
            git(base / "a", "remote", "add", "origin", str(base / "b"))
            with self.assertRaisesRegex(ValueError, "Install the candidate"):
                export_public_repo.verify_clean_export(base / "a", source=rev, source_root=source)
            git(base / "a", "hash-object", "-w", "--stdin", data=self.response.encode())
            _, issues = check_secrets.inspect_objects(base / "a")
            self.assertEqual(sum(c["resp_ids_anonymized"] for c in issues.values()), 1)

    def test_relocated_links_are_rebased_and_omitted_logs_point_at_their_public_page(self):
        moved = export_public_repo.relocate_links(
            "[Rules](../bank/RULES.md) · [Status](../STATUS.md#latest) · [Self](#top) · [Peer](BENCHMARKS.md)"
            " · [Web](https://example.invalid/DEV-READ.md) · [Handoff](../HANDOFF.md#private-section)\n",
            "docs/DEV-READ.md")
        self.assertEqual(moved, (
            "[Rules](../../bank/RULES.md) · [Status](../../STATUS.md#latest) · [Self](#top) · [Peer](../BENCHMARKS.md)"
            " · [Web](https://example.invalid/DEV-READ.md) · [Handoff](../PUBLIC-RELEASE-PLAN.md)\n"))
        inbound = export_public_repo.relocate_links(
            "[Sample](docs/DEV-READ.md#first-ten) · ![Figure](docs/figures/a.png) · [Log](HANDOFF.md)\n", "README.md")
        self.assertEqual(inbound, "[Sample](docs/history/DEV-READ.md#first-ten) · ![Figure](docs/figures/a.png) "
                                  "· [Log](docs/PUBLIC-RELEASE-PLAN.md)\n")
        self.assertEqual(export_public_repo.relocate_links("[M0](M0-CHECKS.md \"Checks\")", "docs/COST.md"),
                         "[M0](history/M0-CHECKS.md \"Checks\")")
        self.assertEqual(export_public_repo.stale_relocated_references(
            '<a href="REVIEWER-HANDOFF.md">old</a><a href="BENCHMARKS.md">kept</a>', "docs/listen.html"),
            ["REVIEWER-HANDOFF.md"])

    def test_export_relocates_milestone_notes_omits_private_handoff_and_reports_current_status(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            (source / "docs").mkdir(parents=True)
            def git(where, *args):
                return subprocess.check_output(["git", "-C", str(where), *args], stderr=subprocess.DEVNULL)
            git(source, "init", "-q", "-b", "main")
            (source / "README.md").write_text("[Sample](docs/DEV-READ.md) · [Log](HANDOFF.md)\n", encoding="utf-8")
            (source / "HANDOFF.md").write_text("Private operations log.\n", encoding="utf-8")
            (source / "STATUS.md").write_text("Private status.\n", encoding="utf-8")
            (source / "docs/DEV-READ.md").write_text("[Rules](../README.md)\n", encoding="utf-8")
            (source / "docs/PUBLIC-RELEASE-PLAN.md").write_text("Private plan.\n", encoding="utf-8")
            rules = source / "docs/evidence/fresh-rerun"
            rules.mkdir(parents=True)
            private_rules = [*(f"amendment-{n}.json" for n in range(1, 5)), "first-run-settlement.json"]
            for name in private_rules:
                (rules / name).write_text("{}\n", encoding="utf-8")
            plan = {"question": "kept", "money": {"limit_usd": 1}, "settlement": {"rule": "private"}, "operations": ["kept"]}
            (rules / "preregistration.json").write_text(json.dumps(plan), encoding="utf-8")
            opening = {"opening": {"utc": "2026-01-01T00:00:00Z"}, "opening_object_sha256": "a" * 64, "total": 1}
            (source / export_public_repo.ACCOUNT_OPENING).parent.mkdir(parents=True)
            (source / export_public_repo.ACCOUNT_OPENING).write_text(json.dumps(opening), encoding="utf-8")
            (source / "docs/FRESH-RERUN.md").write_text(
                "[Rule](evidence/fresh-rerun/amendment-2.json)\n[Plan](evidence/fresh-rerun/preregistration.json)\n",
                encoding="utf-8")
            git(source, "add", "--all")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "source")
            for tag in export_public_repo.FROZEN_TAGS:
                git(source, "tag", tag)
            rev = commit_id(source, "HEAD")
            example_archive = _make_zip({"simulated.py": b"fixture = True\n"})
            with (patch("tools.verify_frozen_archive.build",
                        return_value={"shared_files_lf_sha256": {}, "source_commit": rev}),
                  patch("tools.verify_frozen_archive.historical_v2_source_archive", return_value=example_archive)):
                result = export_public_repo.export_clean_repo(base / "out", root=source, source=rev)
            out = base / "out"
            tracked = git(out, "ls-files").decode().split()
            self.assertNotIn("HANDOFF.md", tracked)
            self.assertNotIn("docs/DEV-READ.md", tracked)
            self.assertIn("docs/history/DEV-READ.md", tracked)
            self.assertEqual((out / "docs/history/DEV-READ.md").read_text(encoding="utf-8"),
                             "[Rules](../../README.md)\n")
            self.assertTrue((out / "README.md").read_text(encoding="utf-8").startswith(
                "[Sample](docs/history/DEV-READ.md) · [Log](docs/PUBLIC-RELEASE-PLAN.md)\n"))
            manifest = json.loads((out / export_public_repo.PUBLIC_EXPORT_MANIFEST).read_text(encoding="utf-8"))
            self.assertEqual(manifest["relocated_documents"], {"docs/DEV-READ.md": "docs/history/DEV-READ.md"})
            self.assertEqual(manifest["omitted_private_documents"], [
                "HANDOFF.md", *("docs/evidence/fresh-rerun/" + name for name in private_rules)])
            self.assertEqual([p for p in tracked if p.startswith("docs/evidence/fresh-rerun/")],
                             ["docs/evidence/fresh-rerun/preregistration.json"])
            self.assertEqual(json.loads((out / "docs/evidence/fresh-rerun/preregistration.json").read_text(encoding="utf-8")),
                             {**plan, "money": export_public_repo.WITHHELD, "settlement": export_public_repo.WITHHELD})
            self.assertEqual(json.loads((out / export_public_repo.ACCOUNT_OPENING).read_text(encoding="utf-8")),
                             {**opening, "opening_object_sha256": export_public_repo.DIGEST_WITHHELD})
            self.assertEqual((out / "docs/FRESH-RERUN.md").read_text(encoding="utf-8"),
                             "[Rule](FRESH-RERUN.md)\n[Plan](evidence/fresh-rerun/preregistration.json)\n")
            self.assertEqual(result["scrub_summary"]["documents_relocated"], 1)
            self.assertEqual(result["scrub_summary"]["private_documents_omitted"], 1 + len(private_rules))
            status = (out / "STATUS.md").read_text(encoding="utf-8")
            self.assertIn("passed 157/480 clean and 140/480 with noise plus codec", status)
            self.assertNotIn("results pending", status)
            self.assertIn("v2.2 passed 8 and v0 passed 4", status)
            self.assertIn("The original grader gave 4 and 2", status)
            self.assertIn("3.681 s", status)
            self.assertLess(status.index("Fresh-caller study"), status.index("1 December 2026"))
            self.assertEqual(result["privacy_checks"]["all_git_objects"]["flagged"], 0)

    def test_is_public_clean_export_returns_false_on_private_main_even_with_mock_manifest(self):
        has_private = (
            subprocess.run(
                ["git", "-C", str(ROOT), "cat-file", "-e", f"{export_public_repo.PRIVATE_ACQUISITION_COMMIT}^{{commit}}"],
                capture_output=True,
            ).returncode
            == 0
        )
        expected_root = (not has_private) and (ROOT / export_public_repo.PUBLIC_EXPORT_MANIFEST).is_file()
        self.assertEqual(export_public_repo.is_public_clean_export(ROOT), expected_root)
        with TemporaryDirectory() as tmp:
            fake = Path(tmp) / "repo"
            fake.mkdir()
            subprocess.run(["git", "-C", str(fake), "init", "-q"], check=True)
            manifest = fake / export_public_repo.PUBLIC_EXPORT_MANIFEST
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps({"schema": "public-clean-export-v1", "mode": "clean_history_public_export"}),
                encoding="utf-8",
            )
            # Without the private commit in git history, clean-export detection is True.
            self.assertTrue(export_public_repo.is_public_clean_export(fake))
            # If the manifest schema mismatches, it fails closed to False.
            manifest.write_text(json.dumps({"schema": "other", "mode": "clean_history_public_export"}), encoding="utf-8")
            self.assertFalse(export_public_repo.is_public_clean_export(fake))

    def test_showcase_build_data_respects_commit_override(self):
        fake_meta = {
            slug: {"duration_s": 10.0, "channels": 2}
            for slug in build_showcase_assets.CLIP_SPECS
        }
        data = build_showcase_assets.build_data(
            fake_meta,
            root=ROOT,
            generated_utc="2026-12-01T00:00:00+00:00",
            commit="5017006497e706d5d01ff95301ebb2f4a9e088ef",
        )
        self.assertEqual(data["commit"], "5017006497e706d5d01ff95301ebb2f4a9e088ef")
        head_data = build_showcase_assets.build_data(
            fake_meta,
            root=ROOT,
            generated_utc="2026-12-01T00:00:00+00:00",
            commit="HEAD",
        )
        self.assertRegex(head_data["commit"], r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
