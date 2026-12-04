"""Rebuild the six offline receiver-candidate score files and verify their evidence digests."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/evidence/overlap-study/acoustic-candidate"


def run(destination):
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=False)
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "LOGURU_LEVEL": "ERROR",
           "PYTHONIOENCODING": "utf-8"}

    def phase(module, name, reference, *args):
        output = destination / name
        subprocess.run([sys.executable, "-m", "tools." + module, *args, "--out", str(output)],
                       cwd=ROOT, env=env, check=True)
        rows = (output / "rows.jsonl").read_bytes()
        actual = sha256(rows).hexdigest()
        expected = json.loads((EVIDENCE / reference / "manifest.json").read_bytes())["rows_sha256"]
        if actual != expected:
            raise ValueError(f"{name} row digest changed: {actual} vs {expected}")
        print(f"Verified {name} {actual}", flush=True)
        return str(output)

    raw = "receiver_candidate_panel"
    residual = "receiver_residual_panel"
    coupled = "receiver_coupled_panel"
    dev = phase(raw, "development", "development", "--split", "development")
    dev_residual = phase(residual, "residual-development", "residual-development",
                         "--split", "development", "--first-development", dev)
    dev_coupled = phase(coupled, "coupled-development", "coupled-development", "--residual", dev_residual)
    phase(raw, "reserved", "reserved-scored", "--split", "reserved", "--development", dev)
    reserved_residual = phase(residual, "residual-reserved", "residual-reserved", "--split", "reserved",
                              "--first-development", dev, "--development", dev_residual)
    phase(coupled, "coupled-reserved", "coupled-reserved", "--residual", reserved_residual,
          "--development", dev_coupled)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="Fresh local output directory")
    run(parser.parse_args().out)
