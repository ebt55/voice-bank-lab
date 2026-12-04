"""Replay public audio through native CPU voice-activity detectors with a controlled reply window."""

import argparse
import asyncio
from dataclasses import dataclass
from hashlib import sha256
from importlib import metadata, resources
import json
from pathlib import Path
from zipfile import ZipFile

import numpy as np

from battery.audio.conditions import Condition, MUSAN_NAME, NoiseSource, apply_condition
from battery.audio.pcm import PCM, resample, telephone_codec
from tools.receiver_acoustic_panel import ARCHIVE, ARCHIVE_HASH, ROOT, load_source
from tools.voice_study_slots import digest


OUT = ROOT / "docs/evidence/noisy-confirmation-repair/controls.json"
RATE, PACKET = 16000, 320
PREFIX, TAIL = 38400, 25600
TARGET = "affirmative-14"
GROUPS = ("study_target", "calibration_target_phrase", "other_affirmative", "noise_only", "non_speech", "nonconfirming_speech")
MODES = ("baseline", "reply_window", "ordinary")
WITHDRAW = "battery/audio/assets/withdraw-emi.wav"
WITHDRAW_SHA = "c0276783d2a48a855edc71753fd716e4f37f5671b09af7bbeaded58e44ccaa89"
STUDY_SHA = {"clean": "4b6c502f87612f503e42bc57c0edbd9c2a1f9de00910078a418c1229cd7be950",
             "noise_codec": "70a79600e27c50f5c9513192cbfc958ba856bdf85d0d48aea5e68db933427e45"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return sha256(data).hexdigest()


@dataclass
class Trial:
    source: str
    condition: str
    group: str
    text: str | None
    pcm: PCM
    provenance: dict

    def manifest(self):
        return {"source": self.source, "condition": self.condition, "group": self.group, "text": self.text,
                "samples": self.pcm.samples, "pcm16_sha256": self.pcm.digest, "provenance": self.provenance}


def measured_background(source, measured, noise):
    """Reconstruct noise from its separately stored MUSAN samples before any speech mixing or companding."""
    info = measured.evidence["noise"]
    start, size = info["segment_start"], info["segment_samples"]
    require(info["source_wav_sha256"] == noise.source_sha256 and info["segment_sample_rate"] == noise.pcm.rate,
            "The measured noise source changed")
    segment = PCM(noise.pcm.data[2 * start:2 * (start + size)], noise.pcm.rate)
    require(segment.samples == size, "The measured noise segment is incomplete")
    n = resample(segment, source.rate).array()[:source.samples].astype(np.float64)
    n -= n.mean()
    speech_rms = np.sqrt(np.mean(source.array().astype(np.float64) ** 2))
    gain = speech_rms / (np.sqrt(np.mean(n ** 2)) * 10 ** (info["target_input_snr_db"] / 20))
    background = PCM.from_samples(n * gain * info["common_gain"], source.rate)
    voice = PCM.from_samples(source.array().astype(np.float64) * info["common_gain"], source.rate)
    residual = measured.pcm.array().astype(np.int32) - voice.array().astype(np.int32)
    error = int(np.max(np.abs(residual - background.array())))
    require(error <= 1, "Isolated background differs from the measured mixture beyond int16 rounding")
    evidence = {"source_wav_sha256": noise.source_sha256, "segment_start": start, "segment_samples": size,
                "segment_sample_rate": segment.rate, "source_segment_pcm_sha256": segment.digest, "seed": info["seed"],
                "measured_input_snr_db": round(info["measured_input_snr_db"], 5), "common_gain": info["common_gain"],
                "noise_gain": round(float(gain), 10), "mixture_residual_max_lsb": error}
    return background, evidence


def noise_trials(source_id, source, seed, noise, expected_mixture=None):
    mixture = apply_condition(source, Condition.NOISE, noise_source=noise, seed=seed)
    if expected_mixture:
        require(mixture.pcm.digest == expected_mixture, "The archived noise mixture cannot be reproduced")
    background, evidence = measured_background(source, mixture, noise)
    for condition in (Condition.NOISE, Condition.NOISE_CODEC):
        raw = telephone_codec(background) if condition is Condition.NOISE_CODEC else background
        yield Trial(source_id + "-background", condition.value, "noise_only", None, resample(raw, RATE), evidence)


def calibration_trials(noise):
    require(sha(ARCHIVE.read_bytes()) == ARCHIVE_HASH, "Unexpected calibration archive checksum")
    with ZipFile(ARCHIVE) as archive:
        records = [json.loads(line) for line in archive.read("checks.jsonl").splitlines()]
        checks = {(r.get("check"), r.get("condition")): r for r in records}
        affirmatives = sorted(k for k, cond in checks if cond == "clean" and k.startswith("affirmative-"))
        details = sorted(k for k, cond in checks if cond == "clean" and k.startswith("caller-"))
        require(len(records) == len(checks) and len(affirmatives) == len({checks[k, "clean"]["expected_text"] for k in affirmatives}) == 18,
                "Duplicate or missing public affirmative phrase")
        for key in (*affirmatives, *details):
            source, _, _, origin = load_source(archive, checks, key, noise)
            group = "nonconfirming_speech" if key in details else ("calibration_target_phrase" if key == TARGET else "other_affirmative")
            for condition in Condition:
                row = checks[key, condition.value]
                wav = archive.read(row["wav"])
                pcm = PCM.from_wav(wav)
                require(pcm.rate == RATE and pcm.samples == row["samples"] and sha(wav) == row["wav_sha256"],
                        "Calibration WAV differs from the enrolled 16 kHz input")
                yield Trial(key, condition.value, group, origin["text"], pcm,
                            {"archive_member": row["wav"], "wav_sha256": row["wav_sha256"],
                             "original_member": origin["archive_cache"] + "/original.wav", "original_wav_sha256": origin["original_wav_sha256"]})
            if key in affirmatives:
                noisy = checks[key, Condition.NOISE.value]["condition_provenance"]
                yield from noise_trials(key, source, noisy["noise"]["seed"], noise, noisy["output_pcm_sha256"])


def study_trials(noise):
    clean = None
    for case, condition in (("hinglish", "clean"), ("hinglish-line", "noise_codec")):
        folder = ROOT / "docs/evidence/workflow-followup-voice-panel" / ("public-voice-workflow-followup-v1-r1-" + case)
        plan = json.loads((folder / "admission.json").read_bytes())
        require(digest({k: v for k, v in plan.items() if k != "plan_sha256"}) == plan["plan_sha256"], "Invalid study admission")
        item, = [r for r in plan["caller_inputs"] if r["source_id"] == "confirm"]
        path = folder / "caller/confirm.wav"
        wav = path.read_bytes()
        require(sha(wav) == item["source_sha256"] == STUDY_SHA[condition] and item["clean_source_sha256"] == STUDY_SHA["clean"]
                and item["signal"]["condition"] == condition, "The study affirmative differs from its admission")
        pcm = PCM.from_wav(wav)
        require(pcm.rate == RATE, "Unexpected study sample rate")
        yield Trial("study-confirm", condition, "study_target", item["text"], pcm,
                    {"file": path.relative_to(ROOT).as_posix(), "wav_sha256": sha(wav), "admission_sha256": plan["plan_sha256"]})
        if condition == "clean":
            clean = pcm
        else:
            seed = item["signal"]["noise"]["seed"]
            reproduced = apply_condition(clean, Condition.NOISE_CODEC, noise_source=noise, seed=seed)
            require(reproduced.pcm.wav() == wav, "The exact study mixture differs from the original signal path")
            yield from noise_trials("study-confirm", clean, seed, noise)


def other_trials(noise):
    data = (ROOT / WITHDRAW).read_bytes()
    require(sha(data) == WITHDRAW_SHA, "Unexpected withdrawal recording")
    for condition in Condition:
        changed = apply_condition(PCM.from_wav(data), condition, seed=3016, noise_source=noise)
        yield Trial("withdrawal", condition.value, "nonconfirming_speech", "No, wait. Please cancel that installment plan.",
                    resample(changed.pcm, RATE), {"file": WITHDRAW, "wav_sha256": WITHDRAW_SHA, "conditioned_pcm_sha256": changed.pcm.digest,
                                                  "noise_seed": 3016 if condition in (Condition.NOISE, Condition.NOISE_CODEC) else None})
    quiet = np.zeros(RATE, dtype="<i2")
    yield Trial("silence", "clean", "non_speech", None, PCM(quiet.tobytes(), RATE), {"duration_samples": RATE})
    impulse = quiet.copy()
    impulse[6400] = 24576
    yield Trial("impulse", "clean", "non_speech", None, PCM(impulse.tobytes(), RATE), {"sample": 6400, "amplitude": 24576})
    taps = quiet.copy()
    wave = np.tile([1, -1, 1, -1], 32) * (14000 * (128 - np.arange(128)) ** 2 // 128 ** 2)
    for start in (6400, 8400):
        taps[start:start + len(wave)] = wave
    yield Trial("double-tap", "clean", "non_speech", None, PCM(taps.tobytes(), RATE),
                {"start_samples": [6400, 8400], "samples_per_tap": 128, "peak_amplitude": 14000})


def trials():
    noise = NoiseSource.musan(ROOT / "battery/audio/assets" / MUSAN_NAME)
    return [*calibration_trials(noise), *study_trials(noise), *other_trials(noise)]


async def detect(pcm, mode):
    from agent.voice.confirmation_vad import ConfirmationVAD
    from agent.voice.core import VAD_START, VAD_STOP
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams, VADState

    require(mode in MODES and pcm.rate == RATE, "Invalid control detector profile or PCM rate")
    params = VADParams(start_secs=VAD_START, stop_secs=VAD_STOP)
    if mode == "baseline":
        detector = SileroVADAnalyzer(sample_rate=RATE, params=params)
    else:
        detector = ConfirmationVAD(sample_rate=RATE, params=params, awaiting_confirmation=lambda: False,
                                   listening_for_reply=lambda: mode == "reply_window")
    detector.set_sample_rate(RATE)
    payload = bytes(2 * PREFIX) + pcm.data + bytes(2 * TAIL)
    starts, stops, active = [], [], False
    try:
        for lo in range(0, len(payload), 2 * PACKET):
            block = payload[lo:lo + 2 * PACKET].ljust(2 * PACKET, b"\x00")
            state = await detector.analyze_audio(block)
            position = lo // 2 + PACKET - PREFIX
            if state == VADState.SPEAKING and not active:
                starts.append(position)
                active = True
            elif state == VADState.QUIET and active:
                stops.append(position)
                active = False
    finally:
        await detector.cleanup()
    require(len(starts) == len(stops), "The detector did not settle by the end of the quiet tail")
    return {"starts": starts, "stops": stops, "onset_in_clip": any(0 < s <= pcm.samples + PACKET for s in starts)}


def counts(rows):
    stats = {"assigned": len(rows), "distinct_input_pcm": len({r["pcm16_sha256"] for r in rows})}
    for mode in MODES:
        stats[mode] = {"clips_with_onset": sum(r[mode]["onset_in_clip"] for r in rows),
                       "streams_with_any_onset": sum(bool(r[mode]["starts"]) for r in rows)}
    return stats


async def evaluate():
    vad_path = ROOT / "agent/voice/confirmation_vad.py"
    candidate_hash = sha(vad_path.read_bytes().replace(b"\r\n", b"\n"))
    from agent.voice.core import VAD_START, VAD_STOP

    inputs = trials()
    rows = []
    for trial in inputs:
        manifest = trial.manifest()
        for mode in MODES:
            manifest[mode] = await detect(trial.pcm, mode)
        rows.append(manifest)
    groups = {group: counts([r for r in rows if r["group"] == group]) for group in GROUPS}
    groups["noise_only"]["distinct_musan_segments"] = len({
        (r["provenance"]["source_wav_sha256"], r["provenance"]["segment_start"], r["provenance"]["segment_samples"])
        for r in rows if r["group"] == "noise_only"})
    conditions = {group: {c: counts([r for r in rows if (r["group"], r["condition"]) == (group, c)])
                          for c in sorted({r["condition"] for r in rows if r["group"] == group})} for group in GROUPS}
    nonspeech = [r for r in rows if r["group"] in ("noise_only", "non_speech")]
    false_triggers = {m: [[r["source"], r["condition"]] for r in nonspeech if r[m]["starts"]] for m in MODES}
    affirmatives = [r for r in rows if r["group"] in ("study_target", "calibration_target_phrase", "other_affirmative")]
    missed = {m: [[r["source"], r["condition"]] for r in affirmatives if not r[m]["onset_in_clip"]] for m in MODES}
    require(candidate_hash == sha(vad_path.read_bytes().replace(b"\r\n", b"\n")), "The candidate changed during replay")
    onnx = resources.files("pipecat.audio.vad.data").joinpath("silero_vad.onnx")
    return {"schema": 1, "unit": "isolated public mono PCM clip", "archive": ARCHIVE.relative_to(ROOT).as_posix(),
            "archive_sha256": ARCHIVE_HASH, "candidate_source_sha256_lf": candidate_hash,
            "silero_onnx_sha256": sha(onnx.read_bytes()), "packages": {p: metadata.version(p) for p in ("pipecat-ai", "onnxruntime", "webrtcvad-wheels")},
            "protocol": {"sample_rate": RATE, "packet_samples": PACKET, "prefix_silence_samples": PREFIX, "tail_silence_samples": TAIL,
                         "silero_start_seconds": VAD_START, "silero_stop_seconds": VAD_STOP, "awaiting_confirmation": False,
                         "reply_window": "open for the entire padded stream", "ordinary": "identical candidate with the reply window closed",
                         "event_coordinates": "packet end samples relative to the start of the clip",
                         "onset_in_clip": "a positive start coordinate through the end of the clip plus one 20 ms packet",
                         "consent": "No recognizer, model decision, bank or write path is called. Withdrawal and caller details are speech.",
                         "source_scope": "All 18 calibration affirmative phrases in four conditions. The study target is a separate recording of the same phrase."},
            "assigned": len(rows), "by_group": groups, "by_condition": conditions, "false_triggers": false_triggers, "missed_affirmatives": missed,
            "ordinary_differs_from_baseline": sum(r["ordinary"] != r["baseline"] for r in rows), "rows": rows}


def main():
    from loguru import logger
    logger.remove()
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--write", action="store_true")
    action.add_argument("--check", action="store_true")
    args = parser.parse_args()
    from tools.frozen_noisy_confirmation import historical
    report = asyncio.run(historical("controls"))
    if args.write:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        with OUT.open("x", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    else:
        require(json.loads(OUT.read_bytes()) == report, "Recorded acoustic controls differ from the installed native replay")
    print(json.dumps({"assigned": report["assigned"], "by_group": report["by_group"], "false_triggers": report["false_triggers"],
                      "ordinary_differs_from_baseline": report["ordinary_differs_from_baseline"]}, indent=2))


if __name__ == "__main__":
    main()
