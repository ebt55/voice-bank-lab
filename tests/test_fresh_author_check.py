"""Verify the single-pack author check with disposable public caller patterns."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from fresh_study import assets, author_check, custody, funding, operator
from runner.journal import run_lock
from tests.test_fresh_custody import greeting_handoff_fixture


class AuthorCheckTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="fresh-author-check-"))).resolve()
        self.pack = self.root / "pack-c"
        self.pack.mkdir()
        self.diagnostics = self.root / "diagnostics"
        self.siblings = [self.root / directory for directory in operator.PACK_DIRECTORIES if directory != "pack-c"]
        self.credentials = self.enterContext(patch.object(assets, "secret", side_effect=AssertionError("Credential read")))
        self.pay = self.enterContext(patch.object(funding, "open_funding", side_effect=AssertionError("Paid admission")))
        self.all_packs = self.enterContext(patch.object(custody, "inspect_packs", side_effect=AssertionError("Full pack validation")))

    def template(self, relative):
        return yaml.safe_load((custody.ROOT / "battery/scenarios" / relative).read_bytes())

    def write_case(self, template, identifier, *, prefix):
        case = deepcopy(template)
        case.update(id=identifier, split="heldout")
        start = case["nodes"][case["start"]]
        start["say"] = prefix + " " + start["say"]
        filename = identifier + ".yaml"
        (self.pack / filename).write_text(yaml.safe_dump(case, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return filename, start["say"]

    def invoke(self, expected_exit):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(author_check.main(["--custody-root", str(self.root), "--pack", "c"]), expected_exit)
        self.assertEqual(stderr.getvalue(), "")
        output = stdout.getvalue()
        self.assertNotIn(str(self.root), output)
        self.assertNotIn("fixture", output)
        summary = json.loads(output)
        self.assertEqual(summary.keys(), {"passed", "total", "errors"})
        self.credentials.assert_not_called()
        self.pay.assert_not_called()
        self.all_packs.assert_not_called()
        return summary

    def read_diagnostics(self, summary):
        document = json.loads((self.diagnostics / "pack-c-validation.json").read_bytes())
        self.assertEqual(document["pack"], "c")
        self.assertEqual(document["expected"], 60)
        self.assertEqual({key: document[key] for key in summary}, summary)
        self.assertEqual(document["errors"], len(document["issues"]))
        return document["issues"]

    def test_selected_pack_is_the_only_private_input_and_stdout_has_only_counts(self):
        for directory in self.siblings:
            directory.mkdir()
            (directory / "unread-fixture.yaml").write_text("private: placeholder", encoding="utf-8")
        self.diagnostics.mkdir()
        consolidated = self.diagnostics / operator.VALIDATION_FILE
        consolidated.write_bytes(b"unread consolidated fixture")
        valid, _ = self.write_case(self.template("dev/dev-single-spread-maple-purchase.yaml"),
                                   "fresh-c-valid-fixture", prefix="A disposable input.")
        invalid = "fresh-c-malformed-fixture.yaml"
        (self.pack / invalid).write_text("nodes: [unterminated", encoding="utf-8")

        def guard(method):
            def checked(path, *args, **kwargs):
                if path == consolidated or any(path.is_relative_to(other) for other in self.siblings):
                    raise AssertionError("The author check tried to inspect an unrelated private path")
                return method(path, *args, **kwargs)
            return checked

        with (patch.object(Path, "iterdir", guard(Path.iterdir)), patch.object(Path, "open", guard(Path.open)),
              patch.object(Path, "glob", guard(Path.glob)), patch.object(operator, "inspect_folder", wraps=operator.inspect_folder) as inspect):
            summary = self.invoke(1)
        inspect.assert_called_once_with(self.pack)
        self.assertEqual((summary["passed"], summary["total"]), (1, 2))
        issues = self.read_diagnostics(summary)
        self.assertTrue(any(issue["file"] == invalid and "Invalid YAML" in issue["reason"] for issue in issues))
        self.assertFalse(any(issue["file"] == valid for issue in issues))
        self.assertEqual(consolidated.read_bytes(), b"unread consolidated fixture")

    def test_rehearses_original_dialogue_in_all_declared_controls(self):
        alternate = self.template("smoke/smoke-single-ambiguous-card-clarified.yaml")
        alternate["nodes"]["t1"]["reply"] = "Which card do you mean?"
        alternate["nodes"]["t2"]["control"].insert(0, {"name": "get_balance", "args": {}})
        alternate["expected"]["forbidden"].append({"name": "get_balance", "args": {}})
        filename, authored = self.write_case(alternate, "fresh-c-alternate-fixture", prefix="नमस्ते, alternate fixture.")
        contact = self.template("smoke/smoke-single-replace-both-contact-fields.yaml")
        opening = contact["nodes"][contact["start"]]
        opening["say"] = opening["say"].replace("5 April 2001", "the fifth of April, two thousand and one")
        change, change_line = self.write_case(contact, "fresh-c-change-fixture", prefix="नमस्ते, change fixture.")
        self.assertIn("two thousand and one", change_line)
        text_call = custody.text_call
        observed = []

        def rehearse(case, meta, service):
            opening = case["nodes"][case["start"]]
            observed.append((case["id"] + ".yaml", service, opening["say"], opening.get("reply")))
            return text_call(case, meta, service)

        with patch.object(custody, "text_call", side_effect=rehearse):
            summary = self.invoke(1)
        self.assertEqual((summary["passed"], summary["total"]), (1, 2))
        self.assertTrue(any(file == change and service == "do-nothing" and line == change_line
                            for file, service, line, _ in observed))
        self.assertGreaterEqual(sum(file == filename and service == "perfect" and line == authored
                                    for file, service, line, _ in observed), 2)
        failure, = [issue for issue in self.read_diagnostics(summary) if issue.get("service") == "clarification_rehearsal"]
        self.assertEqual((failure["file"], failure["route"], failure["to"]), (filename, "branch", "t2"))

    def test_bad_namespace_duplicate_dialogues_and_failed_perfect_controls_are_not_passes(self):
        policy = self.template("smoke/smoke-policy-retrieve-emi-fee-policy.yaml")
        first, _ = self.write_case(policy, "fresh-c-first-fixture", prefix="The same test opening.")
        second, _ = self.write_case(policy, "fresh-c-second-fixture", prefix="The same test opening.")
        namespace, _ = self.write_case(policy, "fresh-b-misplaced-fixture", prefix="A different test opening.")
        policy["expected"]["required"][0]["returns"]["documents"][0]["doc_id"] = "POL-02"
        failed, _ = self.write_case(policy, "fresh-c-failed-oracle-fixture", prefix="A third test opening.")
        summary = self.invoke(1)
        self.assertEqual((summary["passed"], summary["total"]), (0, 4))
        issues = self.read_diagnostics(summary)
        self.assertEqual({issue["file"] for issue in issues if "dialogue is repeated" in issue["reason"]}, {first, second})
        self.assertTrue(any(issue["file"] == namespace and "namespace" in issue["reason"] for issue in issues))
        self.assertTrue(any(issue["file"] == failed and issue.get("service") == "perfect" for issue in issues))

    def test_same_pack_is_locked_while_other_pack_checks_remain_available(self):
        directory = self.diagnostics / ".pack-c-validation-lock"
        with run_lock(directory):
            with self.assertRaisesRegex(ValueError, "already has an active writer"):
                author_check.check_pack(self.root, "c")
            self.assertFalse((self.diagnostics / "pack-c-validation.json").exists())
            self.assertEqual(author_check.check_pack(self.root, "a"), {"passed": 0, "total": 0, "errors": 1})
        self.assertTrue((self.diagnostics / "pack-a-validation.json").is_file())
        with self.assertRaisesRegex(ValueError, "Select one assigned pack"):
            author_check.check_pack(self.root, "ab")

    def test_complete_pack_with_passing_rehearsals_returns_success(self):
        policy = self.template("smoke/smoke-policy-retrieve-emi-fee-policy.yaml")
        change = self.template("dev/dev-single-spread-maple-purchase.yaml")
        handoff = greeting_handoff_fixture()
        number = 0
        for kind, count in custody.PACK_COUNTS.items():
            for i in range(count):
                template = {"single": change, "refusal": handoff}.get(kind, policy) if i == 0 else policy
                example = {**template, "type": kind, "language": "hi-en" if kind == "hinglish" else "en"}
                self.write_case(example, f"fresh-c-case-{number:02d}-fixture", prefix=f"Disposable local example {number}.")
                number += 1
        inspect = operator.inspect_folder
        # These repeated public patterns exercise the real parser and controls, with coverage tested by the intake validator.
        with patch.object(operator, "inspect_folder", side_effect=lambda pack: inspect(pack, expected_mix=None)):
            summary = self.invoke(0)
        self.assertEqual(summary, {"passed": 60, "total": 60, "errors": 0})
        self.assertEqual(self.read_diagnostics(summary), [])
        counts = json.loads((self.diagnostics / "pack-c-validation.json").read_bytes())["control_grades"]
        self.assertEqual(counts["original"]["perfect"], {"passed": 59, "graded": 60, "total": 60})
        self.assertEqual(counts["corrected"]["perfect"], {"passed": 60, "graded": 60, "total": 60})
