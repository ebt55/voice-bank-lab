from pathlib import Path
import re
import unittest

import yaml

from battery.schema import UniqueLoader, validate
from runner.calls import text_call
from tools.render_scenario_tables import render, replace_tables


class PublishedSpecTests(unittest.TestCase):
    def test_standalone_tables_and_registered_format_example(self):
        root = Path(__file__).resolve().parents[1]
        spec = (root / "battery/SCENARIO-SPEC.md").read_text(encoding="utf-8")
        self.assertEqual(replace_tables(spec, render(root)), spec)
        source = re.search(r"```yaml\n(schema: 2.*?)\n```", spec, re.S).group(1)
        case = validate(yaml.load(source, Loader=UniqueLoader))
        good, _ = text_call(case, {}, "perfect")
        idle, _ = text_call(case, {}, "do-nothing")
        self.assertTrue(good["grade"]["passed"], good["grade"]["failures"])
        self.assertFalse(idle["grade"]["passed"])
        self.assertEqual(good["verification_path"], "registered_mobile")
