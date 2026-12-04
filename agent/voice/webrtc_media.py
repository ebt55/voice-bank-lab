"""Observe the actual local WebRTC sender's raw frames and encoded Opus timeline."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from itertools import islice, zip_longest

from aiortc.codecs.opus import OpusDecoder
from aiortc.jitterbuffer import JitterFrame
import numpy as np

from battery.audio.pcm import PLAYOUT_RMS


RENDER_RATE = 48_000
WINDOW_MS = 10
REGION_MS = 100
MAX_TURN_SECONDS = 59
_RING_WINDOWS = (MAX_TURN_SECONDS + 5) * 100


def measured_regions(value):
    return (isinstance(value, list) and len(value) <= 60_000 // REGION_MS
            and all(type(ms) is int and 0 <= ms <= REGION_MS for ms in value))


def measured_gaps(value):
    return (isinstance(value, list) and len(value) <= 16
            and all(isinstance(gap, list) and len(gap) == 2
                    and all(type(ms) in (int, float) and 0 <= ms < 60_000 for ms in gap)
                    and gap[0] < gap[1] for gap in value))


@dataclass(frozen=True)
class RenderReference:
    span_ms: int
    tail_ms: int
    active_ms: int
    regions: list[int]
    sender_idle_ms: int = 0
    activity_windows: tuple[bool, ...] = field(default=(), repr=False)

    def metrics(self):
        active_runs = []
        for i, active in enumerate(self.activity_windows):
            if active:
                start = i * WINDOW_MS
                if active_runs and active_runs[-1][1] == start:
                    active_runs[-1][1] += WINDOW_MS
                else:
                    active_runs.append([start, start + WINDOW_MS])
        return {"span_ms": self.span_ms, "tail_ms": self.tail_ms, "active_ms": self.active_ms,
                "regions": self.regions, "sender_idle_ms": self.sender_idle_ms, "active_runs_ms": active_runs}

    def matches(self, observation):
        """Compare receiver-measured bins to the private, decoded Opus timeline."""
        elapsed = observation.get("observed_audio_ms")
        span = observation.get("observed_signal_span_ms")
        active = observation.get("active_audio_ms")
        tail = observation.get("observed_tail_ms")
        regions = observation.get("observed_activity_regions_ms")
        gaps = observation.get("observed_render_gaps_ms")
        if (not all(type(ms) is int and 0 <= ms < 60_000 for ms in (elapsed, span, active, tail))
                or gaps != []
                or not measured_regions(regions) or len(regions) != (span + REGION_MS - 1) // REGION_MS
                or not 0 < active <= span or abs(sum(regions) - active) > min(42, (len(regions) + 1) // 2)
                or regions[-1] > span - REGION_MS * (len(regions) - 1) + 1):
            return False
        # The receiver bins on its own first signal. A few milliseconds of phase
        # difference can produce one short final bin on only one side.
        return (elapsed >= self.span_ms + self.tail_ms - 1 and abs(elapsed - span - tail) <= 2
                and tail >= max(100, self.tail_ms) - 1
                and abs(span - self.span_ms) <= min(40, .12 * self.span_ms) + 1
                and abs(active - self.active_ms) <= min(180, .12 * self.active_ms) + 1
                and all(abs(got - wanted) <= 40 for got, wanted in zip_longest(regions, self.regions, fillvalue=0)))


class OutboundOpus:
    """Per-peer observation of the pinned SmallWebRTC → aiortc Opus path.

    Raw track samples anchor the exact TTS waveform, including its quiet edges.
    A continuous independent decoder then measures what the actual encoder put
    on that same sample clock. The browser must still observe its own rendering.
    """

    def __init__(self, source_rate):
        self.width = source_rate // 100
        self.source_rate = source_rate
        self.raw = deque(maxlen=_RING_WINDOWS)
        self.decoded = deque(maxlen=_RING_WINDOWS)
        self.raw_end = 0
        self.decoded_end = 0
        self.failure = None
        self.decoder = OpusDecoder()
        self.track = None

    @property
    def usable(self):
        return self.failure is None

    def attach(self, connection):
        """Install instance-local hooks before returning the SDP answer."""
        sender, = [t.sender for t in connection.pc.getTransceivers() if t.kind == "audio"]
        next_frame = sender._next_encoded_frame
        replace_track = connection.replace_audio_track

        def replace_audio(track):
            self.track = track
            receive = track.recv
            add_audio = track.add_audio_bytes
            queued_frames = 0

            def observed_add(audio):
                nonlocal queued_frames
                future = add_audio(audio)
                queued_frames += len(audio) // (2 * self.width)
                return future

            async def observed_recv():
                nonlocal queued_frames
                frame = await receive()
                if self.usable:
                    try:
                        # RawAudioTrack emits one queued frame, or synthesizes
                        # silence when its queue is empty at this clock tick.
                        self.observe_raw(frame, idle=queued_frames == 0)
                        if queued_frames:
                            queued_frames -= 1
                    except Exception:
                        self.failure = "unexpected_raw_frame"
                return frame

            track.add_audio_bytes = observed_add
            track.recv = observed_recv
            replace_track(track)

        async def observed_encode(codec):
            frame = await next_frame(codec)
            if frame is not None and self.usable:
                try:
                    if codec.mimeType.lower() != "audio/opus" or len(frame.payloads) != 1:
                        raise ValueError("Unexpected audio packet format")
                    self.observe_packet(frame.timestamp, frame.payloads[0])
                except Exception:
                    # Observation is independent from media delivery. It fails closed.
                    self.failure = "unexpected_encoded_frame"
            return frame

        connection.replace_audio_track = replace_audio
        sender._next_encoded_frame = observed_encode

    async def resend_pcm(self, waveform):
        """Resend cached mono PCM through the same paced track, with at most one 20-ms block queued."""
        width = 2 * self.width
        if not self.usable or self.track is None or not waveform or len(waveform) % 2:
            raise ValueError("Original WebRTC audio route is unavailable")
        for offset in range(0, len(waveform), 2 * width):
            chunk = waveform[offset:offset + 2 * width]
            chunk += bytes(-len(chunk) % width)
            if not await self.track.add_audio_bytes(chunk):
                raise ValueError("WebRTC audio route closed during receipt replay")

    def observe_raw(self, frame, *, idle=False):
        if (frame.pts != self.raw_end or frame.sample_rate != self.source_rate
                or frame.samples != self.width or frame.layout.name != "mono" or frame.format.name != "s16"):
            raise ValueError("Unexpected raw audio frame")
        data = frame.to_ndarray().astype("<i2", copy=False).tobytes()
        if idle and data != bytes(len(data)):
            raise ValueError("Unexpected non-silent idle audio")
        self.raw.append(None if idle else data)
        self.raw_end += self.width

    def observe_packet(self, stamp, payload):
        if stamp != self.decoded_end:
            raise ValueError("Discontinuous Opus media clock")
        frame, = self.decoder.decode(JitterFrame(payload, stamp))
        if frame.samples != 960 or frame.pts != stamp or frame.sample_rate != RENDER_RATE:
            raise ValueError("Unexpected decoded Opus frame")
        samples = frame.to_ndarray().astype(np.float64).reshape(2, 480, 2).mean(axis=2)
        active = np.mean(samples * samples, axis=1) >= (PLAYOUT_RMS * 32768) ** 2
        self.decoded.extend(active.tolist())
        self.decoded_end += 960

    async def reference(self, waveform, issued_at):
        """Wait for both continuous raw and decoded coverage of the exact reply."""
        if not self.usable or not waveform or len(waveform) > 2 * self.source_rate * MAX_TURN_SECONDS:
            return None
        found = None
        sent_samples = len(waveform) // 2
        earliest = max(0, issued_at - self.source_rate // 4)
        try:
            # TTS can finish ahead of paced RTP. A few seconds cover transport setup
            # and decoding without holding a turn open indefinitely on missing media.
            async with asyncio.timeout(sent_samples / self.source_rate + 3):
                while self.usable:
                    if found is None and self.raw_end >= earliest + sent_samples:
                        found = self._match(waveform, earliest)
                    if found is not None:
                        evidence = self._reference(*found, sent_samples)
                        if evidence is not None:
                            return evidence
                    if self.raw_end > earliest + sent_samples + 2 * self.source_rate:
                        return None
                    await asyncio.sleep(.02)
        except TimeoutError:
            return None
        return None

    def _match(self, waveform, earliest):
        raw_start = self.raw_end - len(self.raw) * self.width
        skip = max(0, (earliest - raw_start + self.width - 1) // self.width)
        # Match every source byte, including digital silence and the final
        # partial frame. Only track-generated idle ticks can sit between them.
        positions = []
        chunks = []
        for index, chunk in enumerate(islice(self.raw, skip, None), start=skip):
            if chunk is not None:
                positions.append(raw_start + index * self.width)
                chunks.append(chunk)
        received = b"".join(chunks)
        offset = 0
        while (offset := received.find(waveform, offset)) != -1:
            if offset % (2 * self.width) == 0:
                start_frame = offset // (2 * self.width)
                last_frame, last_sample = divmod((offset + len(waveform)) // 2 - 1, self.width)
                first = positions[start_frame]
                end = positions[last_frame] + last_sample + 1
                return first, end
            offset += 1
        return None

    def _reference(self, first_sample, end_sample, source_samples):
        start = first_sample // self.width
        # Include the final packet boundary and the downstream codec filter tail.
        end = (end_sample + self.width - 1) // self.width + 3
        decoded_end = self.decoded_end // 480
        decoded_start = decoded_end - len(self.decoded)
        if not decoded_start <= start < end <= decoded_end:
            return None
        flags = list(self.decoded)[start - decoded_start:end - decoded_start]
        if not any(flags):
            return None
        first = flags.index(True)
        last = len(flags) - flags[::-1].index(True)
        flags = flags[first:last]
        region = REGION_MS // WINDOW_MS
        return RenderReference(len(flags) * WINDOW_MS, (end - start - last) * WINDOW_MS,
                               sum(flags) * WINDOW_MS,
                               [sum(flags[i:i + region]) * WINDOW_MS for i in range(0, len(flags), region)],
                               (end_sample - first_sample - source_samples) * 1000 // self.source_rate,
                               tuple(flags))
