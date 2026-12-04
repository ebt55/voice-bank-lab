"""Export the completed local review for offline regeneration."""

import argparse
import json
from pathlib import Path

from reports.records import project_path, read_project_calls
from reports.claims import attach
from .session import DEV_PANEL, panel_members, run_session


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("results/local"))
    parser.add_argument("--session", type=Path, default=Path("labels/local/review.sqlite"))
    parser.add_argument("--controls", action="store_true")
    parser.add_argument("--export", required=True, type=Path)
    parser.add_argument("--claims", type=Path)
    args = parser.parse_args()
    scope = "all" if args.controls else DEV_PANEL
    source = panel_members(read_project_calls(args.input), scope)
    output = run_session(attach(source, project_path(args.claims) if args.claims else None),
                         project_path(args.session), controls=args.controls, export=True, scope=scope)
    args.export.parent.mkdir(parents=True, exist_ok=True)
    args.export.write_bytes((json.dumps(output, sort_keys=True, indent=2) + "\n").encode())
    print(f"Exported {output['answered']} completed labels.")
