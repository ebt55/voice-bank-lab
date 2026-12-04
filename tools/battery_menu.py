"""Run the selected local workflow from the Windows button."""

import subprocess
import sys

from launch import ROOT, bootstrap
from overnight import commands


def main():
    choices = {
        "1": ("Validate the dev drafts", ["-m", "runner", "validate", "--split", "dev"]),
        "2": ("Run the perfect control", ["-m", "runner", "controls", "--agent", "perfect", "--workers", "4"]),
        "3": ("Run the inactive control", ["-m", "runner", "controls", "--agent", "do-nothing", "--workers", "4"]),
        "4": ("Run ten offline text smokes", ["-m", "runner", "smoke"]),
        "5": ("Run offline audio smokes", ["-m", "runner", "smoke", "--mode", "audio"]),
        "6": ("Rebuild the example report", ["-m", "reports", "--input", "results/examples", "--output", ".work/example-report"]),
        "7": ("Resume the frozen dev audio run with live services", ["-m", "runner", "measure", "--split", "dev",
                                                                          "--mode", "audio", "--workers", "4", "--live"]),
    }
    for key, (label, _) in choices.items():
        print(f"{key}. {label}")
    print("8. Resume frozen dev text, audio and serial calls")
    print("9. Run or resume both frozen held-out versions together (live, operator only)")
    print("10. Import a completed paired held-out study (operator only)")
    print("11. List the 20 dev scripts for the G2 review")
    key = input("Choose a number, or press Enter to close. ").strip()
    if not key:
        return 0
    if key == "8":
        version = input("Frozen agent version [v0/v1]: ").strip()
        steps = list(commands(ROOT, version))
        until = input("Stop admitting new calls at (ISO timestamp with UTC offset, or Enter): ").strip()
        if until:
            for command in steps:
                command.extend(["--stop-at", until])
        python, env = bootstrap(voice=True)
        for command in steps:
            result = subprocess.run([python, *command], cwd=ROOT, env=env)
            if result.returncode:
                return result.returncode
        return 0
    if key in {"9", "10"}:
        args = ["-m", "runner.paired", "run" if key == "9" else "import"]
        for flag, label in (("--v0-checkout","Separate v0-frozen checkout"), ("--pack","External caller folder"),
                            ("--cache","Prepared external caller cache"), ("--out","External paired batch folder")):
            value = input(f"{label}: ").strip().strip('"')
            if not value:
                return 1
            args.extend([flag, value])
        if key == "9":
            args += ["--live", "--workers", "4"]
            until = input("Stop admitting new calls at (ISO timestamp with UTC offset, or Enter): ").strip()
            if until:
                args += ["--stop-at", until]
        python, env = bootstrap(voice=key == "9")
        return subprocess.run([python, *args], cwd=ROOT, env=env).returncode
    if key == "11":
        python, env = bootstrap(voice=False)
        return subprocess.run([python, "-m", "runner", "review-sample"], cwd=ROOT, env=env).returncode
    if key not in choices:
        print("Unknown selection.")
        return 1
    python, env = bootstrap(voice=key in {"5", "7"}, reports=key == "6")
    return subprocess.run([python, *choices[key][1]], cwd=ROOT, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
