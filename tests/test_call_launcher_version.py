from contextlib import redirect_stderr
import io
import unittest

from tools.launch import parse_args


class CallLauncherVersionTests(unittest.TestCase):
    def test_ordinary_calls_open_the_repaired_agent(self):
        for arguments in ([], ["fake"], ["live", "--subject", "C032"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(parse_args(arguments).agent_version, "v1")
        self.assertEqual(parse_args([]).mode, "fake")
        self.assertEqual(parse_args(["fake", "--agent-version", "v0"]).agent_version, "v0")

    def test_historical_and_assigned_calls_keep_their_version(self):
        g1 = ["live", "--g1", "--case", "cards"]
        self.assertEqual(parse_args(g1).agent_version, "v0")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args([*g1, "--agent-version", "v1"])
        human = ["live", "--human-scenario", "dev-single-card"]
        self.assertEqual(parse_args(human).agent_version, "v0")
        self.assertEqual(parse_args([*human, "--agent-version", "v1", "--panel-once"]).agent_version, "v1")
