"""Score an opt-in echo-residual speech candidate without changing the released receiver."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np

from tools import receiver_acoustic_panel as panel
from tools import receiver_candidate_panel as raw
from tools.receiver_echo_residual import EchoResidualSpeech
from battery.audio.conditions import Condition, MUSAN_NAME, NoiseSource
from battery.audio.pcm import PCM, resample


ROOT = panel.ROOT
PROTOCOL = ROOT / "docs/evidence/overlap-study/acoustic-candidate/residual-protocol.json"


def changed_echo(source, residual, condition, timing, remote, far, near, extra_speech):
    # For the mixed-speech control the caller/noise is already conditioned. Add only the separately
    # filtered delayed loudspeaker here. The echo-only control conditions its matched background too.
    path_condition = Condition.CODEC if condition in (Condition.CODEC, Condition.NOISE_CODEC) else Condition.CLEAN
    noise = PCM(bytes(len(source.data)), source.rate) if extra_speech else residual
    echo = raw.two_path_echo(source, noise, path_condition if extra_speech else condition, timing["scheduled_source_ms"], remote)
    count = ((max(len(echo), len(far)) + panel.RATE // 4 + panel.WINDOW - 1) // panel.WINDOW) * panel.WINDOW
    count = max(count, len(near))
    stream = panel.padded(echo, count)
    if extra_speech:
        stream = PCM.from_samples(stream.astype(np.int32) + panel.padded(near, count).astype(np.int32), panel.RATE).array()
    active = panel.first(panel.activity(stream, .012))
    timing.update(near_stream_pcm48_sha256=panel.digest(stream.tobytes()), stream_samples=count,
                  near_mix_first_active_ms=active * 10 if active is not None else None)
    return stream


def run(out, split, first_dev, lock=None):
    dev = split == "development"
    panel.require(dev == (lock is None), "Provide the residual development manifest for the reserved comparison")
    first_bytes = (first_dev / "manifest.json").read_bytes()
    previous = json.loads(first_bytes)
    panel.require(previous["split"] == "development" and previous["selected"] == "posterior", "Original selection changed")
    panel.require(panel.digest(panel.ARCHIVE.read_bytes()) == panel.ARCHIVE_HASH, "Unexpected archive")
    identity = {p: panel.digest((ROOT / p).read_bytes().replace(b"\r\n", b"\n")) for p in
                ("tools/receiver_residual_panel.py", "tools/receiver_echo_residual.py", "tools/observe_receiver_candidate.mjs",
                 "tools/receiver_candidate_panel.py", "tools/receiver_acoustic_panel.py", "web/app/call/interruption.ts",
                 "web/public/playout-observer.js")}
    identity["residual_protocol"] = panel.digest(PROTOCOL.read_bytes().replace(b"\r\n", b"\n"))
    shared_paths = set(identity) & set(previous["identity_sha256_lf"])
    panel.require(all(identity[p] == previous["identity_sha256_lf"][p] for p in shared_paths), "Shared implementation changed")
    first_rows = {r["trial"]: r for r in map(json.loads, (first_dev / "rows.jsonl").read_bytes().splitlines())}
    lock_sha = None
    if lock:
        locked_bytes = (lock / "manifest.json").read_bytes()
        locked = json.loads(locked_bytes)
        panel.require(locked["split"] == "development" and locked["identity_sha256_lf"] == identity, "Residual lock mismatch")
        lock_sha = panel.digest(locked_bytes)
    keys = panel.SOURCES if dev else raw.RESERVED
    noises = [NoiseSource.musan(ROOT / "battery/audio/assets" / MUSAN_NAME)] if dev else [raw.new_noise("fan"), raw.new_noise("taps")]
    out.mkdir(parents=True, exist_ok=False)
    rows, source_info = [], []
    node = shutil.which("node")
    panel.require(node, "Local Node is required")
    with ZipFile(panel.ARCHIVE) as archive, TemporaryDirectory() as temp:
        checks = {(r.get("check"), r.get("condition")): r for r in map(json.loads, archive.read("checks.jsonl").splitlines())}
        remote_name, remote_bytes = raw.remote_recording(archive, dev)
        remote = PCM.from_wav(remote_bytes)
        far = resample(remote, panel.RATE).array()
        anchors = panel.schedule_anchors(panel.activity(far, .004))
        model = EchoResidualSpeech(far)
        panel.require(model.model_hash == previous["identity_sha256_lf"]["model"], "Local VAD weights changed")
        folder = Path(temp)
        (folder / "far.pcm").write_bytes(far.tobytes())
        cmd = [node, str(ROOT / "tools/observe_receiver_candidate.mjs"), str(folder)]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf8") as worker:
            try:
                for index, key in enumerate(keys):
                    if dev:
                        source, residual, waves, info = panel.load_source(archive, checks, key, noises[0])
                        slot = index
                    else:
                        source, residual, waves, info = raw.reserved_source(archive, checks, key, noises[index % 2])
                        slot = (0, 2, 3, 4, 6, 7)[index]
                    source_info.append(info)
                    for condition in Condition:
                        for schedule in (panel.SCHEDULES if dev else (*panel.SCHEDULES, "speech_plus_echo")):
                            ordinary = "voiced" if schedule == "speech_plus_echo" else schedule
                            anchor = anchors[slot][1 if ordinary == "natural_pause" else 0]
                            near, shared, timing = panel.make_trial(ordinary, anchor, source, residual, condition, waves, remote, far)
                            if not dev and schedule in ("echo_only", "speech_plus_echo"):
                                near = changed_echo(source, residual, condition, timing, remote, far, near, schedule == "speech_plus_echo")
                                shared = np.pad(shared, (0, len(near) // panel.WINDOW - len(shared)))
                            trial = f"{key}/{condition.value}/{schedule}"
                            digest = timing["near_stream_pcm48_sha256"]
                            scores = model.scores(near, digest)
                            (folder / "near.pcm").write_bytes(near.tobytes())
                            (folder / "scores.f32").write_bytes(scores.tobytes())
                            worker.stdin.write(json.dumps({"trial": trial, "samples": len(near), "variants": ["posterior"]}) + "\n")
                            worker.stdin.flush()
                            result = json.loads(worker.stdout.readline())
                            panel.require(result["trial"] == trial, "Observation order changed")
                            row = {"trial": trial, "source": key, "condition": condition.value, "schedule": schedule,
                                   **timing, "overlap_ms": int(shared.sum()) * 10, "scores_sha256": panel.digest(scores.tobytes()),
                                   **model.details[digest]}
                            for key_out, result_key in (("release", "release"), ("residual", "posterior")):
                                score = panel.assess(timing, shared, result[result_key])
                                row[key_out] = {k: score[k] for k in ("outcome", "hold_ms", "ms_from_first_overlap", "ms_from_reference_onset")}
                            if dev:
                                old = first_rows[trial]
                                panel.require(row["release"] == old["release"] and digest == old["near_stream_pcm48_sha256"],
                                              "Original trial changed")
                            rows.append(row)
            finally:
                worker.stdin.close()
            panel.require(worker.wait(timeout=15) == 0, "Receiver observer failed")
    results = {v: raw.totals(rows, v) for v in ("release", "residual")}
    path = out / "rows.jsonl"
    path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows), encoding="utf8", newline="\n")
    panel.write_json(out / "manifest.json", {"split": split, "results": results, "source_count":len(keys),
        "sources":source_info, "identity_sha256_lf":identity, "model_sha256":model.model_hash,
        "first_development_manifest_sha256":panel.digest(first_bytes), "development_lock_sha256":lock_sha,
        "remote_member":remote_name, "remote_wav_sha256":panel.digest(remote_bytes), "rows_sha256":panel.digest(path.read_bytes()),
        "archive_sha256":panel.ARCHIVE_HASH, "provider_dispatches":0, "native_browser_calls":0})
    print(json.dumps({"split":split, "results":results}))


if __name__ == "__main__":
    os.environ.setdefault("LOGURU_LEVEL", "ERROR")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--split", choices=("development", "reserved"), required=True)
    ap.add_argument("--first-development", type=Path, required=True)
    ap.add_argument("--development", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    run(args.out, args.split, args.first_development, args.development)
