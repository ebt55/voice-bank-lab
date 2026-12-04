"""Run from any working directory. Only the owner runs this against the actual external pack."""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runner.packaudit import run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["validate", "sha256"])
    parser.add_argument("folder", type=Path)
    options = parser.parse_args()
    sys.exit(run(options.action, options.folder, checkout=ROOT))
