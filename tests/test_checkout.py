import subprocess
import unittest


class CheckoutTests(unittest.TestCase):
    def test_line_endings_survive_windows_and_linux(self):
        for path, expected in [("agent/core.py", "lf"), ("run.cmd", "crlf")]:
            with self.subTest(path=path):
                line = subprocess.check_output(["git", "check-attr", "eol", "--", path], text=True)
                self.assertEqual(line.strip().split()[-1], expected)

    def test_operator_secrets_and_external_split_stay_out_of_the_index(self):
        for path in [".env", "battery/scenarios/heldout/example.yaml"]:
            result = subprocess.run(["git", "check-ignore", "-q", "--", path])
            self.assertEqual(result.returncode, 0)
