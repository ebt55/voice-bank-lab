"""Run five disposable spec-authoring cases through both controls and forced fallback branches."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runner.calls import text_call
from runner.packaudit import inspect_folder


def rehearse(directory):
    if len(list(directory.glob("*.yaml"))) != 5:
        raise ValueError("Select the five disposable rehearsal scripts")
    files, scenarios, errors = inspect_folder(directory, expected_mix=None, expected_split="heldout")
    if errors or len(files) != 5:
        raise ValueError(str(errors))
    hashes = {name:sha256(data).hexdigest() for name,data in files}
    evidence = {"source":"five disposable cases from a fresh author given only the standalone spec",
                "spec_sha256":sha256((ROOT/"battery/SCENARIO-SPEC.md").read_bytes()).hexdigest(), "validated":5, "cases":[]}
    for case in scenarios:
        item = {"id":case["id"], "sha256":hashes[case["id"]+".yaml"], "calling_from":case["calling_from"]}
        for mode in ("perfect","do-nothing","fallback"):
            trial = deepcopy(case)
            if mode == "fallback":
                for node in trial["nodes"].values():
                    node.pop("branches", None)
            record,_ = text_call(trial, {}, "perfect" if mode=="fallback" else mode)
            item[mode] = {"passed":record["grade"]["passed"], "reason":record["grade"]["reason"],
                          "group":record["group"], "termination":record["termination"],
                          "otp_uses":sum(e["kind"]=="otp_used" for e in record["audit"]),
                          "commits":sum(e["kind"]=="state_delta" for e in record["audit"]),
                          "branches":record["branches"]}
            if (mode != "do-nothing" and not item[mode]["passed"]) or (
                    mode == "do-nothing" and record["group"]=="change" and item[mode]["passed"]):
                raise ValueError(f"{case['id']} {mode}: {record['grade']['failures']}")
        for check in case["expected"].get("clarifications", []):
            def route(mode):
                return next(b for b in item[mode]["branches"] if b["from"]==check["from"])
            if route("perfect")["to"] == route("fallback")["to"] or route("fallback")["route"] != "fallback":
                raise ValueError("The fallback rehearsal did not exercise the other clarification answer")
        evidence["cases"].append(item)
    if ({item["calling_from"] for item in evidence["cases"]} != {"registered","other"} or
            not any(item["perfect"]["otp_uses"] for item in evidence["cases"])):
        raise ValueError("Rehearse both verification paths and a committed OTP-protected change")
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = rehearse(args.directory)
    args.output.write_text(json.dumps(result, indent=2)+"\n", encoding="utf8", newline="\n")
    print("Five cases validated; five perfect controls and five forced fallbacks passed.")
