from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path

import numpy as np

from .pcm import PCM, resample, telephone_codec


class Condition(StrEnum):
    CLEAN = "clean"
    NOISE = "noise"
    CODEC = "codec"
    NOISE_CODEC = "noise_codec"


MUSAN_NAME = "noise-free-sound-0015.wav"
MUSAN_SHA256 = "c085c2862cca722455a51c984bcc838e0f12650b556d6028bbe6f0b1387e97ed"
INPUT_SNR_DB = 10.0
TRANSFORM_VERSION = "caller-audio-v1"


@dataclass(frozen=True)
class NoiseSource:
    name: str
    origin: str
    source_sha256: str
    pcm: PCM

    @classmethod
    def musan(cls, path):
        wav = Path(path).read_bytes()
        digest = sha256(wav).hexdigest()
        if digest != MUSAN_SHA256:
            raise ValueError(f"MUSAN WAV does not match the pinned SHA-256 for {MUSAN_NAME}")
        return cls(MUSAN_NAME, "musan", digest, PCM.from_wav(wav))

    @classmethod
    def fixture(cls, *, seed=917, seconds=2, rate=16000):
        if type(seconds) is not int or seconds <= 0:
            raise ValueError("Fixture noise needs a positive duration")
        rng = np.random.Generator(np.random.PCG64(seed))
        pcm = PCM.from_samples(rng.integers(-12000, 12000, size=seconds * rate), rate)
        return cls("synthetic-test-noise", "synthetic_fixture", sha256(pcm.wav()).hexdigest(), pcm)


@dataclass(frozen=True)
class ConditionedAudio:
    pcm: PCM
    evidence: dict


def _rms(samples):
    return float(np.sqrt(np.mean(np.square(samples))))


def _mix_noise(pcm, source, seed):
    if type(seed) is not int:
        raise ValueError("A recorded integer seed is required for noise")
    source_rate = source.pcm.rate
    source_count = (pcm.samples * source_rate + pcm.rate - 1) // pcm.rate
    possible_starts = source.pcm.samples - source_count + 1
    if not pcm.samples or possible_starts <= 0:
        raise ValueError("Noise condition needs a nonempty line and a sufficiently long noise clip")
    seed_digest = sha256(str(seed).encode("ascii")).digest()
    start = int.from_bytes(seed_digest, "big") % possible_starts
    segment = PCM(source.pcm.data[start * 2:(start + source_count) * 2], source_rate)
    signal = pcm.array().astype(np.float64)
    noise = resample(segment, pcm.rate).array()[:pcm.samples].astype(np.float64)
    noise -= noise.mean()
    signal_rms, noise_rms = _rms(signal), _rms(noise)
    if not signal_rms or not noise_rms:
        raise ValueError("Input SNR requires both a non-silent signal and non-silent noise")
    noise_gain = signal_rms / (noise_rms * 10**(INPUT_SNR_DB / 20))
    mix = signal + noise * noise_gain
    peak = max(float(abs(mix).max()), float(abs(signal).max()))
    gain = min(1.0, 32760 / peak)
    mixed = PCM.from_samples(mix * gain, pcm.rate)
    clean_reference = PCM.from_samples(signal * gain, pcm.rate).array().astype(np.float64)
    realized_noise = mixed.array().astype(np.float64) - clean_reference
    realized_rms = _rms(realized_noise)
    if not realized_rms:
        raise ValueError("Noise is below the PCM quantization threshold")
    realized_snr = 20 * np.log10(_rms(clean_reference) / realized_rms)
    return mixed, {
        "origin": source.origin,
        "name": source.name,
        "source_wav_sha256": source.source_sha256,
        "seed": seed,
        "segment_start": start,
        "segment_sample_rate": source_rate,
        "segment_samples": source_count,
        "target_input_snr_db": INPUT_SNR_DB,
        "measured_input_snr_db": float(realized_snr),
        "common_gain": gain,
    }


def apply_condition(pcm, condition, *, noise_source=None, seed=None):
    """Create the selected condition at the input sample rate and expose its provenance."""
    condition = Condition(condition)
    output = pcm
    evidence = {
        "condition": condition.value,
        "transform_version": TRANSFORM_VERSION,
        "sample_rate": pcm.rate,
        "samples": pcm.samples,
        "input_pcm_sha256": pcm.digest,
    }
    if condition in (Condition.NOISE, Condition.NOISE_CODEC):
        if noise_source is None:
            raise ValueError("Noise conditions require a supplied MUSAN or synthetic fixture source")
        output, evidence["noise"] = _mix_noise(output, noise_source, seed)
    if condition in (Condition.CODEC, Condition.NOISE_CODEC):
        output = telephone_codec(output)
        evidence["codec"] = {"name": "G.711 mu-law", "rate": 8000, "bandpass_hz": [300, 3400]}
    evidence["output_pcm_sha256"] = output.digest
    return ConditionedAudio(output, evidence)
