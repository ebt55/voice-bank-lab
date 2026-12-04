from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
import json
import shutil
from tempfile import TemporaryDirectory
import unittest

from bank.store import connect


@unittest.skipUnless(find_spec("soundfile"), "requires the receiver audio reader")
class WorkflowEvidenceTests(unittest.TestCase):
    def test_independent_midcall_database_survives_reversal_and_reopens_read_only(self):
        from tools.voice_workflow_evidence import CARD_ID, copy_database, persisted_state

        with TemporaryDirectory() as directory:
            folder = Path(directory)
            current, blocked = folder / "bank.sqlite", folder / "blocked.sqlite"
            with closing(connect(str(current), 1)) as db:
                db.execute("UPDATE cards SET status='blocked' WHERE id=?", (CARD_ID,))
                copy_database(current, blocked)
                db.execute("UPDATE cards SET status='active' WHERE id=?", (CARD_ID,))
            self.assertEqual(persisted_state(current), ({}, []))
            diff, proposals = persisted_state(blocked)
            self.assertEqual(list(diff["cards"]), [CARD_ID])
            self.assertEqual(diff["cards"][CARD_ID]["after"]["status"], "blocked")
            self.assertEqual(proposals, [])
            with self.assertRaises(FileExistsError):
                copy_database(current, blocked)
            with self.assertRaises(FileNotFoundError):
                persisted_state(folder / "absent.sqlite")

    def test_historical_opening_uses_mic_speech_end_and_receiver_audio(self):
        from tools.voice_workflow_evidence import turn_latency

        archive = Path(__file__).resolve().parents[1] / "docs/evidence/live-speech-receipt-final"
        self.assertAlmostEqual(turn_latency(archive)["caller_stop_to_first_reply_ms"], 7070, delta=10)
        with TemporaryDirectory() as directory:
            altered = Path(directory)
            shutil.copyfile(archive / "audio.flac", altered / "audio.flac")
            browser = json.loads((archive / "browser.json").read_bytes())
            browser["render_onsets"][0]["frame"] += browser["sample_rate"] // 10
            (altered / "browser.json").write_text(json.dumps(browser), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "marker disagrees"):
                turn_latency(altered)

    def test_policy_states_are_two_separate_synthetic_sqlite_projections(self):
        from tools.duplex_evidence_review import authorized_delta
        from tools.replay_delivery_decisions import projected_state

        self.assertEqual(projected_state(False), {})
        self.assertEqual(projected_state(True), authorized_delta())
        self.assertEqual(projected_state(False), {})

    @unittest.skipUnless(find_spec("pipecat"), "requires the installed CPU voice detector")
    def test_archived_card_stimuli_each_make_one_distinguishable_speech_turn(self):
        from hashlib import sha256
        from pipecat.audio.vad.silero import SileroVADAnalyzer
        from pipecat.audio.vad.vad_analyzer import VADParams, VADState
        from agent.voice.core import VAD_START, VAD_STOP
        from battery.audio.pcm import PCM, resample
        from tools.receipt_browser_speech import compare_clip, fingerprint

        archive = Path(__file__).resolve().parents[1] / "docs/evidence/voice-workflow-qa/cards-otp"
        picked = json.loads((archive / "admission.json").read_bytes())["caller_inputs"]
        clips = {}
        for item in picked:
            wav = (archive / "caller" / (item["source_id"] + ".wav")).read_bytes()
            self.assertEqual(sha256(wav).hexdigest(), item["source_sha256"])
            clips[item["source_id"]] = resample(PCM.from_wav(wav), 16000)
        spectra = {key: fingerprint(pcm) for key, pcm in clips.items()}
        for key, pcm in clips.items():
            with self.subTest(key):
                self.assertEqual(compare_clip(pcm, spectra)[0], key)
                detector = SileroVADAnalyzer(sample_rate=16000, params=VADParams(start_secs=VAD_START, stop_secs=VAD_STOP))
                detector.set_sample_rate(16000)
                samples = bytes(32000) + pcm.data + bytes(64000)
                settled = VADState.QUIET
                edges = []
                for start in range(0, len(samples) - 639, 640):
                    state = detector._run_analyzer(samples[start:start + 640])
                    if state in (VADState.SPEAKING, VADState.QUIET) and state != settled:
                        edges.append(state)
                        settled = state
                self.assertEqual(edges, [VADState.SPEAKING, VADState.QUIET])
