"""Operator entry points. All commands default to offline operation."""

import argparse
from datetime import datetime, timezone
from dataclasses import asdict
from collections import Counter
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
import json
import os
import sys

from agent import MODEL_ID
from battery.scenario import load_pack
from runner.budget import Bound, Caps, Ledger, ceiling, dollars
from agent.model import reasoning_effort_for
from runner.awake import cutoff, keep_awake
from runner.calls import agent_class_for, outcome_group, regrade, text_call
from runner.journal import run_batch, run_lock
from runner.plan import check_pack, corpus_digest, matrix, panel, parity_cases, require_freeze, ASSIGNMENT_SEED

ROOT = Path(__file__).resolve().parents[1]


def key_from_local(name):
    value = os.environ.get(name)
    if not value and (ROOT / ".env").is_file():
        for line in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines():
            key, sep, candidate = line.partition("=")
            if sep and key.strip() == name:
                value = candidate.strip().strip("'\"")
                break
    if not value:
        raise ValueError(f"Missing {name} in the local environment")
    return value


def project_ledger(*, calibration=False):
    directory = ROOT / "results"
    local = directory / "local/limits.json"
    spec = json.loads(local.read_text(encoding="utf-8")) if local.exists() else {}
    known = {"llm_cap", "dg_cap", "openai_cap", "caller_cap", "dg_source_cap", "credit_only"}
    if not isinstance(spec, dict) or spec.keys() - known:
        raise ValueError("Unknown local source cap")
    verified = spec.pop("credit_only",False) is True
    # Live source limits require owner's grant and disabled-cash confirmation.
    spec["openai_cap"] = spec.get("openai_cap",0) if verified else 0
    spec["dg_source_cap"] = spec.get("dg_source_cap",spec.get("dg_cap",0)) if verified else 0
    return Ledger(directory, calibration=calibration, **{k: dollars(v) for k, v in spec.items()})


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    subs = p.add_subparsers(dest="command", required=True)
    for name in ("validate", "smoke", "controls", "measure", "freeze-digest", "prepare-audio", "review-sample"):
        cmd = subs.add_parser(name)
        cmd.add_argument("--split", choices=["dev", "smoke", "heldout"], default="smoke" if name == "smoke" else "dev")
        cmd.add_argument("--pack", type=Path)
        if name in {"measure", "controls", "smoke"}:
            cmd.add_argument("--out", type=Path)
            cmd.add_argument("--workers", type=int, default=None if name == "measure" else 1)
        if name in {"smoke", "measure"}:
            cmd.add_argument("--live", action="store_true", help="Enable metered services after the offline burst")
            modes = ["text", "audio", "serial", "sentinel"] if name == "measure" else ["text", "audio"]
            cmd.add_argument("--mode", choices=modes, default="text")
        if name == "measure":
            cmd.add_argument("--agent-version", choices=["v0", "v1"], default="v0")
            cmd.add_argument("--stop-at", type=cutoff, help="Stop starting new calls at an ISO time with UTC offset")
        if name in {"smoke", "measure", "prepare-audio"}:
            cmd.add_argument("--cache", type=Path)
        if name == "prepare-audio":
            cmd.add_argument("--agent-version", choices=["v0", "v1"], default="v0")
            cmd.add_argument("--workers", type=int, default=1)
            cmd.add_argument("--live", action="store_true")
        if name == "controls":
            cmd.add_argument("--agent", choices=["perfect", "do-nothing"], required=True)
    rg = subs.add_parser("regrade")
    rg.add_argument("records", type=Path)
    return p


def main(args):
    if args.command == "regrade":
        if not args.records.resolve().is_relative_to(ROOT):
            raise ValueError("Re-grade project evidence from inside the checkout")
        rows = [json.loads(line) for line in args.records.read_text(encoding="utf8").splitlines() if line.strip()]
        eligible = [r for r in rows if r.get("termination") != "infrastructure"]
        mismatched = sum(regrade(r) != r["grade"] for r in eligible)
        print(f"records={len(rows)} regraded={len(eligible)} disagreements={mismatched}")
        return int(bool(mismatched))
    split = args.split
    private = split == "heldout"
    if args.command == "review-sample" and split != "dev":
        raise ValueError("The owner review sample uses the development pack")
    if private and args.command == "measure":
        raise ValueError("Both held-out versions must use the paired operator command")
    if args.command == "measure":
        if args.workers is None:
            args.workers = 1 if args.mode == "serial" else 4
        if not 1 <= args.workers <= 4:
            raise ValueError("A measured batch supports one to four total workers")
    if private and not args.pack:
        raise ValueError("Operator must supply the external pack")
    directory = (args.pack or ROOT / "battery/scenarios" / split).resolve()
    if private and (directory.is_relative_to(ROOT) or not directory.is_dir()):
        raise ValueError("Use the external operator folder")
    if not private and args.pack and args.command in {"smoke", "controls", "validate"} and directory.is_relative_to(ROOT / "battery/scenarios/heldout"):
        raise ValueError("Incorrect split path")
    pack = load_pack(directory, split)
    if args.command == "review-sample":
        chosen = panel(pack, 20, ASSIGNMENT_SEED + 2)
        for s in pack:
            if s["id"] in chosen:
                print(f"{s['type']:12} {s['id']}.yaml")
        return 0
    if args.command == "validate":
        print(f"valid={len(pack)}")
        return 0
    if args.command == "freeze-digest":
        if split == "smoke":
            raise ValueError("Smoke fixtures are outside the corpus freeze")
        check_pack(pack, split)
        print(corpus_digest(directory))
        return 0
    cache = getattr(args, "cache", None) or ROOT / ".work/caller-audio" / split
    needs_external_audio = args.command == "prepare-audio" or (
        args.command == "measure" and args.mode != "text")
    if private and needs_external_audio and (
            cache.resolve().is_relative_to(ROOT) or cache.resolve().is_relative_to(directory)):
        raise ValueError("Supply a separate external cache folder for this split")
    if args.command == "prepare-audio":
        from runner.prepare_audio import prepare
        if args.live and split != "smoke":
            require_freeze(ROOT, directory, split, args.agent_version)
        count = prepare(pack, cache, project_ledger(calibration=args.live and split=="smoke"), key=key_from_local("OPENAI_API_KEY") if args.live else None,
                        workers=args.workers)
        print(f"assets={count}")
        return 0
    if private and (not args.out or args.out.resolve().is_relative_to(ROOT)
                    or args.out.resolve().is_relative_to(directory)):
        raise ValueError("External output must be separate from the checkout and the pack")
    is_measured = args.command == "measure"
    is_control = args.command == "controls"
    live = getattr(args, "live", False)
    if is_measured:
        if split not in {"dev", "heldout"} or not live:
            raise ValueError("Measured trials require an approved split, a freeze and --live")
        check_pack(pack, split)
        require_freeze(ROOT, directory, split, args.agent_version)
    elif not is_control and split != "smoke":
        raise ValueError("Smoke runs accept smoke fixtures only")
    service = args.agent if is_control else "live" if live else "fake"
    mode = getattr(args, "mode", "text")
    if mode == "serial" and (split != "dev" or args.workers != 1):
        raise ValueError("Serial latency uses a single worker on the designated dev panel")
    if mode == "serial" and not is_measured:
        raise ValueError("Serial timing is a separate frozen study panel")
    if mode == "sentinel" and (split != "dev" or args.agent_version != "v0"):
        raise ValueError("Cross-night sentinels use the frozen dev v0")
    jobs = matrix(pack, mode if is_measured else "once")
    if mode == "audio" and not is_measured:
        jobs = [(s, "clean", 1) for s in pack]
    purpose = "control" if is_control else mode if mode in {"serial","sentinel"} else "battery" if is_measured else "smoke"
    origin = "control" if is_control else "synthetic" if live else "fake"
    version = getattr(args, "agent_version", "v0")
    if not is_control:
        agent_class_for(version)
    if mode == "serial":
        from agent.voice.serial import validate_serial_setup
        validate_serial_setup()
    out = (args.out or ROOT / "results/local" / f"{purpose}-{split}-{service}-{mode}-{version}").resolve()
    if not private and not out.is_relative_to(ROOT):
        raise ValueError("Use a local output folder in this checkout")
    if is_measured:
        for s in pack:
            meta = {"agent_version":"perfect", "condition":"text", "repeat":1, "origin":"control",
                    "purpose":"control", "call_id":"preflight"}
            ok = text_call(s, meta, "perfect")[0]["grade"]["passed"]
            if not ok or (outcome_group(s) == "change" and text_call(s, meta, "do-nothing")[0]["grade"]["passed"]):
                raise ValueError("Control preflight failed; stop before reserving measured calls")
    if live and mode != "text":
        from runner.prepare_audio import require_assets
        require_assets(pack, cache)
    key = key_from_local("OPENAI_API_KEY") if live else None
    dg_key = key_from_local("DEEPGRAM_API_KEY") if live and mode != "text" else None
    ledger = project_ledger(calibration=live and not is_measured)
    config = {"origin": origin, "purpose": purpose, "agent_version": args.agent if is_control else version,
              "model_id": MODEL_ID if live else "scripted-text-v1" if not is_control else service}
    caps = Caps()
    if live:
        from runner.calibration import recorded_decision
        config["readback_decision"] = recorded_decision(ROOT)
        if is_measured:
            from runner.calibration import study_profile
            profile = study_profile(ROOT)
            caps = Caps(**profile["caps"])
            if "type_cap_policy" in profile:
                config["type_cap_policy"] = profile["type_cap_policy"]
            config.update({k:profile[k] for k in ("model_id","profile_sha256","reservation_wave_size")})
            from runner.waves import POLICY
            if profile.get("speech_policy")==POLICY:
                config["speech_policy"] = POLICY
        config.update(caps=asdict(caps), reasoning_effort=reasoning_effort_for(config["model_id"]))
    paired_browser_ids = parity_cases(pack) if is_measured and split == "dev" and mode in {"serial","audio"} else set()
    def work(scenario, meta):
        if paired_browser_ids:
            meta["parity_panel"] = scenario["id"] in paired_browser_ids and meta["repeat"] == 1 and meta["condition"] == "clean"
        if meta["condition"] != "text":
            if mode == "serial":
                from agent.voice.serial import browser_call as audio_call
            else:
                from agent.voice.battery import audio_call
            return audio_call(scenario, meta, live=live, openai_key=key, deepgram_key=dg_key,
                              ledger=ledger, output_dir=out, cache_dir=cache)
        return text_call(scenario, meta, service, key, ledger=ledger)
    def progress(n, total):
        if not private:
            print(f"{n}/{total}", flush=True)
    # Keep a second CLI batch from contaminating the dedicated serial timing panel.
    with (keep_awake() if is_measured else nullcontext()), (run_lock(ROOT / ".work/measured-run") if is_measured else nullcontext()):
        total_done = run_batch(out, jobs, config, ledger, work, (lambda c: ceiling(audio=c != "text", caps=caps,
                              model_id=config["model_id"])) if live else lambda c: Bound(),
                  workers=args.workers, progress=progress,
                  stop_requested=(lambda: datetime.now(timezone.utc) >= args.stop_at) if getattr(args, "stop_at", None) else None)
    if total_done < len(jobs):
        print(f"terminal={total_done}/{len(jobs)}")
        return 75
    with (out / "calls.jsonl").open(encoding="utf8") as records:
        summary = Counter()
        private_issues = []
        for line in records:
            record = json.loads(line)
            if private and is_control:
                from runner.packaudit import control_issue
                issue = control_issue(record, service)
                if issue:
                    private_issues.append(issue)
            group = record.get("group", "infrastructure")
            summary["count"] += 1
            summary["passed"] += record["grade"]["passed"] is True
            summary["excluded"] += record["grade"]["passed"] is None
            summary[f"{group}_count"] += 1
            summary[f"{group}_passed"] += record["grade"]["passed"] is True
    if private and is_control:
        from runner.budget import atomic_lines
        atomic_lines(directory / f"voice-battery-{service}-errors.jsonl", private_issues)
    if not private or is_control:
        print(" ".join(f"{k}={v}" for k, v in sorted(summary.items())))
    if is_control:
        return int(bool(summary["excluded"] or
                        (summary["passed"] != summary["count"] if service == "perfect" else summary["change_passed"] != 0)))
    return int(bool(summary["excluded"]))


def entry():
    args = parser().parse_args()
    private = getattr(args, "split", None) == "heldout"
    if private:
        # Suppress library logs, scenario names/arguments and exception details for all operator actions.
        import io
        output = io.StringIO()
        try:
            with open(os.devnull, "w") as sink, redirect_stderr(sink), redirect_stdout(output):
                outcome = main(args)
        except Exception:
            print("operator check failed; review local setup", file=sys.stderr)
            return 1
        if args.command in {"freeze-digest", "validate", "controls"}:
            line = output.getvalue().strip().splitlines()[-1]
            if args.command == "controls":
                counts = dict(x.split("=") for x in line.split())
                if args.agent == "perfect":
                    print(f"{counts['passed']}/{counts['count']}")
                else:
                    print(f"{counts.get('change_passed', '0')}/{counts.get('change_count', '0')}")
            else:
                print(line)
        else:
            print("done")
        return outcome
    try:
        return main(args)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(entry())
