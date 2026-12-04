"""A turn-scoped experimental double-talk decision from the frozen residual and release proposals."""
import argparse
from collections import deque
import json
import os
from pathlib import Path
from zipfile import ZipFile

import numpy as np

from battery.audio.conditions import Condition, MUSAN_NAME, NoiseSource
from battery.audio.pcm import PCM, resample
from tools import receiver_acoustic_panel as panel
from tools import receiver_candidate_panel as raw
from tools import receiver_residual_panel as residual
from tools.receiver_echo_residual import EchoResidualSpeech, decimate


class MeasureVadInput:
    def __init__(self, model):
        self.model = model
        self.energy = []

    def reset_states(self):
        self.energy.clear()
        self.model.reset_states()

    def __call__(self, frame, rate):
        self.energy.append(float(frame @ frame))
        return self.model(frame, rate)


def detect_coupling(raw_energy, residual_energy):
    # A fitted past echo path must accurately predict three independently observed active blocks.
    recent = deque(maxlen=8)
    for index, (before, after) in enumerate(zip(raw_energy, residual_energy, strict=True)):
        recent.append(before >= 512 * .004**2 and after <= .5 * before)
        if sum(recent) >= 3:
            return (index + 1) * 32
    return None


def coupled_decision(row, since, scores):
    independent = row["residual"]["hold_ms"]
    released = row["release"]["hold_ms"]
    if independent is not None and (since is None or independent < since):
        return independent, "unestablished_echo_path"
    if since is not None and released is not None and released >= since:
        index = released // 32 - 1
        if index >= 1 and min(scores[index - 1:index + 1]) >= .70:
            return released, "established_echo_path_and_release_agree"
    return None, None


def run(out, source_dir, lock):
    source_manifest_bytes = (source_dir / "manifest.json").read_bytes()
    source_manifest = json.loads(source_manifest_bytes)
    dev = source_manifest["split"] == "development"
    panel.require(dev == (lock is None), "A reserved pass needs its coupled development lock")
    identity = {p: panel.digest((panel.ROOT / p).read_bytes().replace(b"\r\n", b"\n")) for p in
                ("tools/receiver_coupled_panel.py", "tools/receiver_echo_residual.py", "tools/receiver_residual_panel.py",
                 "tools/receiver_candidate_panel.py", "tools/receiver_acoustic_panel.py",
                 "docs/evidence/overlap-study/acoustic-candidate/coupled-protocol.json")}
    panel.require(all(identity[p] == source_manifest["identity_sha256_lf"][p]
                      for p in set(identity) & set(source_manifest["identity_sha256_lf"])), "Residual implementation changed")
    lock_hash = None
    if lock:
        data = (lock / "manifest.json").read_bytes()
        panel.require(json.loads(data)["identity_sha256_lf"] == identity, "Coupled development lock mismatch")
        lock_hash = panel.digest(data)
    row_bytes = (source_dir / "rows.jsonl").read_bytes()
    panel.require(panel.digest(row_bytes) == source_manifest["rows_sha256"], "Residual evidence digest changed")
    original = {r["trial"]: r for r in map(json.loads, row_bytes.splitlines())}
    out.mkdir(parents=True, exist_ok=False)
    keys = panel.SOURCES if dev else raw.RESERVED
    noises = [NoiseSource.musan(panel.ROOT / "battery/audio/assets" / MUSAN_NAME)] if dev else [raw.new_noise("fan"), raw.new_noise("taps")]
    observations = []
    with ZipFile(panel.ARCHIVE) as archive:
        checks = {(r.get("check"), r.get("condition")): r for r in map(json.loads, archive.read("checks.jsonl").splitlines())}
        remote_name, remote_bytes = raw.remote_recording(archive, dev)
        panel.require(remote_name == source_manifest["remote_member"] and
                      panel.digest(remote_bytes) == source_manifest["remote_wav_sha256"], "Remote recording changed")
        remote = PCM.from_wav(remote_bytes)
        far = resample(remote, panel.RATE).array()
        anchors = panel.schedule_anchors(panel.activity(far, .004))
        vad = EchoResidualSpeech(far)
        capture = MeasureVadInput(vad.model)
        vad.model = capture
        panel.require(vad.model_hash == source_manifest["model_sha256"], "Local VAD weights changed")
        coupling = {}
        for i, key in enumerate(keys):
            if dev:
                source, noise, waves, _ = panel.load_source(archive, checks, key, noises[0])
                slot = i
            else:
                source, noise, waves, _ = raw.reserved_source(archive, checks, key, noises[i % 2])
                slot = (0, 2, 3, 4, 6, 7)[i]
            for cond in Condition:
                for schedule in panel.SCHEDULES if dev else (*panel.SCHEDULES, "speech_plus_echo"):
                    trial = f"{key}/{cond.value}/{schedule}"
                    row = original[trial]
                    base = "voiced" if schedule == "speech_plus_echo" else schedule
                    near, shared, timing = panel.make_trial(base, anchors[slot][base == "natural_pause"], source, noise, cond, waves, remote, far)
                    if not dev and schedule in ("speech_plus_echo", "echo_only"):
                        near = residual.changed_echo(source, noise, cond, timing, remote, far, near, schedule == "speech_plus_echo")
                    digest = panel.digest(near.tobytes())
                    panel.require(digest == row["near_stream_pcm48_sha256"], "Paired microphone samples changed")
                    scores = vad.scores(near, digest)
                    panel.require(panel.digest(scores.tobytes()) == row["scores_sha256"], "Paired residual probabilities changed")
                    if digest not in coupling:
                        converted = decimate(near, vad.kernel)[:len(scores) * 512].reshape(-1, 512)
                        energy = np.einsum("ij,ij->i", converted, converted)
                        coupling[digest] = detect_coupling(energy, capture.energy)
                    since = coupling[digest]
                    decision, reason = coupled_decision(row, since, scores)
                    score = panel.assess(timing, shared, {"detected_clock_ms":decision, "sustained_ms":None} if decision is not None else None)
                    observations.append({"trial":trial, "source":key, "condition":cond.value, "schedule":schedule,
                        "near_stream_pcm48_sha256":digest, "echo_coupled_since_ms":since, "overlap_ms":int(shared.sum())*10,
                        "release":row["release"], "residual":row["residual"], "basis":reason,
                        "coupled":{k:score[k] for k in ("outcome", "hold_ms", "ms_from_first_overlap", "ms_from_reference_onset")}})
    panel.require(len(observations) == len(original), "Incomplete paired results")
    results = {v:raw.totals(observations,v) for v in ("release","residual","coupled")}
    path=out/"rows.jsonl"
    path.write_text("".join(json.dumps(r,separators=(",",":"))+"\n" for r in observations),encoding="utf8",newline="\n")
    panel.write_json(out/"manifest.json",{"split":source_manifest["split"],"results":results,"trial_count":len(observations),
        "identity_sha256_lf":identity,"residual_manifest_sha256":panel.digest(source_manifest_bytes),
        "development_manifest_sha256":lock_hash,"rows_sha256":panel.digest(path.read_bytes()),"native_browser_calls":0,
        "provider_dispatches":0})
    print(json.dumps({"split":source_manifest["split"],"results":results}))


if __name__ == "__main__":
    os.environ.setdefault("LOGURU_LEVEL","ERROR")
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--residual",type=Path,required=True)
    ap.add_argument("--development",type=Path)
    ap.add_argument("--out",type=Path,required=True,help="Fresh output directory")
    args=ap.parse_args()
    run(args.out,args.residual,args.development)
