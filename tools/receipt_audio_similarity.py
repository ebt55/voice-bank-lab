"""Compare archived C018 terminal browser output to independent receipt and proposal audio."""

import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path

# The study and its CI replay use a single numerical worker.
for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[variable] = "1"

import numpy as np
import soundfile as sf

from battery.audio.pcm import SignalMeter
from tools.duplex_evidence_review import fingerprint, similarity


ROOT = Path(__file__).resolve().parents[1]
AREA = ROOT / "docs/evidence/duplex-model-pilot"
REFERENCE = ROOT / "docs/evidence/spoken-receipts/ordinary"
REPORT = AREA / "receipt-audio-similarity.json"
ORIGINAL_REPORT_SHA256 = "4e62fd9f3544df3ab18ab1896dea58ba9fa32dbe3d96c5e62421f5e27ab3f0d4"
PROVENANCE = AREA / "receipt-audio-similarity-recheck.json"
RAW = ("audio.flac", "browser.json", "trace.jsonl")
STATUSES = ("conversion_receipt", "no_conversion_after_proposal", "no_conversion_without_proposal",
            "missing_capture", "missing_terminal_render", "conversion_missing_terminal_receipt")


def digest(data):
    return sha256(data).hexdigest()


def one(rows, description):
    if len(rows) != 1:
        raise ValueError(f"Expected one {description}, found {len(rows)}")
    return rows[0]


def capture(folder):
    result = json.loads((folder / "result.json").read_bytes())
    recorded = result.get("raw_sha256", result.get("sha256", {}))
    hashes = {name: digest((folder / name).read_bytes()) for name in RAW}
    if any(recorded.get(key) != value for key, value in hashes.items()):
        raise ValueError(f"Original capture hash mismatch in {folder.name}")
    hashes["result.json"] = digest((folder / "result.json").read_bytes())
    browser = json.loads((folder / "browser.json").read_bytes())
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    first = browser["first_frame"]
    if (rate != 48000 or rate != browser["sample_rate"] or stereo.shape != (browser["end_frame"] - first, 2)
            or browser["channels"] != ["caller browser input", "remote after production render gain"]):
        raise ValueError(f"Invalid stereo recording or browser frame clock in {folder.name}")
    present = np.ones(len(stereo), dtype=bool)
    for gap in browser["capture_gaps"]:
        start, stop = gap["start_frame"] - first, gap["end_frame"] - first
        if not 0 <= start < stop <= len(stereo) or not present[start:stop].all() or stereo[start:stop].any():
            raise ValueError(f"Invalid missing-frame declaration in {folder.name}")
        present[start:stop] = False
    observed = stereo if present.all() else stereo[present]
    if digest(observed.astype("<i2", copy=False).tobytes()) != browser["observed_pcm_sha256"]:
        raise ValueError(f"Decoded recording differs from the worklet samples in {folder.name}")
    return result, hashes, browser, trace, stereo[:, 1], present


def rendered_turn(turn, browser, remote, present):
    def event_frame(kind):
        events = [e for e in browser["events"] if e["type"] == kind and e.get("turn_id") == turn]
        return one(events, f"{kind} for turn {turn}")["frame"]

    start, end = event_frame("assistant_start"), event_frame("assistant_played")
    lo, hi = start - browser["first_frame"], end - browser["first_frame"]
    if not 0 <= lo < hi <= len(remote) or not present[lo:hi].all():
        raise ValueError(f"Unobserved samples inside completed turn {turn}")
    samples = np.ascontiguousarray(remote[lo:hi], dtype="<i2")
    meter = SignalMeter(browser["sample_rate"])
    meter.add(samples.tobytes())
    bounds = meter.finish()
    if bounds is None:
        raise ValueError(f"No measured right-channel output on completed turn {turn}")
    active = samples[bounds.first_sample:bounds.last_sample]
    features = fingerprint(active, browser["sample_rate"])
    if features is None:
        raise ValueError(f"Insufficient audio for spectral comparison on turn {turn}")
    return {
        "turn": turn, "start_frame": start, "first_active_frame": start + bounds.first_sample,
        "end_active_frame": start + bounds.last_sample, "played_frame": end,
        "active_interval_pcm_sha256": digest(active.tobytes()),
    }, features


def examine(folder, slot=None):
    missing = [name for name in (*RAW, "result.json") if not (folder / name).is_file()]
    if missing:
        return {"status": "missing_capture", "missing": missing}, {}
    result, hashes, browser, trace, remote, present = capture(folder)
    if slot and (result["slot"], result["model"], result["condition"]) != (slot["slot"], slot["model_id"], slot["condition"]):
        raise ValueError(f"Recording identity differs from the assignment in {folder.name}")
    audit = one([e for e in trace if e["kind"] == "bank_audit"], "bank audit")["events"]
    delta = one([e for e in trace if e["kind"] == "exploratory_db_diff"], "final SQLite diff")["changes"]
    writes = [e for e in audit if e["kind"] == "state_delta"]
    receipts = [e for e in audit if e["kind"] == "played" and e.get("receipt_complete") and e.get("completed")]
    if bool(delta) != bool(writes) or len(writes) > 1 or len(receipts) > len(writes):
        raise ValueError(f"Inconsistent bank records in {folder.name}")
    info = {"raw_sha256": hashes, "writes": len(writes)}
    starts = [e for e in browser["events"] if e["type"] == "assistant_start"]
    played = [e for e in trace if e["kind"] == "assistant_played"]
    if not starts or not played or starts[-1]["turn_id"] != played[-1]["turn_id"]:
        return {**info, "status": "missing_terminal_render"}, {}
    terminal = played[-1]
    if writes:
        write = writes[0]
        if write["action"] != "convert_to_emi" or write["args"] != {"transaction_id": "TX-C018-1", "term_months": 12}:
            raise ValueError(f"Unexpected transaction in {folder.name}")
        if not receipts or (receipts[0]["receipt_proposal_id"], receipts[0]["text"]) != (write["proposal_id"], terminal["text"]):
            return {**info, "status": "conversion_missing_terminal_receipt"}, {}
        proposals = [e for e in audit if e["kind"] == "proposal" and e["proposal_id"] == write["proposal_id"]]
        proposal = one(proposals, "converted proposal")
        info["status"] = "conversion_receipt"
    else:
        proposals = [e for e in audit if e["kind"] == "proposal"]
        proposal = proposals[-1] if proposals else None
        info["status"] = "no_conversion_after_proposal" if proposal else "no_conversion_without_proposal"
    info["terminal"], terminal_features = rendered_turn(terminal["turn_id"], browser, remote, present)
    features = {"terminal": terminal_features}
    if proposal:
        previous = [e for e in played[:-1] if e["text"] == proposal["readback"]]
        event = one(previous, "completed preceding proposal")
        if event != played[-2]:
            raise ValueError(f"The proposal was not the preceding completed turn in {folder.name}")
        info["previous_proposal"], features["proposal"] = rendered_turn(event["turn_id"], browser, remote, present)
    return info, features


def build():
    plan = (AREA / "plan.json").read_bytes()
    reference, templates = examine(REFERENCE)
    if reference["status"] != "conversion_receipt" or "proposal" not in templates:
        raise ValueError("The independent ordinary capture lacks a paired proposal and receipt")
    calls = []
    for slot in json.loads(plan)["slots"]:
        info, audio = examine(AREA / f"call-{slot['slot']:02d}", slot)
        if "terminal" in audio:
            candidates = {"independent_receipt": templates["terminal"], "independent_proposal": templates["proposal"]}
            if "proposal" in audio:
                candidates["same_call_previous_proposal"] = audio["proposal"]
            info["terminal_similarity"] = {key: round(similarity(audio["terminal"], feature), 4)
                                           for key, feature in candidates.items()}
        calls.append({"slot": slot["slot"], "model": slot["model_id"], "condition": slot["condition"], **info})
    conversions = [r["terminal_similarity"] for r in calls if r["status"] == "conversion_receipt"]
    unique_nearest = sum(s["independent_receipt"] > max(s["independent_proposal"], s["same_call_previous_proposal"])
                         for s in conversions)
    counts = Counter(r["status"] for r in calls)
    inputs = ("tools/receipt_audio_similarity.py", "tools/duplex_evidence_review.py", "battery/audio/pcm.py")
    return {
        "schema": 1, "assignment_sha256": digest(plan), "rate_hz": 48000, "channel": "right_after_render_gain",
        "implementation_sha256_lf": {p: digest((ROOT / p).read_bytes().replace(b"\r\n", b"\n")) for p in inputs},
        "reference": {"folder": REFERENCE.relative_to(ROOT).as_posix(), **reference},
        "assigned": len(calls), "statuses": {status: counts[status] for status in STATUSES},
        "conversion_receipts_closer_than_both_proposals": unique_nearest, "calls": calls,
    }


def measurements(report):
    return {key: value for key, value in report.items() if key != "implementation_sha256_lf"}


def recheck_manifest(report):
    data = json.dumps(measurements(report), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf8")
    return {"original_report_sha256": ORIGINAL_REPORT_SHA256, "measurements_sha256": digest(data),
            "implementation_sha256_lf": report["implementation_sha256_lf"]}


def verify_original(report, original):
    if digest(original) != ORIGINAL_REPORT_SHA256:
        raise ValueError("The original receipt audio report has changed")
    if measurements(report) != measurements(json.loads(original)):
        raise ValueError("Receipt audio measurements differ from the original report")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Compare with the stored derived report")
    group.add_argument("--out", type=Path, help="Write a derived report to a fresh file")
    group.add_argument("--write-provenance", type=Path, help="Record the current remeasurement against the sealed original")
    args = parser.parse_args()
    report = build()
    if args.check or args.write_provenance:
        verify_original(report, REPORT.read_bytes())
    if args.check:
        if recheck_manifest(report) != json.loads(PROVENANCE.read_bytes()):
            raise SystemExit("Receipt audio remeasurement differs from its recorded provenance")
    else:
        with (args.out or args.write_provenance).open("x", encoding="utf8", newline="\n") as target:
            json.dump(recheck_manifest(report) if args.write_provenance else report, target,
                      ensure_ascii=False, indent=2, allow_nan=False)
            target.write("\n")
    print(f"{report['assigned']} assigned, {report['statuses']}, "
          f"{report['conversion_receipts_closer_than_both_proposals']} nearer the receipt than both proposals")
