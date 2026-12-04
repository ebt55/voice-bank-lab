"""Replay eight committed caller utterances through the local receiver signal detector."""
import argparse
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
from itertools import groupby
import json
from pathlib import Path
import shutil
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np

from battery.audio.conditions import Condition, MUSAN_NAME, NoiseSource, apply_condition
from battery.audio.pcm import PCM, resample, telephone_codec


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/evidence/natural-callers/voice-probe/voice-calibration-v2-01.zip"
ARCHIVE_HASH = "c29ba5df9638bf1a0b1f394eacdacd5263fd484beed8566233bcd1736bc7892d"
SOURCES = ("affirmative-01", "affirmative-03", "caller-card", "caller-fallback-dob",
           "caller-fallback-mobile", "caller-fallback-name", "caller-otp", "caller-registered-dob")
SCHEDULES = ("voiced", "natural_pause", "just_after", "no_caller", "echo_only")
RATE = 48000
WINDOW = RATE // 100
FAR_ASSET = "agent-mobile.wav"
ECHO_DELAY_MS = 73
ECHO_GAIN = .35


def require(test, message):
    if not test:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def padded(data, size, start=0):
    result = np.zeros(size, dtype="<i2")
    result[start:start + len(data)] = data
    return result


def activity(samples, threshold):
    count = (len(samples) + WINDOW - 1) // WINDOW
    data = padded(samples, count * WINDOW).reshape(count, WINDOW).astype(np.float64)
    return np.mean(data * data, axis=1) >= (32768 * threshold) ** 2


def first(flags):
    active = np.flatnonzero(flags)
    return int(active[0]) if len(active) else None


def schedule_anchors(remote):
    # Use only the agent waveform and a fixed source index, before observing any detector decision.
    voiced = [i for i in range(50, len(remote) - 55) if remote[i:i + 15].all()]
    pauses = []
    for active, indices in groupby(range(len(remote)), key=lambda i: bool(remote[i])):
        run = list(indices)
        if not active and len(run) >= 8 and 50 <= run[0] and run[-1] < len(remote) - 55:
            pauses.append(run[len(run) // 2])
    require(voiced and pauses, "Expected both active and interior quiet intervals in the retained downlink")
    return [(voiced[int((index + .5) * len(voiced) / len(SOURCES))], pauses[index % len(pauses)])
            for index in range(len(SOURCES))]


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf8", newline="\n")


def load_source(archive, checks, key, noise):
    first_check = checks[(key, "clean")]
    evidence = first_check["caller_speech"]
    with ZipFile(BytesIO(archive.read("cache/" + evidence["key"] + ".zip"))) as cache:
        original = cache.read("original.wav")
    require(digest(original) == evidence["wav_sha256"], "Unexpected original caller recording")
    source = PCM.from_wav(original)
    waves, inputs = {}, {}
    noise_only = None
    for condition in Condition:
        row = checks[(key, condition.value)]
        wav = archive.read(row["wav"])
        require(digest(wav) == row["wav_sha256"], "Archived conditioned WAV hash mismatch")
        derived = apply_condition(source, condition, noise_source=noise, seed=3016)
        require(derived.pcm.digest == row["condition_provenance"]["output_pcm_sha256"],
                "The local transform differs from the archived speech calibration")
        archived = PCM.from_wav(wav)
        require(resample(derived.pcm, 16000).digest == archived.digest, "Conditioned sample mismatch")
        waves[condition] = resample(archived, RATE)
        inputs[condition.value] = {"archive_member": row["wav"], "wav_sha256": digest(wav),
                                   "receiver_pcm48_sha256": waves[condition].digest}
        if condition is Condition.NOISE:
            info = derived.evidence["noise"]
            clean = PCM.from_samples(source.array().astype(float) * info["common_gain"], source.rate)
            residual = derived.pcm.array().astype(np.int32) - clean.array().astype(np.int32)
            noise_only = PCM.from_samples(residual, source.rate)
            noise_provenance = info
    manifest = {"source": key, "text": first_check["expected_text"], "synthesis": evidence["request"],
                "original_wav_sha256": digest(original), "archive_cache": "cache/" + evidence["key"] + ".zip",
                "original_pcm_sha256": source.digest, "conditions": inputs, "noise": noise_provenance}
    return source, noise_only, waves, manifest


def near_control(source, noise_only, condition, start, remote_original, echo):
    noisy = condition in (Condition.NOISE, Condition.NOISE_CODEC)
    background = noise_only.array() if noisy else np.zeros(source.samples, dtype="<i2")
    # Build the control before mu-law so companding a speech/noise mixture cannot leak caller speech.
    scale = source.rate / RATE
    noise_start = round(start * scale)
    delay = source.rate * ECHO_DELAY_MS // 1000
    remote = resample(remote_original, source.rate).array()
    n = max(noise_start + len(background), delay + len(remote) if echo else 0)
    mixture = np.zeros(n, dtype=float)
    mixture[noise_start:noise_start + len(background)] = background
    if echo:
        mixture[delay:delay + len(remote)] += remote * ECHO_GAIN
    sample = PCM.from_samples(mixture, source.rate)
    if condition in (Condition.CODEC, Condition.NOISE_CODEC):
        sample = telephone_codec(sample)
    return resample(resample(sample, 16000), RATE).array()


def make_trial(schedule, target, source, noise_only, condition, waves, remote_original, far):
    label_condition = Condition.CODEC if condition in (Condition.CODEC, Condition.NOISE_CODEC) else Condition.CLEAN
    clean = waves[label_condition].array()
    label = activity(clean, .012)
    first_active = first(label)
    first_sustained = first(label[:-2] & label[1:-1] & label[2:])
    require(first_sustained is not None, "No three-window speech reference")
    no_speaker = schedule in ("no_caller", "echo_only")
    if schedule == "just_after":
        target = int(np.flatnonzero(activity(far, .004))[-1]) + 1 + 2
    start_bin = target - (first_active if schedule == "just_after" else first_sustained)
    require(start_bin >= 0, "Caller schedule starts before the observation")
    start = start_bin * WINDOW
    if no_speaker:
        near = near_control(source, noise_only, condition, start, remote_original, schedule == "echo_only")
    else:
        waveform = waves[condition].array()
        near = padded(waveform, start + len(waveform), start)
    n = ((max(len(far), len(near)) + RATE // 4 + WINDOW - 1) // WINDOW) * WINDOW
    near = padded(near, n)
    truth_pcm = np.zeros(n, dtype="<i2") if no_speaker else padded(clean, n, start)
    speech = activity(truth_pcm, .012)
    output = activity(padded(far, n), .004)
    onset = first(speech[:-2] & speech[1:-1] & speech[2:])
    return near, speech & output, {"near_stream_pcm48_sha256": digest(near.tobytes()), "stream_samples": n,
        "scheduled_source_ms": start_bin * 10, "reference_speech_onset_ms": onset * 10 if onset is not None else None,
        "remote_active_at_speech_onset": bool(output[onset]) if onset is not None else None,
        "near_mix_first_active_ms": (None if (i := first(activity(near, .012))) is None else i * 10)}


def assess(row, overlap, decision):
    timing = decision["detected_clock_ms"] if decision else None
    actual = first(overlap)
    # Match the measured speech/remote windows against the detector's actual 120 ms decision evidence.
    supported = timing is not None and bool(overlap[max(0, timing // 10 - 12):timing // 10].any())
    if timing is not None:
        outcome = "hold_with_overlap" if supported else "hold_without_overlap"
    else:
        outcome = "missed_overlap" if actual is not None else "kept_playing"
    return {**row, "overlap_ms": int(overlap.sum()) * 10, "first_overlap_ms": actual * 10 if actual is not None else None,
            "hold_ms": timing, "hold_sustained_ms": decision["sustained_ms"] if decision else None, "outcome": outcome,
            "ms_from_reference_onset": (timing - row["reference_speech_onset_ms"]
                                        if timing is not None and row["reference_speech_onset_ms"] is not None else None),
            "ms_from_first_overlap": timing - actual * 10 if timing is not None and actual is not None else None}


def run(out):
    out.mkdir(parents=True, exist_ok=False)
    node = shutil.which("node")
    require(node, "The acoustic panel requires the local Node runtime")
    release = json.loads((ROOT / "docs/evidence/overlap-study/receiver-build.json").read_bytes())
    detector_paths = ("web/app/call/interruption.ts", "web/public/playout-observer.js")
    fingerprints = {p: digest((ROOT / p).read_bytes().replace(b"\r\n", b"\n")) for p in detector_paths}
    require(all(any(r["path"] == p and r["sha256_lf"] == h for r in release["files"]) for p, h in fingerprints.items()),
            "Production signal code differs from the frozen receiver build")
    require(digest(ARCHIVE.read_bytes()) == ARCHIVE_HASH, "Unexpected retained voice archive")
    noise = NoiseSource.musan(ROOT / "battery/audio/assets" / MUSAN_NAME)
    rows, sources = [], []
    with ZipFile(ARCHIVE) as archive, TemporaryDirectory() as temp:
        checks = {(r.get("check"), r.get("condition")): r for r in map(json.loads, archive.read("checks.jsonl").splitlines())}
        remote_wav = archive.read(FAR_ASSET)
        remote_original = PCM.from_wav(remote_wav)
        remote = resample(remote_original, RATE)
        far = remote.array()
        anchors = schedule_anchors(activity(far, .004))
        folder = Path(temp)
        (folder / "far.pcm").write_bytes(remote.data)
        cmd = [node, str(ROOT / "tools/observe_acoustic_panel.mjs"), str(folder)]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf8") as observer:
            try:
                for index, key in enumerate(SOURCES):
                    source, noise_only, waves, source_info = load_source(archive, checks, key, noise)
                    sources.append(source_info)
                    for condition in Condition:
                        for schedule in SCHEDULES:
                            slot = anchors[index][1 if schedule == "natural_pause" else 0]
                            near, overlap, info = make_trial(schedule, slot, source, noise_only, condition, waves, remote_original, far)
                            trial = f"{key}/{condition.value}/{schedule}"
                            (folder / "near.pcm").write_bytes(near.tobytes())
                            observer.stdin.write(json.dumps({"trial": trial, "samples": len(near)}) + "\n")
                            observer.stdin.flush()
                            answer = json.loads(observer.stdout.readline())
                            require(answer["trial"] == trial, "Receiver result belongs to a different trial")
                            rows.append(assess({"trial": trial, "source": key, "condition": condition.value,
                                                "schedule": schedule, **info}, overlap, answer["hold"]))
            finally:
                observer.stdin.close()
            require(observer.wait(timeout=15) == 0, "Local worklet driver failed")
    (out / "rows.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows),
                                    encoding="utf8", newline="\n")
    groups = defaultdict(list)
    for r in rows:
        groups[r["condition"], r["schedule"]].append(r)
    stats = []
    for (condition, schedule), group in groups.items():
        hits = [r["ms_from_first_overlap"] for r in group if r["outcome"] == "hold_with_overlap"]
        stats.append({"condition": condition, "schedule": schedule, "trials": len(group),
                      "actual_overlap": sum(r["overlap_ms"] > 0 for r in group), "supported_holds": len(hits),
                      "misses": sum(r["outcome"] == "missed_overlap" for r in group),
                      "unsupported_holds": sum(r["outcome"] == "hold_without_overlap" for r in group),
                      "distinct_near_streams": len({r["near_stream_pcm48_sha256"] for r in group}),
                      "median_ms_from_first_overlap": median(hits) if hits else None,
                      "range_ms_from_first_overlap": [min(hits), max(hits)] if hits else None})
    write_json(out / "summary.json", stats)
    write_json(out / "manifest.json", {"schema": 1, "scope": "offline receiver signal-stage characterization",
        "selection": "All six named caller-factor clips plus the first English and first romanized Hindi affirmative by archive index. The two development utterances are excluded.",
        "sources": sources, "source_count": len(sources), "trial_count": len(rows), "archive": ARCHIVE.relative_to(ROOT).as_posix(),
        "archive_sha256": ARCHIVE_HASH, "remote_archive_member": FAR_ASSET, "remote_wav_sha256": digest(remote_wav),
        "remote_pcm48_sha256": remote.digest, "receiver_build": release["staging_next_build"], "source_sha256_lf": fingerprints,
        "drivers_sha256_lf": {p: digest((ROOT / p).read_bytes().replace(b"\r\n", b"\n"))
                               for p in ("tools/receiver_acoustic_panel.py", "tools/observe_acoustic_panel.mjs",
                                         "battery/audio/conditions.py", "battery/audio/pcm.py")},
        "signal_clock": "48000 Hz, consecutive 128-sample output quanta; 10 ms RMS reference windows. The receiver stays armed even in the post-speech control.",
        "speech_reference": "Condition-matched clean or noise-free codec caller waveform; speech RMS >= .012 and far RMS >= .004. Reference onset requires three consecutive caller windows.",
        "schedules": {"voiced": "Eight evenly ranked eligible starts in the remote recording, each followed by at least 150 ms of active remote audio.",
                      "natural_pause": "Cycle through midpoints of interior remote quiet runs of at least 80 ms. A call can overlap later when remote speech resumes.",
                      "just_after": "First active caller window is 20 ms after the last active remote window.",
                      "no_caller": "Same placement as voiced; retain the matched pre-codec noise residual or digital silence, then apply the original codec setting.",
                      "echo_only": "Remote audio at +.35 gain and 73 ms delay plus matched pre-codec background, with the original codec setting; there is no caller."},
        "source_schedule_ms": {key: {"voiced": a * 10, "natural_pause": b * 10} for key, (a, b) in zip(SOURCES, anchors, strict=True)},
        "hold_support": "Report a supported hold when the 120 ms evidence window includes measured caller/remote overlap. Include every miss and unsupported hold.",
        "command": "python -m tools.receiver_acoustic_panel --out .work/acoustic-panel-repeat",
        "rows_sha256": digest((out / "rows.jsonl").read_bytes()), "summary_sha256": digest((out / "summary.json").read_bytes())})
    print(f"{len(sources)} archived utterances, {len(rows)} derived trials. Results in {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, required=True, help="A fresh local output directory")
    run(ap.parse_args().out)
