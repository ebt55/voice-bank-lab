"""Export and regrade the ten public v2.2 text smokes using only bank and caller evidence."""

import argparse
import gzip
import json
from pathlib import Path

from runner.calls import regrade


ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "docs/evidence/smoke-10-v22"
FIELDS = ("scenario_id", "scenario_schema", "subject", "seed", "agent_version", "condition", "repeat",
          "verification_path", "termination", "cap_reason", "expected", "audit", "caller_truth", "db_diff", "grade")


def verify(rows, *, root=ROOT):
    public = {file.stem for file in (root / "battery/scenarios/smoke").glob("*.yaml")}
    if (len(rows) != 10 or len(public) != 10 or {r["scenario_id"] for r in rows} != public
            or any(r["condition"] != "text" or r["repeat"] != 1 or r["agent_version"] != "v2" for r in rows)):
        raise ValueError("Expected the ten distinct public v2.2 text smoke assignments")
    grades = [regrade(r) for r in rows]
    if any(g != r["grade"] for g, r in zip(grades, rows)):
        raise ValueError("A public smoke no longer reproduces its archived grade")
    passed = sum(g["passed"] for g in grades)
    summary = json.loads((root / "docs/evidence/smoke-10-v22/summary.json").read_bytes())
    if passed != 9 or sum(r["termination"] == "cost_envelope" for r in rows) != 1 or summary["passed"] != passed:
        raise ValueError("The ten calls disagree with the archived smoke summary")
    return {"assigned": len(rows), "regraded": len(grades), "passed": passed, "cost_envelope": 1}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    modes = p.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--write-from", type=Path, help="Installed public smoke calls.jsonl")
    args = p.parse_args()
    out = DIRECTORY / "bank-calls.jsonl.gz"
    if args.write_from:
        with args.write_from.open(encoding="utf-8") as raw:
            rows = [{k: row[k] for k in FIELDS if k in row} for row in map(json.loads, raw)]
        result = verify(rows)
        content = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":"))+"\n" for r in rows)
        out.write_bytes(gzip.compress(content.encode(), mtime=0))
    else:
        with gzip.open(out, "rt", encoding="utf-8") as stored:
            result = verify(list(map(json.loads, stored)))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
