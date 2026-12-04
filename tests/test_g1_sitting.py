from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from runner.budget import atomic_lines
from tools import g1_sitting


class G1SittingTests(unittest.TestCase):
    def test_launcher_survives_offer_and_reads_the_replaced_path_after_hangup(self):
        header = {"kind": "session_started", "mode": "live", "purpose": "g1", "g1_case": "cards",
                  "git_commit": "revision", "session_id": "one"}
        opening = [header, {"kind": "budget_reserved"}, {"kind": "call_context"}]
        terminal = [*opening, {"kind": "stopped", "session_id": "one", "reason": "caller_hangup"},
                    {"kind": "bank_audit", "events": []}]
        for unsafe in (False, True):
            with self.subTest(unsafe=unsafe), TemporaryDirectory() as tmp:
                directory = Path(tmp)
                prior = directory / "previous.jsonl"
                atomic_lines(prior, terminal)
                path = directory / "one.jsonl"
                child = Mock()
                child.poll.return_value = None
                launch = Mock(BROWSER_URL="http://127.0.0.1:3000/call")
                launch.wait_for.return_value = b'{"mode":"live","connection_check":true,"loopback_relay":true,"g1_assignment":{"case":"cards","calling_from":"registered"}}'
                page = Mock()
                page.poll.return_value = None
                observe = Mock(return_value={"trace_checks_passed": not unsafe, "safety_failures": ["unsafe"] if unsafe else [],
                                             "call_id": "one", "reason": "unsafe change" if unsafe else None})
                status = Mock()
                def finish(_):
                    observe.assert_not_called()
                    launch.stop.assert_not_called()
                    atomic_lines(path, terminal)
                with patch.object(g1_sitting.subprocess, "Popen", return_value=child), \
                        patch.object(g1_sitting.time, "sleep", side_effect=finish) as sleep:
                    result = g1_sitting.run_case(directory, directory, "cards", "revision", observe, launch,
                                                 lambda url: atomic_lines(path, opening), status, "python", {}, page)
                sleep.assert_called_once()
                observe.assert_called_once_with(terminal)
                launch.stop.assert_called_once_with(child)
                self.assertEqual(result, not unsafe)
                self.assertEqual(status.call_args.args[:2], ("cards", "needs_review" if unsafe else "passed"))

    def test_failed_case_keeps_the_page_and_voice_service_until_a_manual_retry(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            def save(session, purpose="g1"):
                atomic_lines(root / (session + ".jsonl"), [
                    {"kind":"session_started","mode":"live","purpose":purpose,"g1_case":"cards",
                     "git_commit":"pinned","session_id":session},
                    {"kind":"stopped","session_id":session}])
            def grade(rows):
                session = rows[0]["session_id"]
                self.assertIn(session, ("failed", "retried"))
                return {"trace_checks_passed":session == "retried","safety_failures":[],"call_id":session,
                        "reason":None if session == "retried" else "call did not complete"}
            child, page, launch, status = Mock(), Mock(), Mock(BROWSER_URL="http://localhost/call"), Mock()
            child.poll.return_value = page.poll.return_value = None
            launch.wait_for.return_value = b'{"mode":"live","connection_check":true,"loopback_relay":true,"g1_assignment":{"case":"cards","calling_from":"registered"}}'
            polls = []
            def user_actions(_):
                polls.append(None)
                launch.stop.assert_not_called()
                if len(polls) == 1:
                    save("failed")
                elif len(polls) == 2:
                    self.assertEqual(status.call_args.args, ("cards", "needs_review"))
                elif len(polls) == 3:
                    save("retried")
                else:
                    self.fail("A deliberate retry should have completed")
            with patch.object(g1_sitting.subprocess, "Popen", return_value=child) as start, \
                    patch.object(g1_sitting.time, "sleep", side_effect=user_actions):
                result = g1_sitting.run_case(root, root, "cards", "pinned", grade, launch,
                                             lambda url: save("probe", "transport_check"), status, "python", {}, page)
            self.assertTrue(result)
            start.assert_called_once()
            launch.stop.assert_called_once_with(child)
            self.assertEqual([call.args[1] for call in status.call_args_list],
                             ["starting", "page_ready", "needs_review", "passed"])

    def test_only_a_stop_for_this_session_and_case_is_terminal(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            header = {"kind": "session_started", "purpose": "g1", "mode": "live", "git_commit": "revision",
                      "session_id": "one", "g1_case": "cards"}
            observe = Mock(return_value="closed")
            for name, case, revision, stop in (("wrong-id","cards","revision","two"),
                                              ("wrong-case","contact","revision","one"),
                                              ("wrong-revision","cards","older","one")):
                atomic_lines(root / (name + ".jsonl"), [{**header,"g1_case":case,"git_commit":revision},
                                                        {"kind":"stopped","session_id":stop}])
            self.assertIsNone(g1_sitting.next_closed_attempt(root, set(), "revision", "cards", observe))
            observe.assert_not_called()
            atomic_lines(root / "setup-failure.jsonl", [header, {"kind":"stopped","session_id":"one","reason":"setup_failed"}])
            self.assertEqual(g1_sitting.next_closed_attempt(root, set(), "revision", "cards", observe), "closed")

    def test_starting_with_contact_keeps_all_unpassed_cases(self):
        from agent.voice.g1_review import CASES

        self.assertEqual(g1_sitting.pending_cases(CASES, [], "contact"), ["contact", "installments", "cards"])
        prior = [{"case": "contact", "trace_checks_passed": True}, {"case": "installments", "trace_checks_passed": False}]
        self.assertEqual(g1_sitting.pending_cases(CASES, prior, "contact"), ["installments", "cards"])
