import asyncio
from fractions import Fraction
from importlib.util import find_spec
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless

from battery.audio.pcm import PCM, SignalMeter
from tools.node_runtime import node_json


ROOT = Path(__file__).resolve().parents[1]


# Feed the actual browser worklet with a render-clock simulation of received PCM.
RENDER = """
import fs from 'node:fs';
import { Playout } from './web/app/call/playout.ts';
const options = JSON.parse(process.argv[1]);
const { gapMs, last, challengeAt } = options;
const decoded = fs.readFileSync(0);
const startOfGap = gapMs * 48;
const cut = (last - 150) * 48;
const shiftAt = (last - 550) * 48;
const shift = 180 * 48;
const modes = ['complete', 'render phase offset', 'truncated', 'gapped', 'shifted', 'silence', 'interrupted'];
let observer, player, observations;
globalThis.sampleRate = 48000;
globalThis.AudioWorkletProcessor = class { port = {postMessage(frame) {
  const result = player.observe(frame, frame.end_ms - 20);
  if (result) observations.push(result);
}}; };
globalThis.registerProcessor = (_, C) => { observer = C; };
await import('./web/public/playout-observer.js');
const results = {};
for (const mode of modes) {
  player = new Playout();
  player.start(1, 0);
  const worklet = new observer();
  observations = [];
  for (let frame = 0; frame < decoded.length / 2 + 48000; frame += 128) {
    if (frame / 48 >= challengeAt) player.challenge(1, 'cd'.repeat(16));
    if (mode === 'interrupted' && frame >= cut) player.interrupt(1);
    globalThis.currentFrame = frame;
    const input = Float32Array.from({ length: 128 }, (_, i) => {
      const n = frame + i;
      if (mode === 'silence' || (mode === 'truncated' && n >= cut) ||
          (mode === 'gapped' && n >= startOfGap && n < startOfGap + 4800) ||
          (mode === 'shifted' && n >= shiftAt && n < shiftAt + shift)) return 0;
      const playoutSample = mode === 'render phase offset' ? n - 173 : n;
      const x = (mode === 'shifted' && n >= shiftAt ? n - shift : playoutSample) * 2;
      return x >= 0 && x + 1 < decoded.length ? decoded.readInt16LE(x) / 32768 : 0;
    });
    worklet.process([[input]], [[new Float32Array(128)]]);
  }
  results[mode] = observations;
}
console.log(JSON.stringify(results));
"""


@skipUnless(find_spec("aiortc"), "requires pinned WebRTC dependencies")
class WebRtcMediaTests(TestCase):
    def test_a_missing_render_quantum_cannot_supply_complete_playback(self):
        from agent.voice.webrtc_media import RenderReference

        reference = RenderReference(600, 30, 300, [100, 0, 0, 0, 100, 100],
                                    activity_windows=tuple([True] * 10 + [False] * 30 + [True] * 20))
        observation = {"observed_audio_ms": 740, "observed_signal_span_ms": 600, "observed_tail_ms": 140,
                       "active_audio_ms": 300, "observed_activity_regions_ms": [100, 0, 0, 0, 100, 100]}
        self.assertTrue(reference.matches({**observation, "observed_render_gaps_ms": []}))
        for gap in ([240, 242.667], [450, 452.667], [240, 250]):
            with self.subTest(gap=gap):
                self.assertFalse(reference.matches({**observation, "observed_render_gaps_ms": [gap]}))

    def stream(self, waveform, *, lead_ms=500):
        import numpy as np
        from av import AudioFrame
        from aiortc.codecs.opus import OpusDecoder, OpusEncoder
        from aiortc.jitterbuffer import JitterFrame
        from agent.voice.webrtc_media import OutboundOpus

        lead = waveform.rate * lead_ms // 1000
        media = OutboundOpus(waveform.rate)
        encoder, browser_decoder = OpusEncoder(), OpusDecoder()
        decoded = []
        raw = np.pad(np.frombuffer(waveform.data, dtype="<i2"), (lead, waveform.rate // 2))
        for offset in range(0, len(raw) - media.width + 1, media.width):
            frame = AudioFrame.from_ndarray(raw[offset:offset + media.width][None, :], layout="mono")
            frame.sample_rate = waveform.rate
            frame.pts = offset
            frame.time_base = Fraction(1, waveform.rate)
            media.observe_raw(frame)
            packets, stamp = encoder.encode(frame)
            for packet in packets:
                media.observe_packet(stamp, packet)
                for rendered in browser_decoder.decode(JitterFrame(packet, stamp)):
                    mono = rendered.to_ndarray().astype(np.int32).reshape(-1, 2).mean(axis=1)
                    decoded.append(mono.astype("<i2").tobytes())
        return media, b"".join(decoded), lead

    def test_archived_aura_opus_accepts_full_render_and_rejects_impaired_render(self):
        evidence = ROOT / "docs/evidence/sitting1"
        for name in ("agent-card.wav", "agent-mobile.wav"):
            for phase in (0, 10):
                with self.subTest(wav=name, phase=phase):
                    pcm = PCM.from_wav((evidence / name).read_bytes())
                    media, decoded, lead = self.stream(pcm, lead_ms=500 + phase)
                    bounds = media._match(pcm.data, 0)
                    self.assertEqual(bounds, (lead, lead + pcm.samples))
                    reference = media._reference(*bounds, pcm.samples)
                    start = lead // media.width
                    first_active = start + list(media.decoded)[start:].index(True)
                    meter = SignalMeter(pcm.rate)
                    meter.add(pcm.data)
                    first = first_active * 10
                    last = first + reference.span_ms
                    options = {"gapMs": first + reference.regions.index(100, 3) * 100,
                               "last": last, "challengeAt": last + reference.tail_ms}
                    data = node_json(["--input-type=module", "-e", RENDER, json.dumps(options)],
                                     pcm=decoded, cwd=ROOT)
                    if name == "agent-mobile.wav":
                        raw_active_ms = meter.finish().active_samples * 1000 / pcm.rate
                        self.assertGreater(abs(raw_active_ms - reference.active_ms), 180)
                    for mode in ("complete", "render phase offset"):
                        self.assertTrue(any(reference.matches(report) for report in data[mode]), mode)
                        self.assertEqual(data[mode][0]["proof_id"], "cd" * 16)
                    for mode in ("truncated", "gapped", "shifted", "silence", "interrupted"):
                        self.assertFalse(any(reference.matches(report) for report in data[mode]), mode)
                    for mode in ("silence", "interrupted"):
                        self.assertEqual(data[mode], [], mode)

    def test_packet_reference_requires_exact_submitted_waveform_and_media_clock(self):
        pcm = PCM.from_wav((ROOT / "docs/evidence/sitting1/agent-card.wav").read_bytes())
        media, _, lead = self.stream(pcm)
        self.assertIsNone(media._match(pcm.data, lead + media.width))
        replacement = pcm.data[:5000] + b"\x01\x00" * 100 + pcm.data[5200:]
        self.assertIsNone(media._match(replacement, 0))
        with self.assertRaisesRegex(ValueError, "Discontinuous"):
            media.observe_packet(media.decoded_end + 960, b"unused")

    def test_streamed_reply_can_span_sender_idle_but_must_include_every_source_sample(self):
        from aiortc import RTCPeerConnection
        from aiortc.codecs import CODECS
        from pipecat.transports.smallwebrtc.transport import RawAudioTrack
        from agent.voice.webrtc_media import OutboundOpus

        async def exercise():
            pcm = PCM.from_wav((ROOT / "docs/evidence/sitting1/agent-card.wav").read_bytes())
            media = OutboundOpus(pcm.rate)
            frame_bytes = media.width * 2
            split = 20 * frame_bytes
            # Include actual submitted silence and a partial final frame with
            # an identifiable last sample, as in the owner's packet lengths.
            voice = pcm.data[pcm.rate * 2:pcm.rate * 2 + 2 * split]
            first = voice[:split]
            second = bytes(frame_bytes) + voice[split:] + b"\x37\x01"
            waveform = first + second
            pc = RTCPeerConnection()
            try:
                sender = pc.addTransceiver("audio").sender
                connection = SimpleNamespace(pc=pc, replace_audio_track=sender.replaceTrack)
                media.attach(connection)
                track = RawAudioTrack(pcm.rate)
                track._start = 0  # Advance the real sender clock without wall-time pacing.
                connection.replace_audio_track(track)
                opus = next(codec for codec in CODECS["audio"] if codec.mimeType.lower() == "audio/opus")

                async def tick(count):
                    for _ in range(count):
                        await sender._next_encoded_frame(opus)

                await tick(10)
                track.add_audio_bytes(first)
                await tick(20)
                await tick(12)  # The queue runs dry while awaiting the next TTS chunk.
                track.add_audio_bytes(second + bytes((-len(second)) % frame_bytes))
                await tick(30)
                self.assertIsNone(media.failure)
                reference = await media.reference(waveform, 10 * media.width)
                self.assertIsNotNone(reference)
                self.assertEqual(reference.sender_idle_ms, 120)
                self.assertIsNone(media._match(first + second[frame_bytes:], 0))  # submitted silence
                self.assertIsNone(media._match(waveform[:-2] + b"\x38\x01", 0))  # missing final sample
                self.assertIsNone(media._match(first + bytes(2 * frame_bytes) + second, 0))
            finally:
                await pc.close()

        asyncio.run(exercise())
