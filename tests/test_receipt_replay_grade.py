from copy import deepcopy
from hashlib import sha256
from importlib.util import find_spec
import unittest
from unittest.mock import patch


@unittest.skipUnless(find_spec("soundfile") and find_spec("pipecat") and find_spec("playwright"), "requires the voice environment")
class ReplayGradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from web import check_receipt_pcm_replay
        cls.checker = check_receipt_pcm_replay

    def test_every_unsuccessful_replay_requires_agreement_across_bank_server_and_browser(self):
        c = self.checker
        for mode in ("double", "barge", "hangup"):
            folder = c.AREA / "chrome" / mode
            trace = c.read_rows(folder / "trace.jsonl")
            browser, control = c.read(folder / "browser.json"), c.read(folder / "control.json")
            for source in ("ack", "server_played", "browser_played"):
                changed, receiver = deepcopy(trace), deepcopy(browser)
                if source == "browser_played":
                    receiver["events"].append({"type": "assistant_played", "turn_id": 2, "frame": receiver["end_frame"]})
                else:
                    changed.append({"kind": "playout_ack" if source == "ack" else "assistant_played", "turn_id": 2})
                with (self.subTest(mode=mode, source=source), patch.object(c, "read_rows", return_value=changed),
                      patch.object(c, "read", side_effect=lambda p: receiver if p.name == "browser.json" else control),
                      self.assertRaisesRegex(AssertionError, "contradictory success")):
                    c.grade(folder)

    def test_success_requires_audio_in_the_accepted_attempt_and_has_no_terminal_failure(self):
        import soundfile as sf
        c = self.checker
        for mode in ("healthy", "recover"):
            folder = c.AREA / "chrome" / mode
            trace = c.read_rows(folder / "trace.jsonl")
            browser, control = c.read(folder / "browser.json"), c.read(folder / "control.json")
            stereo, rate = sf.read(folder / "audio.flac", dtype="int16")
            for fault in ("silent_offer", "silent_receipt", "terminal_failure"):
                counter = deepcopy(browser)
                changed = deepcopy(trace)
                captured = stereo.copy()
                if fault == "terminal_failure":
                    changed.append({"kind": "receipt_delivery_unverified", "turn_id": 2, "reason": "caller_hangup"})
                else:
                    turn = 1 if fault == "silent_offer" else 2
                    beginning = "receipt_replay_start" if turn == 2 and mode == "recover" else "assistant_start"
                    first = c.one(browser["events"], beginning, turn_id=turn)["frame"] - browser["first_frame"]
                    last = c.one(browser["events"], "assistant_played", turn_id=turn)["frame"] - browser["first_frame"]
                    captured[first:last, 1] = 0
                    counter["observed_pcm_sha256"] = sha256(captured.astype("<i2").tobytes()).hexdigest()
                with (self.subTest(mode=mode, fault=fault), patch.object(c, "read_rows", return_value=changed),
                      patch.object(c, "read", side_effect=lambda p: counter if p.name == "browser.json" else control),
                      patch.object(c.sf, "read", return_value=(captured, rate)),
                      self.assertRaisesRegex(AssertionError, "matching native audio")):
                    c.grade(folder)
