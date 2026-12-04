"""Read-only verification of the two unfunded C029 Chrome recordings and their independent SQLite outcomes."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import soundfile as sf

from tools.duplex_evidence_review import at, one, pcm_hash
from tools.live_receipt_stages import turn_output
from tools.noisy_confirmation_browser import inspect as inspect_completed, read, require
from tools.voice_workflow_evidence import persisted_state


AREA = Path(__file__).resolve().parents[1] / "docs/evidence/confirmation-receiver-rehearsals"
MANIFESTS = {"before": "6023bfa08c9a04f0ef42f18f6d9d59be36dbb591f78f6df954aceaf7f3dc7985",
             "after": "795c1fc0bb7e0869be9a128ec491dc3c508509f2947d2874798fa270842a6d9d"}


def inspect(folder, manifest_hash):
    require(sha256((folder / "manifest.json").read_bytes()).hexdigest() == manifest_hash, "Unexpected acquisition manifest")
    manifest = read(folder / "manifest.json")
    require({p.name for p in folder.iterdir()} == set(manifest) | {"manifest.json"} and
            all(sha256((folder / name).read_bytes()).hexdigest() == digest for name, digest in manifest.items()),
            "Archived file set or SHA-256 differs")
    trace = list(map(json.loads, (folder / "trace.jsonl").read_bytes().splitlines()))
    start, = at(trace, "session_started")
    bank = one(at(trace, "bank_audit"))["events"]
    transport, browser, local = [read(folder / f) for f in ("transport.json", "browser.json", "offline-speech.json")]
    decisions = read(folder / "caller-decisions.json")
    sources = [r["source_id"] for r in browser["inputs"]]
    require(start["session_id"] == transport["session_id"] and start["subject"] == "C029" and
            transport["browser"] == "chrome" and at(trace, "rtc_state", local_route="loopback", remote_route="loopback") and
            sources == transport["caller_utterances"] == [d["source"] for d in decisions if d["source"]] and
            decisions[-1]["reason"] == transport["outcome"], "Wrong local call or caller schedule")
    billing = one(at(trace, "exploratory_billing"))["speech_billing"]
    receipts = one(at(trace, "model_receipts"))["events"]
    require(receipts and all(r["request_id"] is None for r in receipts) and local["matches"] and local["tts"] and
            all(r["engine"] == "Windows System.Speech" for r in local["tts"]) and billing["samples_per_connection"] == [] and
            billing["rounded_seconds"] == billing["submitted_tts_characters"] == 0, "Expected local-only model and speech")
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    require(rate == browser["sample_rate"] == 48000 and stereo.shape == (browser["end_frame"] - browser["first_frame"], 2) and
            not browser["capture_gaps"] and pcm_hash(stereo) == browser["observed_pcm_sha256"], "Incomplete browser capture")
    delta, commits = persisted_state(folder / "bank.sqlite")
    require(delta == one(at(trace, "exploratory_db_diff"))["changes"], "SQLite and call audit differ")
    selection = turn_output(3, trace, browser, stereo[:, 1])
    checks = at(trace, "playout_check", turn_id=3, reason="deadline")
    steps = browser["capture_clock_steps"]
    result = {"source_commit": start["git_commit"], "chrome": transport["browser_version"], "outcome": transport["outcome"],
              "scheduled_caller_audio": sources, "card_question_receiver_confirmed": selection["browser_and_server_played"],
              "card_question_reported_gaps_ms": one(checks).get("observed_render_gaps_ms", []),
              "consecutive_repeat_events": sum(a["reported_frame"] == b["reported_frame"] for a, b in zip(steps, steps[1:])),
              "writes": len(commits), "database_changes": delta, "affirmative_gap_ms": None, "receipt_verified": False}
    if folder.name == "before":
        require(transport["outcome"] == "reply_not_delivered" and sources == ["opening", "dob"] and not delta and not commits
                and not at(bank, "proposal") and not at(bank, "state_delta") and not selection["browser_and_server_played"]
                and one(checks).get("missing_output") is True and not transport["sent_fresh_yes"], "Expected failed card-selection delivery")
    else:
        completed, _, _ = inspect_completed(folder)
        yes, = [r for r in browser["inputs"] if r["source_id"] == "confirm"]
        gap = round((yes["start_frame"] - completed["terms"]["browser_played_frame"]) * 1000 / rate, 3)
        require(transport["outcome"] == "receipt_received" and transport["sent_fresh_yes"] and selection["browser_and_server_played"]
                and completed["receipt"]["browser_and_server_played"] and gap == 400.667, "Unexpected affirmative timing or receipt")
        result.update(affirmative_gap_ms=gap, receipt_verified=True, confirmed_source_occurrence=completed["caller_source_occurrence"],
                      affirmative_pcm_correlation=completed["caller_audio_match"]["correlation"])
    return result


def comparison():
    return {"scope": "unfunded_native_chrome_rehearsals", "provider_requests": 0, "paid_qualification_calls": 0,
            "calls": {stage: inspect(AREA / stage, digest) for stage, digest in MANIFESTS.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", required=True, action="store_true")
    parser.parse_args()
    measured = comparison()
    require(measured == read(AREA / "comparison.json"), "Saved rehearsal comparison differs")
    print(json.dumps({k: [v["outcome"], v["writes"], v["affirmative_gap_ms"]] for k, v in measured["calls"].items()}))
