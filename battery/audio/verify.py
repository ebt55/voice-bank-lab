"""Reproduce the audio condition measurements with deterministic generated input."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from .conditions import Condition, NoiseSource, apply_condition
from .pcm import PCM


def verification_input():
    rate = 48000
    positions = np.arange(rate, dtype=np.int64)
    low = 8000 - (32000 * abs(positions * 700 % rate - rate // 2) // rate)
    high = 3000 - (12000 * abs(positions * 5800 % rate - rate // 2) // rate)
    return PCM.from_samples(low + high, rate)


def verify(noise_source, wav_dir=None):
    source = verification_input()
    rows = {}
    if wav_dir is not None:
        wav_dir.mkdir(parents=True, exist_ok=True)
    for condition in Condition:
        result = apply_condition(source, condition, noise_source=noise_source, seed=319)
        wav = result.pcm.wav()
        if wav_dir is not None:
            (wav_dir / f"{condition.value}.wav").write_bytes(wav)
        rows[condition.value] = {**result.evidence, "wav_sha256": sha256(wav).hexdigest()}
    return {"input_origin": "synthetic_dsp_probe", "noise_origin": noise_source.origin, "conditions": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--musan", type=Path, help="Path to the pinned MUSAN WAV")
    parser.add_argument("--wav-dir", type=Path, help="Optional directory for the four output WAVs")
    parser.add_argument("--output", type=Path, help="Optional JSON evidence path")
    args = parser.parse_args()
    source = NoiseSource.musan(args.musan) if args.musan else NoiseSource.fixture()
    result = json.dumps(verify(source, args.wav_dir), indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
