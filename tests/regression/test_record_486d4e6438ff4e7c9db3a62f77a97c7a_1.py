import json
from pathlib import Path
import unittest

from runner.regression import replay, selected_agent


class RecordedFailure(unittest.TestCase):
    def test_recorded_behavior(self):
        record = json.loads(Path(__file__).with_name('record_486d4e6438ff4e7c9db3a62f77a97c7a_1.json').read_text(encoding='utf-8'))
        verdict = replay(record, selected_agent())
        self.assertEqual(verdict['reason'], record['grade']['reason'])
