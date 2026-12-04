"""Owner-only counterbalanced held-out study, after both agent freezes."""
import argparse
from contextlib import ExitStack, closing
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from agent.model import MODEL_ID, ModelError
from runner.awake import cutoff, keep_awake
from runner.budget import Bound, BudgetExceeded, Caps, MeteredAudioFailure, atomic_lines, ceiling
from runner.calls import outcome_group, text_call
from runner.journal import run_batch, run_lock
from runner.packaudit import inspect_folder
from runner.plan import ASSIGNMENT_SEED, digest_files, frozen_code, matrix, require_freeze

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "heldout-interleave-v1"
VALID_CONDITIONS = ("text", "clean", "noise_codec", "noise", "codec")


def parse_conditions(raw, *, audio_only=False):
    if raw is None:
        selected = None
    elif isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        if not items:
            raise ValueError("Specify at least one paired condition")
        selected = tuple(dict.fromkeys(items))
    else:
        items = [str(part).strip() for part in raw if str(part).strip()]
        if not items:
            raise ValueError("Specify at least one paired condition")
        selected = tuple(dict.fromkeys(items))
    if selected is not None:
        if any(condition not in VALID_CONDITIONS for condition in selected):
            raise ValueError("Unknown paired condition")
        if audio_only and "text" in selected:
            raise ValueError("Cannot include text with --audio-only")
    return selected


def paired_jobs(pack, *, audio_only=False, conditions=None):
    selected = parse_conditions(conditions, audio_only=audio_only)
    if not audio_only and selected is None:
        assignments = matrix(pack, "text") + matrix(pack, "audio")
    else:
        modes = ("audio",) if audio_only else ("text", "audio")
        assignments = [job for mode in modes for job in matrix(pack, mode)
                       if selected is None or job[1] in selected]
        if not assignments:
            raise ValueError("No paired assignments match the requested conditions")
    random.Random(ASSIGNMENT_SEED + 5).shuffle(assignments)
    planned = []
    for index, (case, condition, repeat) in enumerate(assignments):
        order = ("v1", "v0") if index % 2 else ("v0", "v1")
        for version in order:
            planned.append(({**case, "_version": version}, condition, repeat))
    return planned


def check_paths(roots, private):
    paths = list(roots.values()) + list(private)
    for index, p in enumerate(paths):
        if any(p.is_relative_to(q) or q.is_relative_to(p) for q in paths[index+1:]):
            raise ValueError("Use disjoint checkout, pack, waveform cache, and batch directories")


def worker_for(roots, cache, out, ledger_path, env, *, host=None):
    bootstrap = "import os,sys;sys.path.insert(0,os.getcwd());from runner.paired_worker import main;sys.exit(main())"
    def work(case, meta):
        version = case["_version"]
        scenario = {k: v for k, v in case.items() if k != "_version"}
        payload = {"scenario": scenario, "meta": meta, "cache": str(cache), "out": str(out), "ledger": str(ledger_path)}
        if host is not None:
            payload["policy_checkout"] = str(roots[version])
        try:
            result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", bootstrap], cwd=host or roots[version],
                                    input=json.dumps(payload).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=2 * meta["caps"]["wall_seconds"] + 50, env=env)
        except subprocess.TimeoutExpired:
            raise TimeoutError("The isolated checkout worker stopped responding") from None
        if result.returncode:
            raise RuntimeError("Frozen worker did not complete")
        try:
            answer = json.loads(result.stdout)
            if "cap_reason" in answer:
                raise BudgetExceeded("Frozen worker reached its ceiling", reason=answer["cap_reason"])
            if "failed_attempt_billing" in answer:
                raise MeteredAudioFailure(answer["failed_attempt_billing"],diagnostic=answer.get("provider_diagnostic"))
            if "provider_diagnostic" in answer:
                raise ModelError("Model request failed",diagnostic=answer["provider_diagnostic"])
            return answer["record"], Bound(**answer["receipt"]) if answer["receipt"] is not None else None
        except (KeyError, json.JSONDecodeError, TypeError):
            raise RuntimeError("Frozen worker supplied no valid receipt") from None
    return work


def run_paired(pack, jobs, config, roots, cache, out, ledger, caps, *, workers, stop_at, env, host=None):
    if not 1 <= workers <= 4:
        raise ValueError("Use one to four total workers")
    for scenario in pack:
        if not text_call(scenario, {}, "perfect")[0]["grade"]["passed"]:
            raise ValueError("Achievability control failed")
        if outcome_group(scenario) == "change" and text_call(scenario, {}, "do-nothing")[0]["grade"]["passed"]:
            raise ValueError("Inactivity control unexpectedly passed a required change")
    from runner.prepare_audio import require_assets
    waveforms = None
    if host:
        from runner.paired_frozen import sealed_wavs
        from tools.live_receipt_funding import plan_sha256
        waveforms = sealed_wavs(pack, cache)
        config = {**config, "caller_audio_sha256": plan_sha256(waveforms)}
    else:
        require_assets(pack, cache)
    def metadata(s):
        version = s["_version"]
        return {"agent_version": version, "frozen_commit": config["frozen_commits"][version],
                **({"case_wavs_sha256": waveforms[s["id"]]} if waveforms else {})}
    def stop():
        return stop_at is not None and datetime.now(timezone.utc) >= stop_at
    with keep_awake(), ExitStack() as locks:
        for root in sorted(set(roots.values()) | ({host} if host else set())):
            locks.enter_context(run_lock(root / ".work/measured-run"))
        return run_batch(out, jobs, config, ledger, worker_for(roots, cache, out, ledger.path, env, host=host),
                         lambda condition: ceiling(audio=condition != "text", caps=caps,model_id=config["model_id"]), workers=workers,
                         stop_requested=stop, job_meta=metadata,
                         progress=lambda n, total: atomic_lines(out / "progress.json",
                                                               [{"terminal": n, "planned": total}]))


def _digest(path):
    with path.open("rb") as stream:
        digest = sha256()
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
        return digest.hexdigest()


def publish_scripts(folder, files, digest):
    if digest_files(files) != digest:
        raise ValueError("The script snapshot differs from the frozen digest")
    folder.mkdir(parents=True, exist_ok=True)
    if folder.resolve() != folder or any((folder / name).resolve().parent != folder for name, _ in files):
        raise ValueError("Unexpected script destination")
    expected = dict(files)
    for existing in folder.glob("*.yaml"):
        if existing.is_symlink() or expected.get(existing.name) != existing.read_bytes():
            raise ValueError("Existing released scripts differ; preserve them for review")
    with TemporaryDirectory(dir=folder.parent, prefix=".paired-scripts-") as temp:
        for name, content in files:
            if Path(name).name != name or not name.endswith(".yaml"):
                raise ValueError("Invalid frozen script filename")
            destination = folder / name
            if not destination.exists():
                source = Path(temp) / name
                source.write_bytes(content)
                source.rename(destination)


def import_completed(out, target, jobs, commits, digest, *, scripts=None, files=(), profile=None, staging=None,billing_ledger=None,
                     waveforms=None):
    journal = (out / ".run.sqlite").resolve(strict=True)
    if journal.parent != out:
        raise ValueError("Unexpected journal location")
    with run_lock(out), closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        run_id, config_json = db.execute("SELECT id,config FROM run").fetchone()
        config = json.loads(config_json)
        count, done = db.execute("SELECT count(*),sum(state='done' AND attempt IN (1,2) AND record IS NOT NULL) FROM jobs").fetchone()
        if (config.get("protocol") != PROTOCOL or config.get("frozen_commits") != commits
                or config.get("pack_sha256") != digest or config.get("origin") != "synthetic"
                or config.get("purpose") != "battery" or not jobs or count != done or count != len(jobs)):
            raise ValueError("Both frozen versions must have a terminal result in every planned slot")
        if profile is not None and any(config.get(k) != profile[k] for k in
                                       ("profile_sha256", "caps", "readback_decision", "model_id", "reasoning_effort")):
            raise ValueError("The finished batch differs from its frozen study profile")
        supported = config.get("paired_model_profile")
        if supported or (profile and profile.get("paired_model_profile")):
            from runner.paired_frozen import job_config, slot_config, verify_record
            from tools.live_receipt_funding import plan_sha256
            if (not profile or supported != profile.get("paired_model_profile")
                    or not waveforms or config.get("caller_audio_sha256") != plan_sha256(waveforms)
                    or any(config.get(k) != v for k, v in job_config(profile).items())):
                raise ValueError("The Luna journal differs from the frozen supported profile")
        from runner.waves import POLICY, verify_archive
        from runner.cap_policy import for_type
        observed_waves = None
        if profile and profile.get("speech_policy")==POLICY:
            if config.get("speech_policy")!=POLICY:
                raise ValueError("Paired journal did not use the frozen billing policy")
            observed_waves = [json.loads(line) for line in (out/"speech-waves.jsonl").read_bytes().splitlines()]
            verify_archive(observed_waves,run_id,profile["profile_sha256"],
                           [(i,c) for i,(_,c,_) in enumerate(jobs) if c!="text"],ledger_path=billing_ledger)
        if profile and config.get("type_cap_policy")!=profile.get("type_cap_policy"):
            raise ValueError("Paired journal cap table differs from the frozen profile")
        def records(stage=None):
            seen = set()
            for row, planned in zip(db.execute("SELECT id,plan,record,attempt FROM jobs ORDER BY id"), jobs, strict=True):
                index, plan, raw, attempt = row
                case, condition, repeat = planned
                record = json.loads(raw)
                version = case["_version"]
                if profile and "type_cap_policy" in profile and (
                    record.get("cap_table_sha256")!=profile["type_cap_policy"]["table_sha256"]
                    or record.get("caps")!=asdict(for_type(profile,case.get("type")))):
                    raise ValueError("Paired slot used an incorrect scenario-type envelope")
                if (json.loads(plan) != [case, condition, repeat]
                        or record.get("call_id") != f"{run_id}-{index+1}" or record.get("attempt") != attempt
                        or record.get("origin") != config["origin"] or record.get("purpose") != config["purpose"]
                        or "passed" not in record.get("grade", {})
                        or record.get("frozen_commit") != commits[version]
                        or [record.get(k) for k in ("agent_version","split","scenario_id","condition","repeat")]
                           != [version,case["split"],case["id"],condition,repeat]
                        or not record.get("termination")):
                    raise ValueError("A terminal slot differs from the frozen paired assignment")
                if supported:
                    if (any(record.get(k) != v for k, v in slot_config(profile, case["type"]).items())
                            or record.get("case_wavs_sha256") != waveforms[case["id"]]):
                        raise ValueError("The paired observation differs from its sealed transport or grading contract")
                    amount = verify_record(case, record, seen)
                    if condition == "text":
                        from runner.budget import prepaid_ticket
                        with closing(sqlite3.connect(Path(billing_ledger).resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as ledger_db:
                            paid = ledger_db.execute("SELECT batch,state,llm,reserved_llm,dg,tts FROM spend WHERE ticket=?",
                                                     (prepaid_ticket(record),)).fetchone()
                        cap = ceiling(caps=Caps(**record["caps"]), model_id=profile["model_id"]).llm
                        expected = ("reserved", cap) if amount is None else ("settled", amount)
                        if paid != (run_id, *expected, cap, 0, 0):
                            raise ValueError("The paired text observation differs from its actual prepaid ticket")
                if record.get("audio_path"):
                    expected = f"audio/{record['call_id']}.wav"
                    source = (out / expected).resolve(strict=True)
                    if record["audio_path"] != expected or source != out / expected:
                        raise ValueError("Unexpected recording path")
                    if stage is not None:
                        (stage / "audio").mkdir(exist_ok=True)
                        shutil.copyfile(source, stage / expected)
                yield record
        # Verify the entire frozen assignment in one read transaction before staging any released records.
        for _ in records():
            pass
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = staging or target.parent
        staging.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=staging, prefix=".paired-import-") as temp:
            stage = Path(temp) / "study"
            stage.mkdir()
            atomic_lines(stage / "calls.jsonl", records(stage))
            if observed_waves is not None:
                atomic_lines(stage/"speech-waves.jsonl",observed_waves)
            atomic_lines(stage / "attempts.jsonl",
                         (dict(zip(("job","attempt","reason"), row, strict=True)) for row in
                          db.execute("SELECT id,attempt,reason FROM faults ORDER BY id,attempt")))
            manifest = {"schema": 1, "protocol": PROTOCOL, "frozen_commits": commits, "pack_sha256": digest,
                        "planned": count, "terminal": done, "calls_sha256": _digest(stage / "calls.jsonl")}
            if config.get("audio_only"):
                manifest["audio_only"] = True
            if config.get("conditions") is not None:
                manifest["conditions"] = list(config["conditions"])
            if supported:
                manifest.update(paired_model_profile=supported, profile_sha256=profile["profile_sha256"],
                                shared_runtime_sha256=profile["shared_runtime_sha256"], grader_sha256=profile["grader_sha256"],
                                caller_audio_sha256=config["caller_audio_sha256"])
            if observed_waves is not None:
                manifest["speech_waves_sha256"]=_digest(stage/"speech-waves.jsonl")
            atomic_lines(stage / "paired-complete.json", [manifest])
            if scripts is not None:
                publish_scripts(scripts, files, digest)
            if target.exists():
                for path in stage.rglob("*"):
                    if path.is_file() and _digest(path) != _digest(target / path.relative_to(stage)):
                        raise ValueError("Previously imported evidence differs")
            else:
                stage.rename(target)
        return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run","import"])
    for flag in ("v0-checkout", "pack", "cache", "out"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--luna", action="store_true", help="Use the qualified common Responses runtime for both frozen policies")
    parser.add_argument("--v1-checkout", type=Path, help="Exact v1 policy checkout if the qualified Luna host is separate")
    parser.add_argument("--audio-only", action="store_true", help="Schedule only spoken conditions")
    parser.add_argument("--conditions", help="Comma-separated subset of conditions (e.g. clean,noise_codec)")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--stop-at", type=cutoff)
    args = parser.parse_args()
    roots = {"v0": args.v0_checkout.resolve(), "v1": (args.v1_checkout or ROOT).resolve()}
    pack_path, cache, out = (p.resolve() for p in (args.pack, args.cache, args.out))
    try:
        selected_conditions = parse_conditions(args.conditions, audio_only=args.audio_only)
        check_paths(roots, (pack_path, cache, out))
        if (args.action == "run") != args.live or not 1 <= args.workers <= 4:
            raise ValueError("Use --live only to run one to four workers")
        luna = None
        if args.luna:
            from runner.paired_frozen import committed_profile, compatible_checkout, credit_ledger, job_config, sealed_wavs
            luna = committed_profile(ROOT)
            if ROOT not in roots.values():
                check_paths({"host": ROOT}, (pack_path, cache, out))
        elif args.v1_checkout:
            raise ValueError("An external runtime is available only for the supported Luna profile")
        commits = {v: frozen_code(root, v, exact_head=(args.action == "run" or v == "v0"))
                   for v, root in roots.items()}
        # Both roots must resolve the same baseline commit, even when supplied as separate clones.
        baseline = subprocess.check_output(["git","-C",str(roots["v1"]),"rev-parse","v0-frozen^{commit}"], stderr=subprocess.DEVNULL)
        if baseline.decode().strip() != commits["v0"]:
            raise ValueError("Frozen checkouts disagree on the baseline")
        if luna:
            for version, checkout in roots.items():
                compatible_checkout(ROOT, checkout, version)
        files, pack, errors = inspect_folder(pack_path)
        if errors:
            raise ValueError("External validation failed")
        digest = digest_files(files)
        for version, root in roots.items():
            require_freeze(root, pack_path, "heldout", version, observed_digest=digest)
        jobs = paired_jobs(sorted(pack, key=lambda s: s["id"]), audio_only=args.audio_only,
                           conditions=selected_conditions)
        if args.action == "import":
            from runner.calibration import study_profile
            release_root = roots["v1"] if luna else ROOT
            with run_lock(release_root / ".work/import-heldout"):
                n = import_completed(out, release_root / "results/released/paired-heldout", jobs, commits, digest,
                                     scripts=release_root / "battery/scenarios/heldout", files=files, profile=luna or study_profile(ROOT),
                                     staging=release_root / ".work/import-staging",billing_ledger=ROOT/"results/.spend.sqlite",
                                     waveforms=sealed_wavs(pack, cache) if luna else None)
            print(f"imported={n}")
            return 0
        from runner.__main__ import key_from_local, project_ledger
        from runner.calibration import recorded_decision, study_profile
        from runner.budget import Caps
        from agent.model import require_current_live_model
        profile = luna or study_profile(ROOT)
        # Frozen workers predate the current provider policy. Check here before
        # passing credentials or reserving a paid wave in either checkout.
        require_current_live_model(profile["model_id"])
        caps = Caps(**profile["caps"])
        identity = profile["profile_sha256"]
        if not luna and any(study_profile(path)["profile_sha256"] != identity for path in roots.values()):
            raise ValueError("Frozen workers must share the accepted calibration profile")
        config = {"protocol": PROTOCOL, "purpose":"battery", "origin":"synthetic", "model_id":profile["model_id"],
                  "frozen_commits":commits, "pack_sha256":digest, "caps":asdict(caps),
                  "profile_sha256":identity,
                  "reservation_wave_size":profile["reservation_wave_size"],
                  "reasoning_effort":profile["reasoning_effort"], "readback_decision": profile["readback_decision"] if luna else recorded_decision(ROOT)}
        if args.audio_only:
            config["audio_only"] = True
        if selected_conditions is not None:
            config["conditions"] = list(selected_conditions)
        if luna:
            config.update(job_config(luna))
        from runner.waves import POLICY
        if profile.get("speech_policy")==POLICY:
            config["speech_policy"] = POLICY
        if "type_cap_policy" in profile:
            config["type_cap_policy"] = profile["type_cap_policy"]
        ledger = credit_ledger(luna) if luna else project_ledger()
        env = {**os.environ, **{k:key_from_local(k) for k in ("OPENAI_API_KEY","DEEPGRAM_API_KEY")}}
        n = run_paired(pack, jobs, config, roots, cache, out, ledger, caps,
                       workers=args.workers, stop_at=args.stop_at, env=env, host=ROOT if luna else None)
        atomic_lines(out / "progress.json", [{"terminal":n, "planned":len(jobs)}])
        if n != len(jobs):
            return 75
        print("done")
        return 0
    except Exception:
        print("Paired study did not complete. Check the frozen checkouts, private paths, controls and budget.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
