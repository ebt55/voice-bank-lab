"""Reopen the local Chrome recording and SQLite file, and cut a sample-aligned listening excerpt."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

import numpy as np
import soundfile as sf

from tools.branching_voice_panel import CASES, expected_delta, expected_terms
from tools.duplex_evidence_review import at, pcm_hash
from tools.live_receipt_stages import turn_output
from tools.voice_workflow_evidence import persisted_state
from tools.workflow_affirmative_audio import browser_clip, references, speech_components


ROOT = Path(__file__).resolve().parents[1] / "docs/evidence"
AREA = ROOT / "noisy-confirmation-repair"
SOURCE = ROOT / "workflow-followup-voice-panel/public-voice-workflow-followup-v1-r1-hinglish-line"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def inspect(folder):
    case = CASES["hinglish"]
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    session, = at(trace, "session_started")
    audit, = at(trace, "bank_audit")
    events = audit["events"]
    delta, commits = persisted_state(folder / "bank.sqlite")
    commit, = commits
    written, = at(events, "state_delta")
    terms, caller = (events[commit[name] - 1] for name in ("played_seq", "affirmative_seq"))
    receipt = json.loads(commit["result_json"])["receipt"]
    require(delta == written["changes"] == expected_delta(case) and commit["id"] == written["proposal_id"]
            and commit["id"] == terms["proposal_id"] == caller["proposal_id"] == receipt["proposal_id"]
            and commit["action"] == case.action and json.loads(commit["args_json"]) == {"card_id": case.target}
            and terms["completed"] and terms["text"] == commit["readback"] == expected_terms(case)
            and caller["trusted"] and caller["spoken"] and caller["intent"] == "affirmative",
            "Expected exactly the authorized C029 debit-card change")
    delivered, = at(events, "played", receipt_proposal_id=commit["id"], receipt_complete=True, text=receipt["spoken_text"])
    require(terms["seq"] < caller["seq"] < written["seq"] < delivered["seq"], "Unexpected consent or receipt order")

    browser = read(folder / "browser.json")
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    require(stereo.shape == (browser["end_frame"] - browser["first_frame"], 2) and rate == browser["sample_rate"]
            and not browser["capture_gaps"] and pcm_hash(stereo) == browser["observed_pcm_sha256"],
            "Browser capture differs from the uninterrupted stereo observation")
    source, = [x for x in browser["inputs"] if x["source_id"] == "confirm"]
    pinned, = [x for x in read(SOURCE / "admission.json")["caller_inputs"] if x["source_id"] == "confirm"]
    require(all(source.get(k) == v for k, v in pinned.items()) and source["signal"]["condition"] == "noise_codec",
            "Browser received different caller audio from the recorded noisy study")
    wav, observed, _, peak = browser_clip(SOURCE, source, browser, stereo, rate)
    speech = speech_components(observed, *references(source, wav))
    match, = [m for m in read(folder / "offline-speech.json")["matches"] if m.get("source_id") == "confirm"]
    require(peak["unique_match"] and speech["speech_component_observed"] and match["source_occurrence"] == caller["source_occurrence"]
            and caller["text"] == pinned["text"], "Missing independently observed and locally recognized caller audio")

    terms_turn, = at(trace, "assistant_played", text=terms["text"])
    receipt_turn, = at(trace, "assistant_played", text=delivered["text"])
    terms_audio, receipt_audio = [turn_output(item["turn_id"], trace, browser, stereo[:, 1]) for item in (terms_turn, receipt_turn)]
    require(terms_audio["browser_and_server_played"] and receipt_audio["browser_and_server_played"]
            and terms_audio["browser_played_frame"] < source["start_frame"] < source["end_frame"] < receipt_audio["browser_played_frame"],
            "Both played turns must bracket the caller's recorded affirmation")
    start, = at(browser["events"], "assistant_start", turn_id=terms_turn["turn_id"])
    first, end = start["frame"], receipt_audio["browser_played_frame"]
    excerpt = stereo[first - browser["first_frame"]:end - browser["first_frame"]]
    originals = ("audio.flac", "bank.sqlite", "trace.jsonl", "caller-decisions.json", "browser.json", "offline-speech.json",
                 "ended.json", "qualification.json", "transport.json")
    qualification = read(folder / "qualification.json")
    require(qualification["level"] == "native_browser_offline_providers" and qualification["provider_requests"] == 0
            and qualification["receipt_seq"] == delivered["seq"], "Expected the local control qualification")
    return {"level": qualification["level"], "provider_requests": 0, "acquisition_revision": session["git_commit"],
            "browser": read(folder / "transport.json")["browser_version"], "sha256": {k: sha256((folder / k).read_bytes()).hexdigest() for k in originals},
            "terms": terms_audio, "caller_source_occurrence": match["source_occurrence"], "caller_audio_match": peak,
            "caller_speech": speech, "caller_wav_sha256": pinned["source_sha256"], "action": commit["action"],
            "changed_rows": delta, "receipt_text": receipt["spoken_text"], "receipt": receipt_audio,
            "excerpt": {"first_frame": first, "end_frame": end, "sample_rate": rate,
                        "caller_starts_at_seconds": round((source["start_frame"] - first) / rate, 3),
                        "seconds": round(len(excerpt) / rate, 3), "pcm_sha256": pcm_hash(excerpt)}}, excerpt, rate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--write", action="store_true")
    action.add_argument("--check", action="store_true")
    args = parser.parse_args()
    report, pcm, rate = inspect(AREA / "browser")
    description, recording = AREA / "browser-review.json", AREA / "confirmation-and-receipt.flac"
    if args.write:
        description.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
        sf.write(recording, pcm, rate, subtype="PCM_16")
    else:
        saved, saved_rate = sf.read(recording, dtype="int16", always_2d=True)
        require(read(description) == report and saved_rate == rate and np.array_equal(saved, pcm),
                "Browser review or listening excerpt differs from the original capture")
    print(json.dumps({"action": report["action"], "receipt": report["receipt_text"], "seconds": report["excerpt"]["seconds"]}))


if __name__ == "__main__":
    main()
