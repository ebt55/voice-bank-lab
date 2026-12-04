"""Optional public direct-PCM sizing check using the existing approved type caps."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean
import sys
from time import monotonic, sleep
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from agent.voice import battery as voice
from battery.audio.conditions import apply_condition
from battery.audio.pcm import PCM, resample
from battery.audio.speech_text import normalize_caller_text
from battery.scenario import audio_nodes, load_scenario
from runner import __main__ as operator, deepgram_billing as billing
from runner.budget import Bound, MeteredAudioFailure, atomic_lines, ceiling, prepaid_ticket
from runner.cap_policy import for_type
from runner.calls import regrade
from runner.journal import run_lock
from runner.paired_profile import model_contract
from runner.paired_qualification import model_amount
from runner.paired_resource_decision import resource_proposal
from runner.speech_lease import project_lock
from runner.v2_eval import v2_audio_call
from runner.waves import _posted_pilot, balance_amount
from tools.browser_aura_funding import _speech_key
from tools.live_receipt_funding import check, plan_sha256, read
from tools import public_identity_clarifications as recovery
from tools.public_release_qualification import (PREFIX, ROOT, arm_identity, batch_id, bound_plan, check_funding,
                                                check_runtime_checkout, existing_ledger, local_journal, root_commit, text_excerpt)
from tools.receipt_browser_speech import VOICE, synthesize


PUBLIC_CASES = {
    "single": ("dev", "dev-single-spread-maple-purchase"),
    "multi": ("dev", "dev-multi-balance-then-freeze"),
    "policy": ("smoke", "smoke-policy-retrieve-emi-fee-policy"),
    "refusal": ("smoke", "smoke-refusal-specialist-without-account-access"),
    "correction": ("dev", "dev-correction-emi-replace-six-with-twelve"),
    "barge": ("smoke", "smoke-barge-replace-confirmation-after-interruption"),
    "hinglish": ("dev", "dev-hinglish-clear-the-existing-emi"),
}
HINGLISH_SIZING_CASES = (PUBLIC_CASES["hinglish"][1], "dev-hinglish-installment-payoff-today")
HINGLISH_REPEATS = (1, 2)
# The measured 28-call clarification R1 input manifest and its original payoff entry.
HINGLISH_R1_AUDIO_MANIFEST = "2d33bdc7b7acccad73bd7c468f756a131392b1741f9bddc2a76d03147f705d22"
HINGLISH_R1_PAYOFF_AUDIO = "40a288f11ecd6ec82bacf9ebb612410b3c1d29425218d12cdc093148dd876cec"
# The settled 16-call sizing plan, its complete audio manifest and its matched design.
HINGLISH_SIZING_PLAN_SHA256 = "649181c94667c8ca919839733b0037d72b7a17dba400d109e0963734b8ebf4cc"
HINGLISH_SIZING_AUDIO_MANIFEST = "f726742cc2a0525a927918084d8f0c62b370373beda81203b37f539755e54117"
HINGLISH_SIZING_DESIGN_SHA256 = "20cd3c0698cb0ad3cefaef59bc3b05d784fa4705a19e8666b7c73d63e2e1f6a1"
CONDITIONS = ("clean", "noise_codec")
WORKERS = 4


def cases(*, hinglish_sizing=False):
    selected = ([("hinglish", ("dev", identifier)) for identifier in HINGLISH_SIZING_CASES]
                if hinglish_sizing else PUBLIC_CASES.items())
    result = {}
    for kind, (split, identifier) in selected:
        script = load_scenario(ROOT / "battery/scenarios" / split / (identifier + ".yaml"))
        check((script["id"], script["split"], script["type"]) == (identifier, split, kind), "Unexpected public sizing script")
        result[identifier] = script
    return result


def check_hinglish_cases(scripts):
    check(tuple(scripts) == HINGLISH_SIZING_CASES and all(
        (script["id"], script["split"], script["type"], script["calling_from"]) == (identifier, "dev", "hinglish", "registered")
        for identifier, script in scripts.items()), "Expected the two fixed registered-line Hinglish sizing scripts")


def r1_payoff_entry(manifest):
    entry = manifest["cases"].get(HINGLISH_SIZING_CASES[0])
    check(entry is not None and plan_sha256(entry) == HINGLISH_R1_PAYOFF_AUDIO,
          "The original Hinglish payoff must preserve its measured R1 recordings")
    return entry


def checked_wavs(folder, nodes, declared):
    check(nodes.keys() == declared.keys(), "Input roster differs from the declared caller profile")
    wavs = {}
    for key, node in nodes.items():
        path = folder / (key + ".wav")
        check(path.is_file(), "A direct input WAV is missing")
        wav = path.read_bytes()
        item = declared[key]
        check(item["normalized_text"] == normalize_caller_text(node["say"])
              and item["source_wav_sha256"] == sha256(wav).hexdigest(), "Direct input bytes differ from admission")
        wavs[key] = wav
    return wavs


def prepare(inputs, scripts, *, reuse=None, hinglish_sizing=False):
    if hinglish_sizing:
        check_hinglish_cases(scripts)
        check(reuse is not None and (reuse / "manifest.json").is_file(), "Hinglish sizing requires the measured R1 input manifest")
    profile = recovery.SIZING_PROFILE if hinglish_sizing else (recovery.PROFILE if reuse is not None else False)
    reused = {}
    if reuse is not None:
        check(inputs.resolve() != reuse.resolve(), "Choose a new folder for the prepared inputs")
        prior = read(reuse / "manifest.json")
        if hinglish_sizing:
            check(plan_sha256(prior) == HINGLISH_R1_AUDIO_MANIFEST, "Expected the measured R1 direct-PCM input manifest")
            identifier = HINGLISH_SIZING_CASES[0]
            reused[identifier] = checked_wavs(reuse / identifier, recovery.source_nodes(scripts[identifier], profile), r1_payoff_entry(prior))
        else:
            check(plan_sha256(prior) == recovery.ORIGINAL_AUDIO_MANIFEST, "Expected the original direct-PCM recordings")
            reused = {identifier: checked_wavs(reuse / identifier, audio_nodes(script), prior["cases"][identifier])
                      for identifier, script in scripts.items()}
    files = {}
    for identifier, script in scripts.items():
        folder = inputs / identifier
        folder.mkdir(parents=True, exist_ok=True)
        files[identifier] = {}
        earlier = reused.get(identifier, {})
        for key, node in recovery.source_nodes(script, profile).items():
            text = normalize_caller_text(node["say"])
            path = folder / (key + ".wav")
            if key in earlier:
                wav = earlier[key]
                if path.exists():
                    check(path.read_bytes() == wav, "Existing input differs from the original recording")
                else:
                    path.write_bytes(wav)
            elif hinglish_sizing or not path.is_file():
                audio, _ = synthesize(text, 0)
                wav = audio.wav()
                if path.exists():
                    check(path.read_bytes() == wav, "Existing Hinglish input differs from local synthesis")
                else:
                    path.write_bytes(wav)
            files[identifier][key] = {"normalized_text": text, "source_wav_sha256": sha256(path.read_bytes()).hexdigest()}
    bound_plan(inputs / "manifest.json", {"voice": VOICE, "origin": "Windows System.Speech", "cases": files})


def direct_sources(script, meta, inputs, _live, noise_path, *, rate=voice.INPUT_RATE):
    declaration = read(inputs / "manifest.json")
    node_files = declaration["cases"][script["id"]]
    nodes = recovery.source_nodes(script, meta.get("caller_profile", False))
    wavs = checked_wavs(inputs / script["id"], nodes, node_files)
    noise = voice._noise_source(True, noise_path) if meta["condition"] == "noise_codec" else None
    result = {}
    for key, wav in wavs.items():
        changed = apply_condition(PCM.from_wav(wav), meta["condition"], noise_source=noise,
                                  seed=voice._stable_noise_seed(script, key))
        pcm = resample(changed.pcm, rate)
        result[key] = pcm, {**changed.evidence, "source_wav_sha256": node_files[key]["source_wav_sha256"], "transport_pcm_sha256": pcm.digest,
                            "transport_sample_rate": rate, "speech_request": {"engine": declaration["origin"], "voice": declaration["voice"]}}
    return result


def hinglish_design_sha256(spec):
    fields = ("mode", "workers", "retries", "bounds", "arm_identities", "source_manifest_sha256",
              "script_sha256", "cap_table_sha256", "model_fields")
    return plan_sha256({**{key: spec[key] for key in fields},
                        "slots": [{key: value for key, value in slot.items() if key != "call_id"} for slot in spec["slots"]]})


def plan(batch, inputs, scripts, *, clarifications=False, hinglish_sizing=False, hinglish_intent_repair=False):
    check(sum((clarifications, hinglish_sizing, hinglish_intent_repair)) <= 1, "Choose one public caller profile")
    repeated_hinglish = hinglish_sizing or hinglish_intent_repair
    source = read(inputs / "manifest.json")
    source_digest = plan_sha256(source)
    check((source["voice"], source["origin"]) == (VOICE, "Windows System.Speech"), "Unexpected public caller speech source")
    check(source["cases"].keys() == scripts.keys(), "The public direct-PCM input cases differ from the plan")
    profile = recovery.SIZING_PROFILE if hinglish_sizing else (recovery.PROFILE if clarifications else False)
    if repeated_hinglish:
        check_hinglish_cases(scripts)
        if hinglish_intent_repair:
            check(source_digest == HINGLISH_SIZING_AUDIO_MANIFEST, "Expected the exact settled Hinglish sizing input manifest")
            profile = recovery.INTENT_PROFILE
        else:
            r1_payoff_entry(source)
    elif clarifications:
        original = {identifier: {key: source["cases"][identifier][key] for key in audio_nodes(script)}
                    for identifier, script in scripts.items()}
        check(plan_sha256({**source, "cases": original}) == recovery.ORIGINAL_AUDIO_MANIFEST,
              "The rehearsal must preserve every original caller recording")
    for identifier, script in scripts.items():
        checked_wavs(inputs / identifier, recovery.source_nodes(script, profile), source["cases"][identifier])
    model = model_contract(ROOT)
    cap_table = resource_proposal(ROOT)["cap_table"]
    type_profile = {**model, "type_cap_policy": cap_table}
    slots = []
    for repeat in HINGLISH_REPEATS if repeated_hinglish else (1,):
        for i, (identifier, script) in enumerate(scripts.items()):
            caps = for_type(type_profile, script["type"])
            bound = ceiling(True, caps=caps, model_id=model["model_id"])
            wav_digests = {key: item["source_wav_sha256"] for key, item in source["cases"][identifier].items()}
            for j, condition in enumerate(CONDITIONS):
                versions = ("v0", "v2") if (i + j + repeat - 1) % 2 == 0 else ("v2", "v0")
                for version in versions:
                    slots.append({"scenario_id": identifier, "type": script["type"], "condition": condition,
                                  "agent_version": version, "caps": asdict(caps), "attempt": 1, "repeat": repeat,
                                  "max_openai_nusd": bound.llm, "max_deepgram_nusd": bound.deepgram,
                                  "call_id": f"{batch}-{len(slots) + 1}", "keep_audio": True, "case_wavs_sha256": wav_digests})
    check(len(slots) == (16 if repeated_hinglish else 28), "The public direct-PCM case pairing is incomplete")
    fields = ("model_id", "provider_api", "reasoning_effort", "store", "prompt_cache_options", "nUSD_per_token",
              "paired_model_profile", "profile_sha256", "readback_decision", "grader_sha256")
    spec = {"batch": batch, "source_commit": root_commit(), "mode": "live_direct_pcm", "workers": WORKERS, "retries": 0,
            "bounds": {"llm": sum(s["max_openai_nusd"] for s in slots), "deepgram": sum(s["max_deepgram_nusd"] for s in slots)},
            "arm_identities": {v: arm_identity(v) for v in ("v0", "v2")}, "source_manifest_sha256": source_digest,
            "script_sha256": {k: plan_sha256(v) for k, v in scripts.items()}, "cap_table_sha256": cap_table["table_sha256"],
            "driver_sha256": sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
            "model_fields": {k: model[k] for k in fields}, "slots": slots}
    if profile:
        spec["caller_profile"] = profile
        if hinglish_intent_repair:
            check(hinglish_design_sha256(spec) == HINGLISH_SIZING_DESIGN_SHA256,
                  "The intent repair must keep the settled Hinglish sizing assignments, arms, model and caps")
            spec["original_audio_manifest_sha256"] = HINGLISH_SIZING_AUDIO_MANIFEST
            spec["prior_plan_sha256"] = HINGLISH_SIZING_PLAN_SHA256
        else:
            spec["original_audio_manifest_sha256"] = HINGLISH_R1_AUDIO_MANIFEST if hinglish_sizing else recovery.ORIGINAL_AUDIO_MANIFEST
        spec["caller_driver_sha256"] = sha256(Path(recovery.__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    return {**spec, "plan_sha256": plan_sha256(spec)}


def receipt_window(directory, root, ledger, spec, records):
    prior = directory / "billing-settled.json"
    batch = "calibration/" + spec["batch"]
    with closing(ledger._db()) as db:
        saved = db.execute("SELECT result FROM posted_pilots WHERE batch=?", (batch,)).fetchone()
    if saved is not None:
        result = json.loads(saved[0])
        if result["status"] == "posted":
            bound_plan(prior, result)
        return result
    check(not prior.is_file(), "The direct settlement file is missing its canonical ledger entry")
    start = read(directory / "opening.json")
    terminal = read(directory / "ended.json")["utc"]
    tickets = {prepaid_ticket(s) for s in spec["slots"]}
    local_ids = set()
    for row in records:
        meters = row.get("speech_billing", {}).get("request_meters", {})
        identities = [r.get("fingerprint") for r in [*meters.get("stt", []), *meters.get("tts", [])]]
        check(identities and all(identities) and len(set(identities)) == len(identities) and not local_ids.intersection(identities),
              "A local direct-PCM speech socket is unbound or reused")
        local_ids.update(identities)
    deadline = monotonic() + 120
    while True:
        with project_lock(ledger, exclusive=True):
            close = billing.observe_balance(root)
            usage = billing.observe_usage(root, start["utc"], terminal, include_request_meters=True)
        poll = 1 + len(list(directory.glob("*-usage.json")))
        atomic_lines(directory / f"{poll:03d}-closing.json", [close])
        atomic_lines(directory / f"{poll:03d}-usage.json", [usage])
        official = {r.get("fingerprint") for r in usage.get("request_meters", [])}
        if official == local_ids and len(official) == usage.get("requests"):
            result = _posted_pilot(ledger, batch, start, close, usage, expected=tickets,
                                   window_start_utc=start["utc"], window_end_utc=terminal, api_sources=True)
            if result["status"] == "posted":
                atomic_lines(prior, [result])
                return result
            if result["status"] == "deferred_to_first_measured_wave":
                return result
        if monotonic() >= deadline or official - local_ids:
            return {"status": "retained", "reason": "speech_posting_or_meters_unmatched"}
        sleep(5)


def acquisition(directory, root, ledger, spec, scripts, inputs):
    bound_plan(directory / "plan.json", spec)
    opening = directory / "opening.json"
    reserve = [(prepaid_ticket(slot), Bound(llm=slot["max_openai_nusd"], deepgram=slot["max_deepgram_nusd"])) for slot in spec["slots"]]
    with closing(ledger._db()) as db:
        existing = {t for t, in db.execute("SELECT ticket FROM spend WHERE batch=?", ("calibration/" + spec["batch"],))}
    if existing:
        check(opening.is_file() and existing == {t for t, _ in reserve}, "The direct probe needs its full original reservation and opening window")
    else:
        bound = Bound(**spec["bounds"])
        check_funding(ledger, bound)
        # The project speech lease prevents an active external call during the opening observation.
        with project_lock(ledger, exclusive=True), closing(ledger._db()) as db:
            check(not db.execute("SELECT 1 FROM owner_windows WHERE state IN ('open','ready')").fetchone(),
                  "Complete the existing billed speech window before the direct probe")
            balance = billing.observe_balance(root)
            check(balance_amount(balance)[0] >= bound.deepgram, "Official Deepgram credit does not cover the direct probe reservation")
            atomic_lines(opening, [balance])
    ledger.reserve(spec["batch"], reserve)
    openai_key, dg_key = operator.key_from_local("OPENAI_API_KEY"), _speech_key(root)

    def worker(slot):
        path = directory / slot["call_id"]
        record, start = path / "record.json", path / "started.json"
        if record.is_file():
            return read(record)
        meta = {**spec["model_fields"], **slot, "plan_sha256": spec["plan_sha256"], "wiring_diagnostic_only": True}
        if "caller_profile" in spec:
            meta["caller_profile"] = spec["caller_profile"]
        if start.is_file():
            row = {**meta, "termination": "infrastructure", "grade": {"passed": None}, "error": "interrupted_after_reservation"}
        else:
            atomic_lines(start, [{"planned_call": slot["call_id"]}])
            try:
                row, _ = v2_audio_call(scripts[slot["scenario_id"]], meta, live=True, openai_key=openai_key, deepgram_key=dg_key,
                                       ledger=ledger, output_dir=directory, cache_dir=inputs)
            except (OSError, ValueError, RuntimeError) as exc:
                meter = exc.billing if isinstance(exc, MeteredAudioFailure) else {}
                row = {**meta, **meter, "termination": "infrastructure", "grade": {"passed": None}, "error": type(exc).__name__}
        atomic_lines(record, [row])
        return row

    check_runtime_checkout()
    profile = spec.get("caller_profile")
    repeated_hinglish = profile in (recovery.SIZING_PROFILE, recovery.INTENT_PROFILE)
    caller_types = {recovery.PROFILE: recovery.ClarifyingCaller, recovery.SIZING_PROFILE: recovery.SizingCaller,
                    recovery.INTENT_PROFILE: recovery.IntentRepairCaller}
    caller = patch.object(voice, "Caller", caller_types[profile]) if profile is not None else nullcontext()
    with caller, patch.object(voice, "_sources", direct_sources), ThreadPoolExecutor(max_workers=spec["workers"]) as pool:
        records = list(pool.map(worker, spec["slots"]))
    if not (directory / "ended.json").is_file():
        atomic_lines(directory / "ended.json", [{"utc": billing._now()}])
    check_runtime_checkout()
    seen, rows = set(), []
    for slot, row in zip(spec["slots"], records, strict=True):
        check(all(row[k] == slot[k] for k in ("call_id", "scenario_id", "agent_version", "condition", "repeat", "attempt"))
              and row["plan_sha256"] == spec["plan_sha256"], "A direct observation changed its assigned call")
        valid = row["termination"] != "infrastructure"
        if valid:
            check(row["grade"] == regrade(row) and row["prompt_sha256"] == spec["arm_identities"][slot["agent_version"]]["prompt_sha256"],
                  "Direct receipt does not match its active arm, prompt or standard grade")
        model = model_amount(row, seen) if valid else None
        check(model is None or model == row["llm_nusd"], "Direct model receipt differs from the metered amount")
        if row.get("speech_billing"):
            ledger.audio_estimate(prepaid_ticket(slot), {**row, "llm_nusd": model})
        speech = row.get("speech_billing", {})
        usage = row.get("model_usage", {})
        generated = (sum(len(turn["text"]) for turn in row["transcript"] if turn["role"] == "agent")
                     if isinstance(row.get("transcript"), list) else None)
        returned = row.get("returned_characters")
        check(returned is None or returned == generated, "Direct generated-character counters disagree")
        complete = (valid and model is not None and speech.get("complete") is True and generated is not None
                    and all(type(usage.get(key)) is int for key in ("input_tokens", "output_tokens", "request_output", "input_preflight")))
        rows.append({**text_excerpt(row, slot, paid=model, bound=slot["max_openai_nusd"]),
                     "arm": "v2.2" if slot["agent_version"] == "v2" else "v0", "condition": slot["condition"],
                     "generated_agent_chars": generated, "returned_agent_chars": returned,
                     "aura_submitted_chars": speech.get("submitted_tts_characters"), "nova_rounded_seconds": speech.get("rounded_seconds"),
                     "speech_meter_complete": speech.get("complete"), "wall_seconds": row.get("wall_seconds"),
                     "max_request_output_tokens": usage.get("request_output"), "input_token_preflight": usage.get("input_preflight"),
                     "resource_observation_complete": complete, "eligible_for_type_maxima": complete and row["termination"] == "completed"})
        if repeated_hinglish:
            rows[-1]["repeat"] = slot["repeat"]
    atomic_lines(directory / "compact-calls.jsonl", rows)
    try:
        settled = receipt_window(directory, root, ledger, spec, records)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        settled = {"status": "retained", "reason": type(exc).__name__}
    totals, paired = {}, []
    for arm in ("v0", "v2.2"):
        arm_rows = [r for r in rows if r["arm"] == arm]
        meters = [r for r in arm_rows if r["speech_meter_complete"] is True]
        totals[arm] = {"assigned": len(arm_rows), "complete_speech_meters": len(meters),
                       "mean_aura_chars": mean(r["aura_submitted_chars"] for r in meters) if meters else None,
                       "mean_nova_seconds": mean(r["nova_rounded_seconds"] for r in meters) if meters else None}
    for idx in range(0, len(rows), 2):
        first, second = rows[idx:idx + 2]
        pair = {row["arm"]: row for row in (first, second)}
        paired.append({"case": first["case"], "type": first["type"], "condition": first["condition"],
                       "complete_meters": all(r["speech_meter_complete"] is True for r in pair.values()),
                       "aura_chars": {arm: row["aura_submitted_chars"] for arm, row in pair.items()},
                       "nova_seconds": {arm: row["nova_rounded_seconds"] for arm, row in pair.items()}})
        if repeated_hinglish:
            paired[-1]["repeat"] = first["repeat"]
    report = {"mode": spec["mode"], "plan_sha256": spec["plan_sha256"], "source_commit": spec["source_commit"],
              "arm_identities": spec["arm_identities"], "arm_usage": totals, "paired_usage": paired, "calls": rows,
              "billing": settled["status"], "deepgram_posted_nusd": settled.get("console_drop_nusd") if settled["status"] == "posted" else None}
    if "caller_profile" in spec:
        report["caller_profile"] = spec["caller_profile"]
    if "prior_plan_sha256" in spec:
        report["prior_plan_sha256"] = spec["prior_plan_sha256"]
    atomic_lines(directory / "summary.json", [report])
    return report


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--name", required=True)
    cli.add_argument("--inputs", type=Path, required=True)
    cli.add_argument("--operator-root", type=Path, default=ROOT)
    cli.add_argument("--expect-commit")
    cli.add_argument("--expect-candidate")
    profile = cli.add_mutually_exclusive_group()
    profile.add_argument("--identity-clarifications", action="store_true", help="Rehearse the two birthday-aware public callers")
    profile.add_argument("--hinglish-sizing", action="store_true", help="Measure two fixed public Hinglish payoff callers twice per arm and condition")
    profile.add_argument("--hinglish-intent-repair", action="store_true", help="Repeat the settled Hinglish sizing plan and audio with the intent-responsive callers")
    cli.add_argument("--reuse-inputs", type=Path, help="Original direct-PCM WAV folder for preparation of the selected caller profile")
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--live", metavar="PLAN_SHA256")
    args = cli.parse_args(argv)
    if args.hinglish_intent_repair and args.prepare:
        cli.error("Use --hinglish-intent-repair with --plan or --live and the existing --inputs folder")
    if bool(args.reuse_inputs) != bool(args.prepare and (args.identity_clarifications or args.hinglish_sizing)):
        cli.error("Use --reuse-inputs with --prepare and either --identity-clarifications or --hinglish-sizing")
    repeated_hinglish = args.hinglish_sizing or args.hinglish_intent_repair
    scripts = cases(hinglish_sizing=repeated_hinglish)
    if args.prepare:
        check(args.inputs.resolve().is_relative_to((ROOT / "results/local").resolve()), "Keep prepared synthetic speech in ignored local results")
        prepare(args.inputs, scripts, reuse=args.reuse_inputs, hinglish_sizing=args.hinglish_sizing)
        return 0
    spec = plan(batch_id(args.name), args.inputs, scripts, clarifications=args.identity_clarifications,
                hinglish_sizing=args.hinglish_sizing, hinglish_intent_repair=args.hinglish_intent_repair)
    if args.plan:
        summary = {**{k: spec[k] for k in ("plan_sha256", "source_commit", "arm_identities", "bounds")}, "assigned": len(spec["slots"])}
        if repeated_hinglish:
            summary["caller_profile"] = spec["caller_profile"]
        if args.hinglish_intent_repair:
            summary["prior_plan_sha256"] = spec["prior_plan_sha256"]
            summary["original_audio_manifest_sha256"] = spec["original_audio_manifest_sha256"]
        print(json.dumps(summary))
        return 0
    check(args.live == spec["plan_sha256"] and args.expect_commit == spec["source_commit"]
          and args.expect_candidate == spec["arm_identities"]["v2"]["agent_code_sha256"], "Live mode requires the exact approved public plan")
    check_runtime_checkout()
    root = args.operator_root.resolve(strict=True)
    with run_lock(local_journal(root, PREFIX + "lock")):
        report = acquisition(local_journal(root, spec["batch"]), root, existing_ledger(root), spec, scripts, args.inputs)
    if repeated_hinglish:
        keys = ("caller_profile", "plan_sha256", "arm_usage", "billing", "deepgram_posted_nusd")
        if args.hinglish_intent_repair:
            keys += ("prior_plan_sha256",)
        print(json.dumps({k: report[k] for k in keys}))
    else:
        print(json.dumps({k: v for k, v in report.items() if k != "calls"}))
    return 0 if report["billing"] == "posted" else 2


if __name__ == "__main__":
    raise SystemExit(main())
