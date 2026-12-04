"""Replay the archived C018 decoded uplink and original Nova word spans through the browser source tracker offline."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = ROOT / "docs/evidence/live-speech-receipt"


def nova_result(row):
    words = [SimpleNamespace(start=a, end=b) for a,b in row["words"]]
    return SimpleNamespace(start=row["start"], duration=row["duration"],
                           channel=SimpleNamespace(alternatives=[SimpleNamespace(words=words)]))


async def replay(folder):
    import soundfile as sf
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams, VADState
    from pipecat.frames.frames import EndFrame, InputAudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
    from pipecat.processors.frame_processor import FrameDirection
    from agent.voice.browser_source import BrowserSpeechSources
    from agent.voice.core import INPUT_RATE, VAD_START, VAD_STOP
    from agent.voice.providers import deepgram_services

    saved = json.loads((folder/"result.json").read_bytes())
    for name in ("speech.json", "uplink.flac", "trace.jsonl"):
        if sha256((folder/name).read_bytes()).hexdigest() != saved["sha256"][name]:
            raise ValueError("Original source evidence differs from the saved digest")
    evidence = json.loads((folder/"speech.json").read_bytes())
    pcm, rate = sf.read(folder/"uplink.flac", dtype="int16")
    if rate != INPUT_RATE or pcm.ndim != 1:
        raise ValueError("Expected canonical mono decoded uplink")
    data = pcm.astype("<i2").tobytes()
    detector = SileroVADAnalyzer(sample_rate=rate, params=VADParams(start_secs=VAD_START,stop_secs=VAD_STOP))
    detector.set_sample_rate(rate)
    occurrences = []
    tagger = BrowserSpeechSources(occurrences.append)
    stt, _ = deepgram_services("unused-offline", track_input_sources=True)
    final_sources, submitted, pending = [], bytearray(), list(evidence["live_stt_segments"])

    class CapturedSocket:
        async def send_media(self, audio):
            submitted.extend(audio)
            while pending and pending[0]["submitted_samples"] <= len(submitted)//2:
                segment = pending.pop(0)
                if len(submitted)//2 != segment["submitted_samples"]:
                    raise ValueError("Captured request landmark is outside the original packet clock")
                source = stt._source_intervals[self].resolve(nova_result(segment))
                final_sources.append({"segment":segment["id"], "submitted_samples":segment["submitted_samples"],
                                      "original_source":segment["source_occurrence"], "replayed_source":source})

    stt._connection = socket = CapturedSocket()
    stt._sample_rate = rate
    async def submit(frame, direction):
        if isinstance(frame, InputAudioRawFrame):
            await stt.process_audio_frame(frame, direction)
    tagger.push_frame = submit
    down = FrameDirection.DOWNSTREAM
    # Fixed 20-ms Opus packets and the archived PCM sample count determine the short initial resampler packet.
    width = rate // 50
    first = len(pcm) % width or width
    previous = VADState.QUIET
    start = 0
    transitions = []
    try:
        for end in range(first, len(pcm)+1, width):
            block = data[start*2:end*2]
            start = end
            await tagger.process_frame(InputAudioRawFrame(block, rate, 1), down)
            # Production's analyzer dispatches this same CPU routine on an executor. No clock or provider is involved here.
            state = detector._run_analyzer(block)
            if previous != state and state in (VADState.SPEAKING, VADState.QUIET):
                if state == VADState.SPEAKING and not tagger.speaking:
                    transitions.append(["start",end])
                    await tagger.process_frame(VADUserStartedSpeakingFrame(start_secs=VAD_START), down)
                elif state == VADState.QUIET and tagger.speaking:
                    transitions.append(["stop",end])
                    await tagger.process_frame(VADUserStoppedSpeakingFrame(stop_secs=VAD_STOP), down)
            previous = state
        await tagger.process_frame(EndFrame(),down)
    finally:
        await detector.cleanup()
    if submitted != data or pending:
        raise ValueError("Replay lost source PCM or an archived Nova final")
    return {"provider_requests":0, "samples":len(pcm), "occurrences":occurrences, "silero_transitions_samples":transitions,
            "segments":final_sources, "source_ranges_samples":stt.source_ranges_samples,
            "submitted_pcm_sha256":sha256(submitted).hexdigest()}


def run(folder=ORIGINAL):
    # Every operation is on recorded memory/file data. No event loop or network socket is needed for these coroutines.
    coroutine = replay(folder)
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    finally:
        coroutine.close()
    raise ValueError("Offline replay unexpectedly required asynchronous I/O")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, default=ORIGINAL)
    result = run(parser.parse_args().case)
    print(json.dumps({k:v for k,v in result.items() if k != "source_ranges_samples"}))
