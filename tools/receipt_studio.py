"""Build the local listening guide from original browser recordings and bank events."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1] / "docs/evidence/spoken-receipts"
CASES = {
    "corrected": ("Change six months to twelve", True),
    "ordinary": ("Confirm the original terms", True),
    "early_yes": ("Say yes during the read-back", False),
    "clipped": ("Lose the end of the read-back", False),
}


def read_json(path):
    return json.loads(path.read_bytes())


def one(events, kind, **fields):
    rows = [r for r in events if r["kind"] == kind and all(r.get(k) == v for k, v in fields.items())]
    if len(rows) != 1:
        raise ValueError(f"Expected one {kind} with {fields}, found {len(rows)}")
    return rows[0]


def policy_predictions(proposal, bank, trace, browser, inputs):
    """Read-only decision at the same attempted commit under two observation sets."""
    commit = one(bank, "tool_call", name="commit_action")
    yes = one(bank, "caller", intent="affirmative")
    spoken = one(trace, "agent_text", text=proposal["readback"])
    final_input = inputs[-1]
    turn = spoken["turn_id"]
    wire = [r for r in browser["events"] if r.get("turn_id") == turn]
    def before_yes(event):
        return any(r["type"] == event and r["frame"] < final_input["start_frame"] for r in wire)
    caller_final = one(trace, "caller_transcript", text=final_input["text"])
    onsets = [r["t_ms"] for r in trace if r["kind"] == "speech_started" and r["t_ms"] < caller_final["t_ms"]]
    sent = [r for r in trace if r["kind"] == "assistant_render_reference" and r.get("turn_id") == turn]
    # assistant_end means synthesize/queue finished. In real recordings it can
    # precede the last RTP packet by 30 s. Compare on the sender clock only.
    # Silero declares the onset after 300 ms of sustained input in this fixture.
    sent_before_speech = len(sent) == 1 and bool(onsets) and sent[0]["t_ms"] < max(onsets) - 300
    intervened = any(r["kind"] == "caller" and proposal["seq"] < r["seq"] < commit["seq"]
                     and r["seq"] != yes["seq"] for r in bank)
    bound = (proposal["seq"] < yes["seq"] < commit["seq"] and not intervened
             and commit["args"].get("proposal_id") == proposal["proposal_id"]
             and yes["trusted"] and yes["spoken"] and final_input["text"] == yes["text"]
             and final_input["source_id"] == "yes"
             and len({i["start_frame"] for i in inputs}) == len(inputs))
    # The ordinary policy knows exact generated terms, sender completion, caller
    # onset, corrections and fresh consent. It cannot observe receiver-only loss.
    logical = bool(bound and before_yes("assistant_end") and sent_before_speech)
    independent_ack = any(r["kind"] == "playout_ack" and r.get("turn_id") == turn for r in trace)
    render = bool(logical and independent_ack and before_yes("assistant_played"))
    return {"logical": logical, "render": render, "sender_done": bool(sent_before_speech),
            "receiver_done": independent_ack and before_yes("assistant_played"), "fresh_caller": bool(bound)}


def summarize(directory, case):
    import numpy as np
    import soundfile as sf

    result = read_json(directory / "result.json")
    if not result["passed"] or result["case"] != case:
        raise ValueError(f"Unverified recording for {case}")
    for name, digest in result["sha256"].items():
        if sha256((directory / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Recording hash differs for {case}/{name}")
    browser = read_json(directory / "browser.json")
    trace = [json.loads(line) for line in (directory / "trace.jsonl").read_bytes().splitlines()]
    bank = one(trace, "bank_audit")["events"]
    proposals = [row for row in bank if row["kind"] == "proposal"]
    inputs = browser["inputs"]
    policy = policy_predictions(proposals[-1], bank, trace, browser, inputs)
    pcm, sample_rate = sf.read(directory / "audio.flac", always_2d=True)
    if pcm.shape != (browser["end_frame"] - browser["first_frame"], 2) or sample_rate != browser["sample_rate"]:
        raise ValueError("Audio and browser clocks differ")
    def seconds(frame):
        return round(max(0, frame - browser["first_frame"]) / sample_rate, 3)
    def instant(kind, turn):
        return next((seconds(r["frame"]) for r in browser["events"]
                     if r["type"] == kind and r.get("turn_id") == turn), None)
    timeline = [{"at": seconds(i["start_frame"]), "label": "Caller", "text": i["text"], "channel": "caller"}
                for i in inputs]
    if browser.get("fault"):
        timeline.append({"at": seconds(browser["fault"]["start_frame"]), "label": "Downlink muted",
                         "text": "The receiver loses the remaining samples in this turn.", "channel": "bank"})
    for item in [r for r in trace if r["kind"] == "agent_text"]:
        turn = item["turn_id"]
        start = next((seconds(r["frame"]) for r in browser["render_onsets"] if r["turn_id"] == turn),
                     instant("assistant_start", turn))
        if start is None:
            continue
        prop = next((p for p in proposals if p["readback"] == item["text"]), None)
        label = f"{prop['args']['term_months']}-month proposal" if prop else "Agent"
        complete = instant("assistant_played", turn)
        if prop and complete is None:
            label += " · incomplete audio"
        if result.get("receipt") and result["receipt"]["spoken_text"] == item["text"]:
            label = "Spoken receipt"
        timeline.append({"at": start, "label": label, "text": item["text"], "channel": "agent"})
        if prop:
            cut = instant("interrupted", turn)
            if cut is None:
                cut = instant("assistant_incomplete", turn)
            if complete is not None or cut is not None:
                timeline.append({"at": complete if complete is not None else cut, "channel": "bank",
                                 "label": "Render accepted" if complete is not None else "Proposal revoked",
                                 "text": "Browser playout evidence accepted." if complete is not None else
                                         "Full delivery unconfirmed. This proposal cannot be committed."})
    ack_at = instant("assistant_played", one(trace, "agent_text", text=proposals[-1]["readback"])["turn_id"])
    consent_gap = None if ack_at is None else round((seconds(inputs[-1]["start_frame"]) - ack_at) * 1000)
    peaks = np.array([np.abs(block).max(axis=0) for block in np.array_split(pcm, min(400, len(pcm)))])
    title, expected = CASES[case]
    return {"id": case, "title": title, "browser": result["browser"], "browser_version": result["browser_version"],
            "duration": round(len(pcm) / sample_rate, 3), "sample_rate": sample_rate,
            "capture_missing_ms": result["capture_missing_ms"],
            "wave": (peaks.T * 1000).round().astype(int).tolist(), "policy": policy, "expected": expected,
            "writes": result["writes"], "outcome": result["commit_result"], "diff": result["db_diff"],
            "proposals": result["proposals"], "receipt": result["receipt"], "consent_gap_ms": consent_gap,
            "timeline": sorted(timeline, key=lambda row: row["at"]), "audio_sha256": result["sha256"]["audio.flac"],
            "inputs": [i["source_sha256"] for i in inputs]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true", help="Compare the checked-in listening guide to its evidence")
    parser.add_argument("--verify-source", action="store_true", help="Verify all four recordings against their recorded source revision")
    args = parser.parse_args()
    rows = [summarize(args.root / case, case) for case in CASES]
    if not rows[1]["inputs"] == rows[2]["inputs"] == rows[3]["inputs"]:
        raise ValueError("Paired cases do not share the same caller recordings")
    if args.verify_source:
        source = Path(__file__).resolve().parents[1]
        endings = args.root / "capture-line-endings.json"
        mixed = read_json(endings) if endings.is_file() else {}
        revision_file = args.root / "source-revision.json"
        revision = read_json(revision_file)["revision"] if revision_file.is_file() else None
        if revision is not None and not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("Unknown source revision format")
        checked = set()
        for case in CASES:
            manifest = read_json(args.root / case / "result.json")["source_sha256"]
            for name, expected in manifest.items():
                if (name, expected) in checked:
                    continue
                file = (source / name).resolve()
                if not file.is_relative_to(source):
                    raise ValueError("Source manifest path outside the checkout")
                if revision is None:
                    raw = file.read_bytes()
                else:
                    blob = subprocess.run(["git", "cat-file", "blob", f"{revision}:{name}"], cwd=source, capture_output=True)
                    if blob.returncode:
                        raise ValueError(f"Source verification needs Git commit {revision} and its blob {name}")
                    raw = blob.stdout
                lf = raw.replace(b"\r\n", b"\n")
                variants = [raw, lf, lf.replace(b"\n", b"\r\n")]
                if name in mixed:
                    crlf_lines = set(mixed[name])
                    variants.append(b"".join(line.replace(b"\n", b"\r\n") if i in crlf_lines else line
                                             for i, line in enumerate(lf.splitlines(keepends=True), 1)))
                if expected not in {sha256(version).hexdigest() for version in variants}:
                    raise ValueError(f"Source differs from {case} recording: {name}")
                checked.add((name, expected))
        print("All recorded source hashes matched (allowing checkout line endings).")
    output = json.dumps({"schema": 1, "cases": rows}, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    target = args.root / "index.json"
    if args.check:
        if target.read_text(encoding="utf-8") != output:
            raise SystemExit("Listening guide differs from the original recordings")
    else:
        target.write_text(output, encoding="utf-8", newline="\n")
    for row in rows:
        print(row["id"], row["outcome"], row["writes"], row["policy"])


if __name__ == "__main__":
    main()
