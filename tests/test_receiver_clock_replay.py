"""Replay a failed local Chrome card-selection prompt against its original private Opus reference."""

from hashlib import sha256
from importlib.util import find_spec
import io
import json
from pathlib import Path
import unittest
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
CAPTURE = ROOT / "tests/fixtures/receiver-repeated-clock-bd4b55d.zip"
CAPTURE_SHA256 = "b4f6029e2c290f2a92217795e076e64d23b6f31c6a42d180de5abed6416d73f6"


def replay():
    import soundfile as sf
    from tools.node_runtime import node_json

    if sha256(CAPTURE.read_bytes()).hexdigest() != CAPTURE_SHA256:
        raise ValueError("Archived browser rehearsal differs")
    with ZipFile(CAPTURE) as archive:
        browser = json.loads(archive.read("browser.json"))
        trace = list(map(json.loads, archive.read("trace.jsonl").splitlines()))
        outcome = json.loads(archive.read("transport.json"))
        pcm, rate = sf.read(io.BytesIO(archive.read("audio.flac")), dtype="int16", always_2d=True)
        original = archive.read("playout-observer.js").decode("utf8")
    if (rate != 48_000 or browser["capture_gaps"] or len(pcm) != browser["end_frame"] - browser["first_frame"]
            or sha256(pcm.astype("<i2").tobytes()).hexdigest() != browser["observed_pcm_sha256"]):
        raise ValueError("The complete actual stereo callbacks are required")
    def frame(kind, turn):
        row, = [r for r in browser["events"] if (r["type"], r["turn_id"]) == (kind, turn)]
        return row["frame"]

    steps = browser["capture_clock_steps"]
    double, = [b for a, b in zip(steps, steps[1:]) if a["reported_frame"] == b["reported_frame"]]
    turns = {i: {"start": frame("assistant_start", i), "challenge": frame("playout_challenge", i),
                 "stop": (frame("assistant_played", i) + rate//2 if i == 2 else browser["end_frame"]-128)} for i in (2, 3)}
    config = {"first": browser["first_frame"], "phase_anchor": next(r["frame"] for r in browser["render_onsets"] if r["turn_id"] == 2),
              "steps": steps, "turns": turns, "repeated_second": double["observed_frame"], "original": original}
    data = json.dumps(config).encode() + b"\n" + pcm[:, 1].astype("<i2").tobytes()
    result = node_json(["--disable-warning=ExperimentalWarning", str(ROOT/"tests/fixtures/replay_receiver_clock.mjs")],
                       cwd=ROOT, pcm=data, timeout=30)
    return outcome, trace, browser, result


@unittest.skipUnless(find_spec("aiortc") and find_spec("soundfile"), "requires the pinned voice and PCM dependencies")
class ReceiverClockReplay(unittest.TestCase):
    def test_archived_double_stamp_and_independent_sender_reference(self):
        from agent.voice.webrtc_media import RenderReference

        outcome, trace, browser, results = replay()
        self.assertEqual(outcome["outcome"], "reply_not_delivered")
        self.assertEqual(outcome["caller_utterances"], ["opening", "dob"])
        self.assertFalse(outcome["sent_fresh_yes"])
        deadline, = [r for r in trace if r["kind"] == "playout_check" and r["turn_id"] == 3]
        self.assertFalse(deadline["render_continuous"])
        self.assertEqual(results["historical"]["reports"], [])
        self.assertEqual(results["historical"]["metrics"]["observed_render_gaps_ms"], deadline["observed_render_gaps_ms"])
        self.assertEqual(results["historical"]["metrics"]["active_ms"], deadline["active_ms"])
        original_ack, = [r for r in trace if r["kind"] == "playout_ack" and r["turn_id"] == 2]
        for key in ("observed_signal_span_ms", "observed_tail_ms", "active_audio_ms", "confirmed_clock_repeats"):
            self.assertEqual(results["control"]["reports"][0][key], original_ack[key])
        for turn, key in ((2, "control"), (3, "candidate")):
            measured = results[key]
            ref, = [r for r in trace if r["kind"] == "assistant_render_reference" and r["turn_id"] == turn]
            ref = RenderReference(**{k: ref[k] for k in ("span_ms", "tail_ms", "active_ms", "regions")})
            onset, = [r["frame"] for r in browser["render_onsets"] if r["turn_id"] == turn]
            self.assertEqual(measured["first_active_frame"], onset)
            self.assertTrue(any(ref.matches(ack) for ack in measured["reports"]), key)
            self.assertEqual(measured["metrics"]["observed_render_gaps_ms"], [])
            self.assertTrue(measured["metrics"]["render_continuous"])
        for key in ("absent", "dropped", "incorrect", "muted"):
            with self.subTest(corruption=key):
                self.assertEqual(results[key]["reports"], [])
        self.assertEqual(results["muted"]["metrics"]["active_ms"], 0)

