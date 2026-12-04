"""Opt-in offline comparison of the released receiver with causal, locally scored speech VAD candidates."""
import argparse
from importlib import metadata, resources
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np

from battery.audio.conditions import Condition, MUSAN_NAME, NoiseSource, apply_condition
from battery.audio.pcm import PCM, resample, telephone_codec
from tools import receiver_acoustic_panel as panel


ROOT = panel.ROOT
RESERVED = ("affirmative-02", "affirmative-04", "affirmative-06", "affirmative-10", "affirmative-12", "affirmative-17")
VARIANTS = ("posterior", "agreement")
PROTOCOL = ROOT / "docs/evidence/overlap-study/acoustic-candidate/protocol.json"


def remote_recording(archive, development):
    if development:
        return panel.FAR_ASSET, archive.read(panel.FAR_ASSET)
    erratum = json.loads((PROTOCOL.parent / "input-erratum.json").read_bytes())
    name = erratum["replacement"]
    data = (ROOT / name).read_bytes()
    panel.require(panel.digest(data) == erratum["replacement_sha256"], "Reserved downlink digest changed")
    return name, data


class LocalSpeechProbability:
    def __init__(self):
        from pipecat.audio.vad.silero import SileroOnnxModel

        resource = resources.files("pipecat.audio.vad.data").joinpath("silero_vad.onnx")
        with resources.as_file(resource) as path:
            model_bytes = path.read_bytes()
            self.model_hash = panel.digest(model_bytes)
            self.model_bytes = len(model_bytes)
            self.model = SileroOnnxModel(str(path), force_onnx_cpu=True)
        panel.require(self.model.session.get_providers() == ["CPUExecutionProvider"], "Expected the local CPU model")
        # Causal low-pass at 7.2 kHz before 3:1 decimation. The 31-sample group delay is retained.
        t = np.arange(-31, 32, dtype=float)
        kernel = .3 * np.sinc(.3 * t) * np.blackman(len(t))
        self.kernel = kernel / kernel.sum()
        self.cache = {}

    def scores(self, near, digest):
        if digest not in self.cache:
            filtered = np.convolve(near.astype(np.float32) / 32768, self.kernel, mode="full")[:len(near)]
            samples = filtered[2::3].astype(np.float32)
            self.model.reset_states()
            frames = samples[:len(samples) // 512 * 512].reshape(-1, 512)
            self.cache[digest] = np.asarray([float(self.model(frame, 16000)[0, 0]) for frame in frames], dtype="<f4")
        return self.cache[digest]


def new_noise(flavor):
    rate = 16000
    seed = 77123 if flavor == "fan" else 88129
    rng = np.random.Generator(np.random.PCG64(seed))
    raw = rng.standard_normal(12 * rate)
    time = np.arange(len(raw)) / rate
    band = np.convolve(raw, np.ones(9) / 9, mode="same") - np.convolve(raw, np.ones(67) / 67, mode="same")
    if flavor == "fan":
        noise = (.55 + .3 * np.sin(2 * np.pi * .83 * time)) * band
        noise += .15 * np.sin(2 * np.pi * 118 * time) + .06 * np.sin(2 * np.pi * 236 * time)
    else:
        noise = .3 * band
        for start in np.arange(.33, 11.8, .71):
            at = round(start * rate)
            t = np.arange(round(.046 * rate)) / rate
            noise[at:at + len(t)] += .8 * np.exp(-78 * t) * np.cos(2 * np.pi * (610 + 53 * start) * t)
    pcm = PCM.from_samples(23000 * noise / np.max(np.abs(noise)), rate)
    return NoiseSource("constructed-" + flavor, "deterministic_synthetic_noise", panel.digest(pcm.wav()), pcm)


def reserved_source(archive, checks, key, noise):
    entry = checks[key, "clean"]
    saved = entry["caller_speech"]
    with ZipFile(BytesIO(archive.read("cache/" + saved["key"] + ".zip"))) as nested:
        original = nested.read("original.wav")
    panel.require(panel.digest(original) == saved["wav_sha256"], "Unexpected reserved source")
    source = PCM.from_wav(original)
    waves, digests = {}, {}
    for condition in Condition:
        item = apply_condition(source, condition, noise_source=noise, seed=42017)
        pcm16 = resample(item.pcm, 16000)
        if condition in (Condition.CLEAN, Condition.CODEC):
            recorded = checks[key, condition.value]
            panel.require(PCM.from_wav(archive.read(recorded["wav"])).digest == pcm16.digest,
                          "Reserved clean/codec signal differs from its archived samples")
        waves[condition] = resample(pcm16, panel.RATE)
        digests[condition.value] = waves[condition].digest
        if condition is Condition.NOISE:
            details = item.evidence["noise"]
            clean = PCM.from_samples(source.array() * details["common_gain"], source.rate)
            residual = PCM.from_samples(item.pcm.array().astype(np.int32) - clean.array().astype(np.int32), source.rate)
    return source, residual, waves, {"source": key, "text": entry["expected_text"], "original_wav_sha256": saved["wav_sha256"],
        "synthesis": saved["request"], "receiver_pcm48_sha256": digests, "noise": details}


def two_path_echo(source, noise_only, condition, start_ms, remote):
    dry = resample(remote, source.rate).array().astype(float)
    smooth = np.convolve(dry, [.42, .33, .17, .08], mode="full")[:len(dry)]
    early, late = [round(source.rate * t) for t in (.103, .151)]
    start = round(source.rate * start_ms / 1000)
    n = max(late + len(dry), start + noise_only.samples)
    mixed = np.zeros(n, dtype=float)
    mixed[early:early + len(dry)] += .27 * smooth
    mixed[late:late + len(dry)] -= .14 * smooth
    if condition in (Condition.NOISE, Condition.NOISE_CODEC):
        mixed[start:start + noise_only.samples] += noise_only.array()
    sample = PCM.from_samples(mixed, source.rate)
    if condition in (Condition.CODEC, Condition.NOISE_CODEC):
        sample = telephone_codec(sample)
    return resample(resample(sample, 16000), panel.RATE).array()


def totals(rows, variant):
    decisions = [row[variant] for row in rows]
    correct = [r["ms_from_first_overlap"] for r in decisions if r["outcome"] == "hold_with_overlap"]
    return {"trials": len(rows), "supported": len(correct),
            "missed": sum(r["outcome"] == "missed_overlap" for r in decisions),
            "unsupported": sum(r["outcome"] == "hold_without_overlap" for r in decisions),
            "median_ms_from_first_overlap": median(correct) if correct else None}


def choose(scores):
    release = scores["release"]
    improved = [v for v in VARIANTS if scores[v]["supported"] >= release["supported"]
                and scores[v]["unsupported"] <= release["unsupported"]
                and (scores[v]["supported"], scores[v]["unsupported"]) != (release["supported"], release["unsupported"])]
    if improved:
        return min(improved, key=lambda v: (scores[v]["unsupported"], -scores[v]["supported"], VARIANTS.index(v)))
    return min(VARIANTS, key=lambda v: (scores[v]["missed"] + scores[v]["unsupported"],
                                        scores[v]["unsupported"], VARIANTS.index(v)))


def run(out, split, development=None):
    development_run = split == "development"
    panel.require(development_run == (development is None), "Reserved evaluation requires its locked development directory")
    node = shutil.which("node")
    panel.require(node, "Local Node is required")
    os.environ.setdefault("LOGURU_LEVEL", "ERROR")
    model = LocalSpeechProbability()
    identity = {"protocol": panel.digest(PROTOCOL.read_bytes().replace(b"\r\n", b"\n")), "model": model.model_hash,
                **{p: panel.digest((ROOT / p).read_bytes().replace(b"\r\n", b"\n")) for p in
                   ("tools/receiver_candidate_panel.py", "tools/observe_receiver_candidate.mjs",
                    "tools/receiver_acoustic_panel.py", "web/app/call/interruption.ts", "web/public/playout-observer.js")}}
    original = ROOT / "docs/evidence/overlap-study/acoustic-panel"
    prior = {r["trial"]: r for r in map(json.loads, (original / "rows.jsonl").read_bytes().splitlines())}
    base = json.loads((original / "manifest.json").read_bytes())
    panel.require(panel.digest((original / "rows.jsonl").read_bytes()) == base["rows_sha256"] and
                  all(identity[p] == h for p, h in base["source_sha256_lf"].items()), "Original receiver or evidence mismatch")
    panel.require(panel.digest(panel.ARCHIVE.read_bytes()) == panel.ARCHIVE_HASH, "Unexpected archive")
    variants = list(VARIANTS)
    locked_digest = None
    if not development_run:
        manifest_path = development / "manifest.json"
        dev = json.loads(manifest_path.read_bytes())
        panel.require(dev["identity_sha256_lf"] == identity and dev["split"] == "development", "Development lock mismatch")
        variants = [dev["selected"]]
        locked_digest = panel.digest(manifest_path.read_bytes())
    out.mkdir(parents=True, exist_ok=False)
    keys = panel.SOURCES if development_run else RESERVED
    records, sources = [], []
    real_noise = NoiseSource.musan(ROOT / "battery/audio/assets" / MUSAN_NAME) if development_run else None
    constructed = {} if development_run else {name: new_noise(name) for name in ("fan", "taps")}
    with ZipFile(panel.ARCHIVE) as archive, TemporaryDirectory() as tmp:
        checks = {(r.get("check"), r.get("condition")): r for r in map(json.loads, archive.read("checks.jsonl").splitlines())}
        remote_name, remote_wav = remote_recording(archive, development_run)
        remote = PCM.from_wav(remote_wav)
        far = resample(remote, panel.RATE).array()
        anchors = panel.schedule_anchors(panel.activity(far, .004))
        folder = Path(tmp)
        (folder / "far.pcm").write_bytes(far.tobytes())
        cmd = [node, str(ROOT / "tools/observe_receiver_candidate.mjs"), str(folder)]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf8") as worker:
            try:
                for i, key in enumerate(keys):
                    if development_run:
                        source, residual, waves, info = panel.load_source(archive, checks, key, real_noise)
                        slot_idx = i
                    else:
                        source, residual, waves, info = reserved_source(archive, checks, key, constructed[("fan", "taps")[i % 2]])
                        slot_idx = [0, 2, 3, 4, 6, 7][i]
                    sources.append(info)
                    for condition in Condition:
                        for schedule in panel.SCHEDULES:
                            anchor = anchors[slot_idx][1 if schedule == "natural_pause" else 0]
                            near, shared, timing = panel.make_trial(schedule, anchor, source, residual, condition, waves, remote, far)
                            if not development_run and schedule == "echo_only":
                                echo = two_path_echo(source, residual, condition, timing["scheduled_source_ms"], remote)
                                n = ((max(len(echo), len(far)) + panel.RATE // 4 + panel.WINDOW - 1) // panel.WINDOW) * panel.WINDOW
                                near = panel.padded(echo, n)
                                shared = np.zeros(n // panel.WINDOW, dtype=bool)
                                level_start = panel.first(panel.activity(near, .012))
                                timing.update(near_stream_pcm48_sha256=panel.digest(near.tobytes()), stream_samples=n,
                                              near_mix_first_active_ms=level_start * 10 if level_start is not None else None)
                            trial = f"{key}/{condition.value}/{schedule}"
                            digest = timing["near_stream_pcm48_sha256"]
                            scores = model.scores(near, digest)
                            (folder / "near.pcm").write_bytes(near.tobytes())
                            (folder / "scores.f32").write_bytes(scores.tobytes())
                            worker.stdin.write(json.dumps({"trial": trial, "samples": len(near), "variants": variants}) + "\n")
                            worker.stdin.flush()
                            result = json.loads(worker.stdout.readline())
                            panel.require(result["trial"] == trial, "Observation order changed")
                            row = {"trial": trial, "source": key, "condition": condition.value, "schedule": schedule, **timing,
                                   "overlap_ms": int(shared.sum()) * 10, "scores_sha256": panel.digest(scores.tobytes())}
                            for name in ("release", *variants):
                                decision = result[name]
                                score = panel.assess(timing, shared, decision)
                                row[name] = {k: score[k] for k in ("outcome", "hold_ms", "ms_from_first_overlap", "ms_from_reference_onset")}
                                if decision and name != "release":
                                    row[name].update({k: decision[k] for k in ("basis", "current_probability", "previous_probability")})
                            if development_run:
                                check = prior[trial]
                                panel.require(check["near_stream_pcm48_sha256"] == digest and
                                              all(row["release"][k] == check[k] for k in row["release"]), "Original panel did not reproduce")
                            records.append(row)
            finally:
                worker.stdin.close()
            panel.require(worker.wait(timeout=15) == 0, "Local signal observer failed")
    rows_path = out / "rows.jsonl"
    rows_path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records), encoding="utf8", newline="\n")
    scores = {v: totals(records, v) for v in ("release", *variants)}
    selected = choose(scores) if development_run else variants[0]
    panel.write_json(out / "manifest.json", {"split": split, "selected": selected, "source_count": len(sources), "sources": sources,
        "results": scores, "identity_sha256_lf": identity, "causal_probabilities": "CPU Silero, consecutive 512-sample frames at 16 kHz, reset for every distinct input stream. A frame is available only at its end.",
        "pipecat_version": metadata.version("pipecat-ai"), "onnxruntime_version": metadata.version("onnxruntime"),
        "execution_provider": model.model.session.get_providers(), "model_bytes": model.model_bytes,
        "archive_sha256": panel.ARCHIVE_HASH, "remote_member": remote_name, "remote_wav_sha256": panel.digest(remote_wav),
        "development_manifest_sha256": locked_digest, "original_panel_rows_sha256": base["rows_sha256"],
        "rows_sha256": panel.digest(rows_path.read_bytes()), "native_browser_calls": 0, "provider_dispatches": 0})
    print(json.dumps({"split": split, "selected": selected, "results": scores}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("development", "reserved"), required=True)
    parser.add_argument("--development", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="Fresh local output directory")
    args = parser.parse_args()
    run(args.out, args.split, args.development)
