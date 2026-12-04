"""Build the owner's resumable, sequential launch queue. This module never opens a scenario."""

def commands(root, version, workers=4):
    if version not in {"v0", "v1"} or not 1 <= workers <= 4:
        raise ValueError("Choose the frozen dev agent and one to four total workers")
    modes = ("text", "audio", "serial") if version == "v0" else ("audio", "text", "serial")
    for mode in modes:
        yield ["-m", "runner", "measure", "--split", "dev", "--mode", mode, "--agent-version", version,
               "--workers", str(1 if mode == "serial" else workers), "--live"]
