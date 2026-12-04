"""Present the same one-speaker study protocol on restart and skip recorded calls."""

import argparse
import json
from pathlib import Path
import random
import subprocess
import sys

from battery.scenario import load_pack
from runner.journal import run_lock
from runner.plan import ASSIGNMENT_SEED, panel, require_freeze


ROOT = Path(__file__).resolve().parents[1]
HUMAN_DIR = ROOT / "results/local/human"


def assignment(pack):
    sample = panel(pack, 20, ASSIGNMENT_SEED + 6)
    chosen = sorted((case for case in pack if case["id"] in sample), key=lambda case: case["id"])
    random.Random(ASSIGNMENT_SEED + 7).shuffle(chosen)
    return chosen


def recorded(directory=HUMAN_DIR):
    cases = {}
    for path in directory.glob("*/calls.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            row = json.loads(line)
            if (row["origin"], row["purpose"], row["split"], row["agent_version"]) == ("human","human","dev","v1"):
                case = row["scenario_id"]
                if case in cases:
                    raise ValueError("A human task has multiple terminal records. Review the raw attempts before continuing.")
                cases[case] = row["call_id"]
    return cases


def instructions(case):
    lines = [f"Synthetic subject {case['subject']}. Use your own voice and the indicated values."]
    for node in case["nodes"].values():
        timing = node.get("barge_timing")
        if timing or "offset_ms" in node:
            lines.append(f"Timing for the next line: {timing or str(node['offset_ms']) + ' ms after playout starts'}.")
        if node["intent"] == "confirm":
            lines.append("Agree only after the full read-back matches the request.")
        lines.append(f"  {node['say']}")
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    directory = ROOT / "battery/scenarios/dev"
    chosen = assignment(load_pack(directory, "dev"))
    if not args.live:
        for index, case in enumerate(chosen, 1):
            print(f"{index:02d}  {case['type']:<12}  {case['id']}")
        return 0
    require_freeze(ROOT, directory, "dev", "v1")
    with run_lock(ROOT / ".work/human-panel"):
        for index, case in enumerate(chosen, 1):
            if case["id"] in recorded():
                continue
            print(f"\nMicrophone call {index}/20 · {case['type']}\n" + "\n".join(instructions(case)), flush=True)
            input("Press Enter when ready. Hang up when the conversation ends. ")
            proc = subprocess.run([sys.executable, "-m", "tools.launch", "live", "--agent-version", "v1",
                                   "--human-scenario", case["id"], "--panel-once"], cwd=ROOT)
            if proc.returncode or case["id"] not in recorded():
                print("The current call did not produce a terminal record. Relaunch to resume.")
                return proc.returncode or 1
    print("20/20 human calls recorded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
