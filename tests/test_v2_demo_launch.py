"""The documented Windows entry point must start the service in the requested mode."""

import unittest
from unittest.mock import patch

from tools import launch, v2_live_demo as demo


class DemoLaunchTests(unittest.TestCase):
    def test_subprocess_receives_parent_mode(self):
        for args, expected_fake in ((["demo-v2"], True), (["demo-v2", "--fake"], True), (["demo-v2", "--live"], False)):
            with (self.subTest(args=args),
                  patch.object(demo, "_live_preflight_status", return_value={"blocking_reason": None}),
                  patch.object(launch, "bootstrap", return_value=("python", {})),
                  patch.object(launch, "ensure_port_free"),
                  patch.object(demo.shutil, "which", return_value="node"),
                  patch.object(demo.subprocess, "Popen", side_effect=RuntimeError("command captured")) as spawn):
                with self.assertRaisesRegex(RuntimeError, "command captured"):
                    demo.launch_demo(demo.parse_args(args))
                command = spawn.call_args.args[0]
                child = demo.parse_args(command[command.index("--serve-backend"):])
                self.assertTrue(child.serve_backend)
                self.assertEqual(child.fake, expected_fake)
                self.assertEqual(child.live, not expected_fake)
