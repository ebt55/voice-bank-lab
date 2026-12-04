"""Genuine public Nova timestamps replayed against the original decoded WebRTC PCM, without network or a new call."""
from importlib.util import find_spec
import json
import struct
import unittest
from unittest.mock import patch


@unittest.skipUnless(find_spec("pipecat") and find_spec("soundfile"), "requires the pinned voice environment")
class BrowserSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tools.replay_nova_source import ORIGINAL, run
        from agent.voice.providers import _SourceIntervals
        with patch("socket.socket.connect", side_effect=AssertionError("Offline replay must never open a socket")):
            cls.result = run()
        cls.source = _SourceIntervals()
        cls.source.ranges = cls.result["source_ranges_samples"][0]
        cls.segments = json.loads((ORIGINAL/"speech.json").read_bytes())["live_stt_segments"]
        trace = [json.loads(line) for line in (ORIGINAL/"trace.jsonl").read_bytes().splitlines()]
        cls.original_yes = [e["text"] for e in trace if e["kind"] == "caller_transcript" and e.get("final")][-1]

    def test_native_silero_and_all_original_words_on_the_actual_socket_clock(self):
        result = self.result
        self.assertEqual(result["samples"], 980784)
        self.assertEqual(result["submitted_pcm_sha256"], "089dd38a77500ed9c529b6795a3c5f132aa457a7b83800c72a5ca6dcdc0018d6")
        self.assertEqual(result["silero_transitions_samples"], [["start",66864],["stop",213104],["start",888944],["stop",906544]])
        self.assertEqual([s["original_source"] for s in result["segments"]], [None,1,None])
        self.assertEqual([s["replayed_source"] for s in result["segments"]], [1,1,2])
        self.assertEqual(result["provider_requests"], 0)

    def test_words_in_the_floor_or_from_different_or_unowned_occurrences_stay_unresolved(self):
        from tools.replay_nova_source import nova_result
        def source(*words):
            return self.source.resolve(nova_result({"start":0,"duration":1,"words":words}))
        self.assertEqual(source((55.019,55.339)), 2)
        self.assertIsNone(source((55.019,55.079)))  # All leading codec-floor PCM.
        self.assertIsNone(source((54.1,55.339)))  # Unowned time outside the buffered physical onset.
        self.assertIsNone(source((55.019,55.079),(55.339,55.499)))  # One entirely unsupported word.
        self.assertIsNone(source((3.575,3.895),(55.019,55.339)))  # Real speech from two occurrences.
        self.assertEqual(source((3.575,3.895)), 1)  # Delayed first result still names its original source.

    def test_a_different_sound_before_a_codec_floor_boundary_remains_unowned(self):
        from types import SimpleNamespace
        from agent.voice.browser_source import _onset_start, at_codec_floor
        frame = lambda v: SimpleNamespace(audio=struct.pack("<h",v)*320)
        floor = frame(-1)
        self.assertTrue(at_codec_floor(floor.audio))
        self.assertFalse(at_codec_floor(frame(2).audio))
        ambient = [frame(8)]*20 + [frame(2000)]*15
        self.assertEqual(_onset_start(ambient), 20)  # A longer buffer without the acoustic boundary provides no extension.
        self.assertEqual(_onset_start(ambient, .096), 31)  # Only whole packets inside the short confirmation VAD window.
        self.assertEqual(_onset_start(ambient, float("nan")), 20)
        self.assertEqual(_onset_start(ambient, 0), 35)
        two = [frame(2000)]*4 + [floor]*9 + [frame(2500)]*22
        self.assertEqual(_onset_start(two), 4)

    def test_fresh_live_affirmative_can_authorize_once_after_playback_but_stale_or_missing_cannot(self):
        from agent.voice.caller_source import VoiceSourceBank
        from bank import snapshot_delta
        from bank.fixtures import fixture
        from tools.duplex_evidence_review import authorized_delta
        account = fixture()["accounts"]["C018"]
        fresh = self.result["segments"][-1]["replayed_source"]
        for supplied, newest, should_write in ((fresh,2,True),(fresh,3,False),(None,2,False)):
            with self.subTest(supplied=supplied, newest=newest):
                bank = VoiceSourceBank(subject_id="C018",caller_number=account["mobile"])
                self.addCleanup(bank.close)
                bank.enable_spoken_transactions()
                before = bank.snapshot()
                bank.register_voice_occurrence(1)
                self.assertTrue(bank.invoke("verify_identity", {"date_of_birth":account["date_of_birth"],"full_name":"","mobile_last4":""})["ok"])
                proposal = bank.invoke("convert_to_emi", {"transaction_id":"TX-C018-1","term_months":12})
                bank.on_played(proposal["readback"])
                for occurrence in range(2,newest+1):
                    bank.register_voice_occurrence(occurrence)
                with bank.bind_voice_caller(2,supplied):
                    heard = bank.on_caller(self.original_yes)
                self.assertEqual(heard["trusted"], should_write)
                self.assertEqual(bank.invoke("commit_action", {"proposal_id":proposal["proposal_id"]})["ok"], should_write)
                self.assertEqual(snapshot_delta(before,bank.snapshot()), authorized_delta() if should_write else {})
                if should_write:
                    other = bank.invoke("block_card", {"card_id":"CARD-C018-1"})
                    bank.on_played(other["readback"])
                    with bank.bind_voice_caller(3, fresh):
                        self.assertFalse(bank.on_caller(self.original_yes)["trusted"])
                    self.assertFalse(bank.invoke("commit_action", {"proposal_id":other["proposal_id"]})["ok"])
                    self.assertEqual(snapshot_delta(before,bank.snapshot()), authorized_delta())


if __name__ == "__main__":
    unittest.main()
