"""Owner-only dispatch of both frozen policies through the same qualified Luna evaluation runtime."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

from runner.budget import Bound, Caps, atomic_lines, ceiling
from runner.calls import outcome_group, regrade, text_call
from runner.journal import run_batch, run_lock
from runner.paired_profile import BASELINE_FILES, ROOT, file_sha
from runner.paired_qualification import FIELDS, PIN, frozen_profile, model_amount
from tools.live_receipt_funding import check, plan_sha256


def sealed_wavs(pack, directory):
    from battery.audio.cache import SpeechCache
    from battery.scenario import audio_nodes
    from runner.prepare_audio import CachedOpenAIVoice, request_for
    cache = SpeechCache(directory, CachedOpenAIVoice())
    result = {}
    for case in pack:
        files = {}
        for node_id, node in audio_nodes(case).items():
            asset = cache.find(request_for(case, node))
            check(asset is not None, "The matched comparison requires the complete sealed caller cache")
            files[node_id] = asset.manifest["wav_sha256"]
        result[case["id"]] = files
    return result


def policy_inputs(root, version):
    files = set(BASELINE_FILES)
    # The simulator, tool schemas, caller and state grader must also match the common evaluation host.
    for folder in ("bank", "battery/grader", "battery/controls"):
        files.update(p.relative_to(root).as_posix() for p in (root / folder).rglob("*.py"))
    files.update(p.relative_to(root).as_posix() for p in (root / "bank/policies").glob("POL-*.md"))
    files.update(("bank/otp_codes.json", "battery/schema.py", "battery/scenario.py", "battery/truth.py",
                  "battery/otp_script.py", "agent/__init__.py"))
    if version == "v1":
        # v1 may import helper modules outside its main file. Verify the entire evaluated policy surface.
        files.update(p.relative_to(root).as_posix() for p in (root / "agent").glob("*.py")
                     if p.name != "model.py")
        files.update(p.relative_to(root).as_posix() for p in (root / "agent/v1").rglob("*.py"))
        files.add("agent/voice/local_dob.py")
    return {name: file_sha(root / name) for name in sorted(files)}


def compatible_checkout(host, checkout, version):
    check(policy_inputs(host, version) == policy_inputs(checkout, version),
          f"Frozen {version} policy, bank or grading inputs differ from the qualified evaluation host")


def committed_profile(host):
    profile = frozen_profile(host)
    raw = subprocess.run(["git", "-C", str(host), "show", f"HEAD:{PIN.as_posix()}"], capture_output=True)
    check(raw.returncode == 0 and json.loads(raw.stdout) == profile, "Commit the owner-accepted Luna profile before measured runs")
    return profile


def job_config(profile):
    return {**{k: profile[k] for k in FIELDS}, **{k: profile[k] for k in
            ("caps", "profile_sha256", "shared_runtime_sha256", "speech_policy", "paired_luna_acoustic_pilot",
             "reservation_wave_size", "type_cap_policy")}, "purpose": "battery", "origin": "synthetic"}


def slot_config(profile, kind):
    from runner.cap_policy import for_type
    config = job_config(profile)
    policy = config.pop("type_cap_policy")
    return {**config, "caps": asdict(for_type(profile, kind)), "cap_table_sha256": policy["table_sha256"]}


def verify_record(case, record, seen):
    transport = "text" if record["condition"] == "text" else "direct_pcm"
    check(record.get("transport") == transport, "Unexpected paired transport")
    if record["termination"] == "infrastructure":
        check(record["grade"]["passed"] is None, "Infrastructure is an explicit exclusion")
        return None
    if record.get("expected") is None and record["termination"] == "cost_envelope":
        check(record["grade"] == regrade(record), "Recorded cost-envelope grade differs")
        return None
    check(record.get("expected") == case["expected"] and record.get("grade") == regrade(record),
          "Received pair differs from the original script or common grader")
    if transport == "direct_pcm":
        files = record.get("case_wavs_sha256")
        check(isinstance(files, dict) and files and isinstance(record.get("audio_sources"), list)
              and all(a["node"] in files and a.get("source_wav_sha256") == files[a["node"]] for a in record["audio_sources"]),
              "The observed caller audio differs from the matched frozen input")
    amount = model_amount(record, seen)
    check(record.get("llm_nusd") == amount, "Recorded LLM debit differs from the underlying Responses receipts")
    return amount


def perform(payload):
    from runner.paired_worker import worker_slot
    from runner.plan import frozen_code
    from runner.budget import require_prepaid
    import os
    case, meta = payload["scenario"], payload["meta"]
    version, checkout = meta["agent_version"], Path(payload["policy_checkout"]).resolve()
    check(ROOT == Path.cwd().resolve() and frozen_code(checkout, version, exact_head=True) == meta["frozen_commit"],
          "Frozen policy checkout differs")
    profile = committed_profile(ROOT)
    check(all(meta.get(k) == v for k, v in slot_config(profile, case["type"]).items()),
          "Prepaid slot differs from the accepted Luna profile or scenario-type cap")
    compatible_checkout(ROOT, checkout, version)
    audio = meta["condition"] != "text"
    if audio:
        check(sealed_wavs([case], payload["cache"])[case["id"]] == meta.get("case_wavs_sha256"),
              "Frozen caller WAVs changed before dispatch")
    ledger = require_prepaid(payload["ledger"], meta, audio=audio, reasoning_effort="none")
    with worker_slot(ledger, meta["caps"]["wall_seconds"] + 5):
        started = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        if audio:
            from agent.voice.battery import audio_call
            row, receipt = audio_call(case, meta, live=True, openai_key=os.environ["OPENAI_API_KEY"],
                                      deepgram_key=os.environ["DEEPGRAM_API_KEY"], ledger=ledger,
                                      cache_dir=payload["cache"], output_dir=payload["out"])
        else:
            row, receipt = text_call(case, meta, "live", os.environ["OPENAI_API_KEY"], ledger=ledger,
                                     provider_api="responses", reasoning_effort="none")
        amount = model_amount(row, set())
        if amount is not None:
            check((row.get("llm_nusd") if audio else receipt.llm if receipt else None) == amount,
                  "Paired model metering and Responses usage disagree")
        row.update(llm_nusd=amount, paired_started_utc=started,
                   paired_finished_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
        verify_record(case, row, set())
        return row, None if audio or amount is None else Bound(llm=amount)


def credit_ledger(profile):
    from runner.__main__ import project_ledger
    from runner.budget import USD
    from web.check_receipt_model_journey import CANONICAL_ROOT
    check(ROOT == CANONICAL_ROOT.resolve() and (ROOT / "results/.spend.sqlite").is_file()
          and json.loads((ROOT / "results/local/limits.json").read_bytes()).get("credit_only") is True,
          "Measured Luna calls require the designated canonical credit-only ledger")
    ledger = project_ledger()
    check(0 < ledger.caps[2] <= 72 * USD and 0 < (ledger.dg_source_cap or 0) <= 190 * USD
          and ledger.posted_pilot(profile["paired_luna_acoustic_pilot"]) == profile["posted_pilot"],
          "Verify the accepted acoustic pilot and remaining credit in the project ledger")
    return ledger


def dev(args, profile):
    from battery.scenario import load_pack
    from runner.paired import worker_for
    from runner.plan import check_pack, corpus_digest, frozen_code, matrix, require_freeze
    from runner.awake import keep_awake
    version = args.version
    checkout = args.checkout.resolve()
    commit = frozen_code(checkout, version, exact_head=True)
    compatible_checkout(ROOT, checkout, version)
    directory = checkout / "battery/scenarios/dev"
    require_freeze(checkout, directory, "dev", version)
    pack = load_pack(directory, "dev")
    check_pack(pack, "dev")
    check(1 <= args.workers <= 4, "One to four paid workers required")
    for case in pack:
        check(text_call(case, {}, "perfect")[0]["grade"]["passed"], "Public control failed")
        if outcome_group(case) == "change":
            check(not text_call(case, {}, "do-nothing")[0]["grade"]["passed"], "Inactivity control passed")
    jobs = [({**s, "_version": version}, c, r) for s, c, r in matrix(pack, args.mode)]
    waves = None
    if args.mode == "audio":
        check(args.cache is not None, "Original frozen development caller cache required")
        waves = sealed_wavs(pack, args.cache)
    config = {**job_config(profile), "agent_version": version, "frozen_commit": commit,
              "pack_sha256": corpus_digest(directory)}
    if waves:
        config["caller_audio_sha256"] = plan_sha256(waves)
    out = ROOT / "results/local" / f"battery-dev-luna-{version}-{args.mode}"
    ledger = credit_ledger(profile)
    from runner.__main__ import key_from_local
    import os
    keys = {"OPENAI_API_KEY": key_from_local("OPENAI_API_KEY")}
    if args.mode == "audio":
        keys["DEEPGRAM_API_KEY"] = key_from_local("DEEPGRAM_API_KEY")
    caps = Caps(**profile["caps"])
    with run_lock(ROOT / ".work/measured-run"), keep_awake():
        execute = worker_for({version: checkout}, args.cache or out, out, ledger.path, {**os.environ, **keys}, host=ROOT)
        count = run_batch(out, jobs, config, ledger, execute, lambda condition: ceiling(condition != "text", caps=caps,
                          model_id=profile["model_id"]), workers=args.workers,
                          job_meta=lambda case: {"case_wavs_sha256": waves[case["id"]]} if waves else {},
                          stop_requested=lambda: bool(args.stop_at and datetime.now(timezone.utc) >= args.stop_at))
    return 0 if count == len(jobs) else 75


def main(argv=None):
    from runner.awake import cutoff
    from runner.plan import _registered_digests
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status")
    cmd = sub.add_parser("dev")
    cmd.add_argument("--version", choices=("v0", "v1"), required=True)
    cmd.add_argument("--checkout", required=True, type=Path)
    cmd.add_argument("--mode", choices=("text", "audio"), required=True)
    cmd.add_argument("--cache", type=Path)
    cmd.add_argument("--workers", type=int, default=1)
    cmd.add_argument("--stop-at", type=cutoff)
    cmd.add_argument("--live", action="store_true", required=True)
    args = parser.parse_args(argv)
    if args.action == "status":
        try:
            _registered_digests((ROOT / "battery/FREEZE.md").read_text(encoding="utf8"))
            digests = True
        except ValueError:
            digests = False
        tags = {v: subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"refs/tags/{v}-frozen"],
                                  capture_output=True).returncode == 0 for v in ("v0", "v1")}
        qualified = (ROOT / PIN).is_file()
        if qualified:
            committed_profile(ROOT)
        print(json.dumps({"local_model_qualification_pinned": qualified,
                          "owner_registered_both_corpus_digests": digests, "owner_freeze_tags": tags}))
        return 0
    return dev(args, committed_profile(ROOT))


if __name__ == "__main__":
    raise SystemExit(main())
