"""Run the repository's offline reviewer checks and retain each command's complete output."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic

from tools.export_public_repo import is_public_clean_export
from tools.node_runtime import node_binary
from tools.package_evidence_release import has_bulk_evidence
from runner.paired_selection import HISTORY
from runner.paired_resource_decision import ACQUISITION


ROOT = Path(__file__).resolve().parents[1]


def prepare_history(fetch):
    if is_public_clean_export(ROOT):
        return
    def contains(commit):
        return subprocess.run(["git", "cat-file", "-e", commit + "^{commit}"], cwd=ROOT,
                              capture_output=True).returncode == 0
    missing = [commit for commit in (HISTORY, ACQUISITION) if not contains(commit)]
    if not missing:
        return
    if not fetch:
        raise SystemExit(f"Use run.cmd review for initial setup. Missing evidence revisions: {', '.join(missing)}")
    remote = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=ROOT, text=True).strip()
    if remote.removesuffix(".git") not in ("https://github.com/ebt55/voice-agent-battery",
                                           "git@github.com:ebt55/voice-agent-battery"):
        raise SystemExit("The local history lacks evidence revisions. Supply their Git objects from the project checkout.")
    subprocess.run(["git", "fetch", "--no-tags", "--depth=1", "origin", *missing], cwd=ROOT, check=True)
    if not all(contains(commit) for commit in missing):
        raise SystemExit("The project remote did not supply the required evidence revisions.")


BULK_EVIDENCE_GROUPS = frozenset({
    "receipts",
    "guard",
    "identity",
    "workflow",
    "followup",
    "recognition",
    "noise-controls",
    "recorded-browser",
    "scorecard",
    "listening-demo",
    "reply-boundaries",
    "live-boundaries",
    "live-clarifications",
    "receiver-rehearsals",
})

PRIVATE_ARCHIVE_ONLY_GROUPS = frozenset({
    "matched-dev",
    "supported-model-sizing",
    "resource-decision",
})


def commands(frontend):
    node = node_binary()
    py = sys.executable
    return [
        ("python", [py, "-m", "tests.ci_voice"], ROOT),
        ("browser", [node, "--test", *[str(p) for p in sorted((ROOT / "web").glob("test-*.mjs"))]], ROOT / "web"),
        ("types", [node, str(frontend / "node_modules/typescript/bin/tsc"), "--noEmit",
                   "--incremental", "false", "--project", str(frontend / "tsconfig.json")], frontend),
        ("controls", [py, "-m", "tests.offline_controls"], ROOT),
        ("receipts", [py, "-m", "tools.receipt_studio", "--check"], ROOT),
        ("guard", [py, "-m", "tools.voice_study_report", "--check"], ROOT),
        ("identity", [py, "-m", "tools.identity_panel_comparison", "--check"], ROOT),
        ("workflow", [py, "-m", "tools.workflow_panel_comparison", "--check"], ROOT),
        ("followup", [py, "-m", "tools.workflow_panel_comparison", "--study", "workflow-followup", "--check"], ROOT),
        ("recognition", [py, "-m", "tools.noisy_confirmation_replay", "--check"], ROOT),
        ("noise-controls", [py, "-m", "tools.noisy_confirmation_controls", "--check"], ROOT),
        ("recorded-browser", [py, "-m", "tools.noisy_confirmation_browser", "--check"], ROOT),
        ("scorecard", [py, "-m", "tools.review_scorecard", "--check"], ROOT),
        ("listening-demo", [py, "-m", "tools.review_demo", "--check"], ROOT),
        ("reply-boundaries", [py, "-m", "tools.confirmation_reply_edges", "--check"], ROOT),
        ("live-boundaries", [py, "-m", "tools.boundary_report", "--check"], ROOT),
        ("live-clarifications", [py, "-m", "tools.confirmation_followup_report", "--check"], ROOT),
        ("receiver-rehearsals", [py, "-m", "tools.confirmation_receiver_rehearsals", "--check"], ROOT),
        ("matched-dev", [py, "-m", "tools.public_pair_report", "--suite", "dev", "--check"], ROOT),
        ("matched-smoke", [py, "-m", "tools.public_pair_report", "--suite", "smoke", "--check"], ROOT),
        ("readback-unit", [py, "-m", "unittest", "tests.test_readback_fidelity", "tests.test_browser_source_mic"], ROOT),
        ("readback-fidelity", [py, "-m", "tools.check_readback_fidelity", "--check"], ROOT),
        ("paired-ranking", [py, "-m", "tools.ranking_reversal", "--check"], ROOT),
        ("mutation-consent", [py, "-m", "tools.regrade_public_mutations", "--check"], ROOT),
        ("public-smoke-regrade", [py, "-m", "tools.verify_public_smoke", "--check"], ROOT),
        ("whole-offer-replay", [py, "-m", "tools.full_turn_replays", "--check"], ROOT),
        ("normalized-offer", [py, "-m", "tools.slot06_evidence", "--check"], ROOT),
        ("public-listening-room", [py, "-m", "tools.build_showcase_assets", "--check"], ROOT),
        ("recognized-caller-sources", [py, "-m", "tools.matched_input_speech", "check"], ROOT),
        ("matched-input-regrade", [py, "-m", "runner.matched_input_pilot", "check"], ROOT),
        ("matched-input-billing", [py, "-m", "tools.matched_input_accounting", "--check"], ROOT),
        ("supported-model-sizing", [py, "-m", "tools.paired_sizing_review", "--verify"], ROOT),
        ("resource-decision", [py, "-m", "runner.paired_qualification", "propose"], ROOT),
    ]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--frontend", type=Path, default=ROOT / "web")
    p.add_argument("--prepare-history", action="store_true", help="Fetch missing enrollment and acquisition commits")
    args = p.parse_args()
    prepare_history(args.prepare_history)
    out = ROOT / ".work/review"
    out.mkdir(parents=True, exist_ok=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NEXT_TELEMETRY_DISABLED="1")
    results = {"revision": sha, "node": node_binary(), "python": sys.executable,
               "bulk_evidence_present": has_bulk_evidence(ROOT),
               "public_clean_export": is_public_clean_export(ROOT), "groups": []}
    groups = commands(args.frontend.resolve(strict=True))
    def save_summary():
        states = [row["status"] for row in results["groups"]]
        results["counts"] = {
            "planned": len(groups), "executed": states.count("passed") + states.count("failed"),
            "passed": states.count("passed"), "failed": states.count("failed"),
            "skipped": states.count("skipped"), "pending": len(groups) - len(states),
        }
        (out / "summary.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    save_summary()
    for name, command, cwd in groups:
        reason = None
        if name in BULK_EVIDENCE_GROUPS and not results["bulk_evidence_present"]:
            reason = "private bulk recordings are absent"
        elif name in PRIVATE_ARCHIVE_ONLY_GROUPS and results["public_clean_export"]:
            reason = "requires private acquisition history"
        if reason:
            results["groups"].append({"name": name, "command": command, "status": "skipped",
                                      "exit": None, "reason": reason, "seconds": 0.0})
            print(f"{name}: SKIP ({reason})", flush=True)
            save_summary()
            continue
        log = out / (name + ".log")
        print(f"Running {name} ...", flush=True)
        start = monotonic()
        with log.open("wb") as handle:
            process = subprocess.run(command, cwd=cwd, stdout=handle, stderr=subprocess.STDOUT, env=env)
        output = log.read_text(encoding="utf-8", errors="replace")
        row = {"name": name, "command": command, "exit": process.returncode,
               "status": "failed" if process.returncode else "passed",
               "seconds": round(monotonic() - start, 2), "log": str(log)}
        if name == "python":
            count = re.search(r"^Ran (\d+) tests? in", output, re.MULTILINE)
            row["tests_run"] = int(count[1]) if count else None
        results["groups"].append(row)
        if process.returncode:
            print("\n".join(output.splitlines()[-22:]), flush=True)
        print(f"{name}: {'FAIL' if process.returncode else 'pass'} ({row['seconds']}s)", flush=True)
        save_summary()
    counts = results["counts"]
    print(f"{counts['executed']}/{counts['planned']} groups executed, {counts['passed']} passed, "
          f"{counts['failed']} failed, {counts['skipped']} skipped. Details in {out / 'summary.json'}")
    return int(counts["executed"] == 0 or counts["failed"] > 0)


if __name__ == "__main__":
    sys.exit(main())
