from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from math import gcd
import struct
import wave

import numpy as np


PCM_RATES = frozenset({8000, 16000, 24000, 48000})
PLAYOUT_RMS = .004


@dataclass(frozen=True)
class SignalBounds:
    first_sample: int
    last_sample: int
    active_samples: int


class SignalMeter:
    """Measure active PCM on 10 ms RMS windows without retaining the waveform."""

    def __init__(self, rate):
        self.width = rate // 100
        self.offset = 0
        self.pending = b""
        self.first = None
        self.last = 0
        self.active = 0

    def _measure(self, windows):
        width = windows.shape[1]
        active = np.flatnonzero(np.mean(windows ** 2, axis=1) >= (PLAYOUT_RMS * 32768) ** 2)
        if len(active):
            if self.first is None:
                self.first = self.offset + int(active[0]) * width
            self.last = self.offset + (int(active[-1]) + 1) * width
            self.active += len(active) * width
        self.offset += windows.size

    def add(self, data):
        data = self.pending + data
        width_bytes = self.width * 2
        full_bytes = len(data) // width_bytes * width_bytes
        if full_bytes:
            windows = np.frombuffer(data[:full_bytes], dtype="<i2").astype(np.float64).reshape(-1, self.width)
            self._measure(windows)
        self.pending = data[full_bytes:]

    def finish(self):
        if self.pending:
            self._measure(np.frombuffer(self.pending, dtype="<i2").astype(np.float64)[None, :])
            self.pending = b""
        return None if self.first is None else SignalBounds(self.first, self.last, self.active)


def _bounded_wave(wav, info):
    """Resolve unknown RIFF/data lengths against the complete received body for decoding."""
    unknown = 0xffffffff
    if len(wav) < 12 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise ValueError("Expected RIFF/WAVE")
    riff_size = struct.unpack_from("<I", wav, 4)[0]
    info.update(riff_wave=True, riff_size=riff_size)
    end = len(wav) if riff_size == unknown else 8 + riff_size
    if end > len(wav) or end < 12:
        raise ValueError("Incomplete RIFF container")
    offset = 12
    align = None
    while offset + 8 <= end:
        kind, size = struct.unpack_from("<4sI", wav, offset)
        payload = offset + 8
        if kind == b"data":
            info["data_size"] = size
            count = end - payload if size == unknown else size
            if not align or count > end - payload or count % align:
                raise ValueError("Incomplete or misaligned PCM data")
            if size == unknown or riff_size == unknown:
                # The cached WAV and SHA retain the provider's original headers.
                decoded = bytearray(wav)
                struct.pack_into("<I", decoded, 4, end - 8)
                struct.pack_into("<I", decoded, offset + 4, count)
                return decoded
            return wav
        if size > end - payload:
            raise ValueError("Incomplete WAV chunk")
        if kind == b"fmt ":
            if size < 16:
                raise ValueError("Incomplete WAV format")
            tag, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", wav, payload)
            info.update(format_tag=tag, channels=channels, rate=rate, bits=bits, block_align=align)
            if (tag not in (1, 0xfffe) or channels not in (1, 2) or bits != 16 or rate not in PCM_RATES
                    or align != channels * 2 or byte_rate != rate * align):
                raise ValueError("Unsupported WAV format")
        offset = payload + size + (size % 2)
    raise ValueError("Missing WAV data")


def leading_silence_samples(data, rate):
    """Locate the first 20 ms RMS window crossing the browser's .004 output threshold."""
    samples = np.frombuffer(data, dtype="<i2")
    width = rate // 50
    for start in range(0, len(samples), width):
        window = samples[start:start + width].astype(np.float64)
        if np.dot(window, window) >= len(window) * (PLAYOUT_RMS * 32768) ** 2:
            return start
    return len(samples)


@dataclass(frozen=True)
class PCM:
    """Mono signed little-endian 16-bit linear PCM."""

    data: bytes
    rate: int

    def __post_init__(self):
        if self.rate not in PCM_RATES:
            raise ValueError(f"Unsupported PCM sample rate: {self.rate}")
        if not isinstance(self.data, bytes) or len(self.data) % 2:
            raise ValueError("PCM needs complete signed 16-bit samples")

    @property
    def samples(self):
        return len(self.data) // 2

    @property
    def digest(self):
        return sha256(self.data).hexdigest()

    def array(self):
        return np.frombuffer(self.data, dtype="<i2")

    @classmethod
    def from_samples(cls, samples, rate):
        samples = np.asarray(samples)
        if samples.ndim != 1 or not np.all(np.isfinite(samples)):
            raise ValueError("Expected a finite mono PCM sample sequence")
        return cls(np.rint(samples).clip(-32768, 32767).astype("<i2").tobytes(), rate)

    @classmethod
    def from_wav(cls, wav, *, header_info=None):
        with wave.open(BytesIO(_bounded_wave(wav, header_info if header_info is not None else {})), "rb") as reader:
            frames = reader.getnframes()
            channels = reader.getnchannels()
            if channels not in (1, 2) or reader.getsampwidth() != 2:
                raise ValueError("Expected a mono or stereo 16-bit PCM WAV")
            data = reader.readframes(frames)
            if len(data) != frames * channels * 2:
                raise ValueError("Incomplete PCM WAV")
            rate = reader.getframerate()
            if channels == 2:
                stereo = np.frombuffer(data, dtype="<i2").reshape(-1, 2)
                return cls.from_samples(stereo.mean(axis=1), rate)
            return cls(data, rate)

    def wav(self):
        output = BytesIO()
        with wave.open(output, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(self.rate)
            writer.writeframes(self.data)
        return output.getvalue()


@lru_cache(maxsize=24)
def _lowpass_kernel(rate, cutoff_hz, half_width):
    time = np.arange(-half_width, half_width + 1)
    width = 2 * cutoff_hz / rate
    kernel = width * np.sinc(width * time) * np.blackman(time.size)
    return kernel / kernel.sum()


def _centered_fir(samples, kernel):
    half_width = (kernel.size - 1) // 2
    return np.convolve(samples, kernel, mode="full")[half_width:half_width + samples.size]


def resample(pcm, rate):
    """Windowed sinc conversion with passband protection and duration rounding."""
    if rate not in PCM_RATES:
        raise ValueError(f"Unsupported PCM sample rate: {rate}")
    if pcm.rate == rate:
        return pcm
    if not pcm.samples:
        return PCM(b"", rate)

    common = gcd(pcm.rate, rate)
    up, down = rate // common, pcm.rate // common
    target_count = (pcm.samples * up + down // 2) // down
    upsampled = np.zeros(pcm.samples * up)
    upsampled[::up] = pcm.array()
    kernel = _lowpass_kernel(pcm.rate * up, min(pcm.rate, rate) * 0.45, 24 * max(up, down))
    filtered = _centered_fir(upsampled, kernel * up)
    return PCM.from_samples(filtered[::down][:target_count], rate)


def encode_mulaw(pcm):
    """Encode 8 kHz linear PCM as single-byte ITU-T G.711 μ-law samples."""
    if pcm.rate != 8000:
        raise ValueError("G.711 μ-law needs 8 kHz PCM")
    scaled = pcm.array().astype(np.int32) >> 2
    biased = np.minimum(abs(scaled), 8158) + 33
    bounds = (63, 127, 255, 511, 1023, 2047, 4095, 8191)
    segment = np.searchsorted(bounds, biased)
    mantissa = (biased >> (segment + 1)) & 15
    value = (segment << 4) | mantissa
    mask = np.where(scaled < 0, 0x7F, 0xFF)
    return (value ^ mask).astype(np.uint8).tobytes()


def decode_mulaw(data):
    inverted = np.frombuffer(data, dtype=np.uint8).astype(np.int32) ^ 0xFF
    biased = (((inverted & 15) << 3) + 132) << ((inverted >> 4) & 7)
    sample = np.where(inverted & 0x80, 132 - biased, biased - 132)
    return PCM(sample.astype("<i2").tobytes(), 8000)


def telephone_codec(pcm):
    """Apply a 300–3400 Hz bandpass and a round trip through 8 kHz G.711."""
    if not pcm.samples:
        return pcm
    # A 12 ms half-width narrows both transitions, including the low edge.
    half_width = round(pcm.rate * 0.012)
    kernel = (_lowpass_kernel(pcm.rate, 3400, half_width)
              - _lowpass_kernel(pcm.rate, 300, half_width))
    bandlimited = PCM.from_samples(_centered_fir(pcm.array(), kernel), pcm.rate)
    coded = encode_mulaw(resample(bandlimited, 8000))
    restored = resample(decode_mulaw(coded), pcm.rate)
    # Two duration roundings can differ by a few samples for unaligned input.
    expected_bytes = pcm.samples * 2
    return PCM(restored.data[:expected_bytes].ljust(expected_bytes, b"\0"), pcm.rate)
