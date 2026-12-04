"""Re-grade a local human call with optional selective confirmation review."""

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

from runner.budget import atomic_lines
from runner.calls import regrade


ROOT = Path(__file__).resolve().parents[2]
INTERACTIVE = ROOT / "results" / "local" / "interactive"
HUMAN_RESULTS = ROOT / "results" / "local" / "human"
INTENTS = {"confirm", "cancel", "other", "request", "identify", "details", "deny", "amend", "policy"}
_BROWSER_CAPTURE = "human_caller_decoded_browser_uplink"


def human_record_path(directory, call_id):
    if not isinstance(call_id, str) or re.fullmatch(r"[a-f0-9]{32}", call_id) is None:
        raise ValueError("Expected a local browser call identifier")
    return Path(directory) / call_id / "calls.jsonl"


def write_human_record(directory, record):
    path = human_record_path(directory, record["call_id"])
    atomic_lines(path, [record])
    return path


def _approved_caller_audio(record):
    audio = record.get("caller_audio")
    if (not isinstance(audio, dict) or audio.get("source") != _BROWSER_CAPTURE
            or record.get("audio_path") != "caller.wav" or audio.get("file") != "caller.wav"
            or type(audio.get("samples")) is not int or audio["samples"] <= 0
            or not isinstance(audio.get("sha256"), str) or re.fullmatch(r"[a-f0-9]{64}", audio["sha256"]) is None):
        raise ValueError("Clarification node review requires approved captured caller audio")
    return audio


def reviewed_record(record, decisions):
    if (record.get("origin"), record.get("purpose"), record.get("split")) != ("human", "human", "dev"):
        raise ValueError("Select a recorded development human-panel call")
    if not isinstance(decisions, list):
        raise ValueError("Review decisions must be an array")
    result = deepcopy(record)
    existing = {item["seq"]: item for item in result["caller_truth"]}
    clarification_nodes = {node for item in result["expected"].get("clarifications", [])
                           for node in (item["from"], *item["replies"])}
    updated = set()
    for decision in decisions:
        if (not isinstance(decision, dict) or set(decision) - {"seq", "intent", "spoken_text", "node"}
                or type(decision.get("seq")) is not int or not isinstance(decision.get("intent"), str)
                or decision["intent"] not in INTENTS):
            raise ValueError("Each review needs an integer seq and a recognized intent")
        seq = decision["seq"]
        if seq not in existing or seq in updated:
            raise ValueError("Review decisions must name unique recorded caller utterances")
        item = existing[seq]
        item["intent"] = decision["intent"]
        item["source"] = "human_operator_review"
        if "node" in decision:
            _approved_caller_audio(result)
            node = decision["node"]
            if not isinstance(node, str) or node not in clarification_nodes or "spoken_text" not in decision:
                raise ValueError("Reviewed clarification needs a declared node and reviewed spoken text")
            item["node"] = node
        if "spoken_text" in decision:
            text = decision["spoken_text"]
            if not isinstance(text, str) or not text.strip() or len(text) > 1600:
                raise ValueError("Reviewed spoken text must be a nonempty string of at most 1600 characters")
            item["original_text"] = text
        updated.add(seq)
    if updated:
        result["preliminary_grade"] = record["grade"]
        result["confirmation_evidence"] = "human_selective_operator_review"
    result["grade"] = regrade(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="Raw per-call JSONL in results/local/interactive")
    parser.add_argument("--review", type=Path, help="Optional local JSON array of reviewed utterances and clarification nodes")
    args = parser.parse_args()
    try:
        trace = args.trace.resolve()
        if not trace.is_relative_to(INTERACTIVE):
            raise ValueError("Use a raw local interactive call trace")
        rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line]
        candidates = [row["record"] for row in rows if row.get("kind") == "call_record"]
        if len(candidates) != 1:
            raise ValueError("Expected one completed raw call record")
        decisions = json.loads(args.review.read_text(encoding="utf-8")) if args.review else []
        record = candidates[0]
        if isinstance(decisions, list) and any(isinstance(item, dict) and "node" in item for item in decisions):
            audio = _approved_caller_audio(record)
            path = human_record_path(HUMAN_RESULTS, record["call_id"]).with_name(audio["file"])
            if sha256(path.read_bytes()).hexdigest() != audio["sha256"]:
                raise ValueError("The retained caller recording does not match this call")
        result = reviewed_record(record, decisions)
        write_human_record(HUMAN_RESULTS, result)
    except (OSError, TypeError, ValueError, KeyError) as error:
        parser.error(str(error))
    print(f"{result['grade']['reason']} ({result['confirmation_evidence']})")


if __name__ == "__main__":
    main()
