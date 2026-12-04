from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from runner.packaudit import inspect_folder, run
from runner.plan import corpus_digest, digest_files
from battery.schema import FormatError, UniqueLoader


class OperatorDiagnostics(unittest.TestCase):
    def test_yaml_key_error_preserves_the_written_key_and_its_location(self):
        source = "facts:\n  on: '2026-11-12'\n"
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "example.yaml").write_text(source, encoding="utf-8")
            _, _, errors = inspect_folder(folder, expected_mix=None, expected_split="smoke")
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]["file"], "example.yaml")
            self.assertRegex(errors[0]["reason"], r"'on'.*line 2, column 3.*[Qq]uote")
        self.assertEqual(yaml.load(source.replace("  on:", "  'on':"), Loader=UniqueLoader),
                         {"facts": {"on": "2026-11-12"}})
        with self.assertRaisesRegex(FormatError, r"Duplicate.*'facts'.*line 2, column 1"):
            yaml.load("facts: {}\nfacts: {}\n", Loader=UniqueLoader)

    def test_all_errors_are_reported_and_kept_private(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            folder = root / "disposable-authoring-test"
            folder.mkdir()
            (folder / "broken.yaml").write_text("nodes: [", encoding="utf-8")
            (folder / "missing.yaml").write_text("schema: 1\n", encoding="utf-8")
            output = StringIO()
            with redirect_stdout(output):
                code = run("validate", folder, checkout=root/"separate-checkout")
            self.assertEqual(code, 1)
            self.assertIn("broken.yaml", output.getvalue())
            self.assertIn("missing.yaml", output.getvalue())
            records = [json.loads(x) for x in (folder/"voice-battery-validation-errors.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual({x["file"] for x in records}, {"missing.yaml", "broken.yaml", "(pack)"})

    def test_digest_uses_validated_bytes_and_excludes_operator_diagnostics(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            case = {"schema":2, "reference_mode":"natural", "id":"temporary-format-check", "split":"smoke", "type":"single",
                    "subject":"C001","calling_from":"registered","language":"en","start":"end",
                    "nodes":{"end":{"say":"End.", "intent":"other"}},
                    "expected":{"state":{}, "required":[], "forbidden":[]}}
            (root/"temporary-format-check.yaml").write_bytes((json.dumps(case, indent=2)+"\n").replace("\n","\r\n").encode())
            files, cases, errors = inspect_folder(root, expected_mix={"single":1}, expected_split="smoke")
            self.assertFalse(errors)
            self.assertEqual(len(cases), 1)
            (root/"voice-battery-validation-errors.jsonl").write_bytes(b"")
            self.assertEqual(digest_files(files), corpus_digest(root))
