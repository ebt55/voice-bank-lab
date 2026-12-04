"""Enroll and run the matched public authored-text, recognized-text and clean-PCM diagnostic."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess

from agent.model import CompletionLimit, WallTimeLimit
from battery.scenario import Caller, audio_nodes
from runner.budget import Bound, BudgetExceeded, Caps, Ledger, MeteredAudioFailure, atomic_lines, attempt_ticket, ceiling, dollars, prepaid_ticket, require_prepaid
from runner.calibration import select_cases
from runner.calls import TracedBank, agent_class_for, record_for, simulation_bank_options, text_call
from runner.journal import _run_batch, run_lock
from runner.paired_frozen import policy_inputs, verify_record
from runner.paired_profile import ROOT, paired_meter
from runner.paired_qualification import FIELDS, frozen_profile, model_amount
from tools.live_receipt_funding import check, plan_sha256, read


AREA = ROOT / "docs/evidence/matched-input"
ASSIGNMENTS = AREA / "assignments.json"
MODES = ("authored_text", "recognized_text", "clean_audio")
POLICY = "f4f8eb3a5c0ffe69a2976c20078e6d8a8d0c0e6c"
TOTAL_LIMIT = 2_500_000_000
SOURCE_LIMIT = 250_000_000
FIRST_MODEL = 408_186_000
FIRST_SPEECH = 1_400_750_024


def enrollment():
    smoke, dev = select_cases(ROOT)
    cases = smoke + dev
    profile = frozen_profile(ROOT)
    slots, jobs = [], []
    for i, case in enumerate(cases):
        order = MODES[i % 3:] + MODES[:i % 3]
        if i % 2:
            order = order[::-1]
        for j, mode in enumerate(order):
            versions = ("v1", "v0") if (i + j) % 2 else ("v0", "v1")
            for version in versions:
                condition = "clean" if mode == "clean_audio" else "text"
                caps = Caps(**profile["type_cap_policy"]["caps_by_type"][case["type"]])
                bound = ceiling(condition == "clean", caps=caps, model_id=profile["model_id"])
                slots.append({"slot": len(slots) + 1, "case": case["id"], "split": case["split"],
                              "arm": version, "mode": mode, "model_nusd": bound.llm, "speech_nusd": bound.deepgram})
                jobs.append(({**case, "_version": version, "_input_mode": mode}, condition, 1))
    check(len(smoke) == 10 and len(dev) == 3 and len(slots) == 78, "Unexpected public pilot assignments")
    check(sum(s["model_nusd"] for s in slots) == FIRST_MODEL and sum(s["speech_nusd"] for s in slots) == FIRST_SPEECH,
          "Public scenario-type envelopes differ from the authorized first-attempt bounds")
    plan = {
        "schema": 1, "purpose": "public_matched_input_diagnostic", "frozen_policy_commit": POLICY,
        "case_sha256": plan_sha256(cases), "profile_sha256": profile["profile_sha256"],
        "cap_table_sha256": profile["type_cap_policy"]["table_sha256"], "assignments": slots,
        "design": "The original ten public sizing smokes and three selected long development cases. One first attempt per policy and mode. Mode order rotates by case and policy order alternates within each mode. Every arm uses the signed original scenario-type cap table before subsequent service floors.",
        "inputs": {
            "authored_text": "Agent receives each author's scripted utterance as text.",
            "recognized_text": "Agent receives only the independently recorded Nova transcript for the selected public WAV. An empty recognition ends the interaction as desync. The independent caller and grader keep the author's original words and intent.",
            "clean_audio": "Agent receives the same caller WAV through paced direct PCM and the live STT/TTS pipeline. Receiver conditions and recognition can differ from isolated prerecorded ASR.",
        },
        "analysis": "Descriptive public diagnostic. Report all assignments, infrastructure and cap outcomes, both arms, discordance by mode, and first different bank tool/target/result or branch. No hidden evaluation or causal attribution.",
        "accounting": {"experiment_limit_nusd": TOTAL_LIMIT, "source_preparation_reserved_nusd": SOURCE_LIMIT,
                       "first_model_nusd": FIRST_MODEL, "first_speech_nusd": FIRST_SPEECH,
                       "maximum_additional_conversation_reservations_nusd": TOTAL_LIMIT - SOURCE_LIMIT - FIRST_MODEL - FIRST_SPEECH},
    }
    return jobs, profile, {**plan, "plan_sha256": plan_sha256(plan)}


def _verify_frozen_policy():
    names = list(policy_inputs(ROOT, "v1"))
    if subprocess.run(["git", "diff", "--quiet", POLICY, "--", *names], cwd=ROOT).returncode:
        raise ValueError("Evaluated policy, bank or grader differs from its frozen commit")


def preflight(cache, recognized):
    from battery.audio.cache import SpeechCache
    from battery.audio.conditions import Condition, apply_condition
    from battery.audio.pcm import resample
    from runner.prepare_audio import CachedOpenAIVoice, request_for
    from tools.matched_input_speech import load_manifest

    jobs, profile, plan = enrollment()
    check(read(ASSIGNMENTS) == plan, "Enrollment differs from the recorded assignments")
    _verify_frozen_policy()
    manifest = load_manifest(recognized)
    cases = {s["id"]: {k: v for k, v in s.items() if k not in {"_version", "_input_mode"}} for s, _, _ in jobs}
    assets = SpeechCache(cache, CachedOpenAIVoice())
    wavs = {}
    check(set(cases) == set(manifest["nodes"]), "Recognized corpus differs from the 13 enrolled cases")
    for key, case in cases.items():
        nodes = audio_nodes(case)
        checked = manifest["nodes"][key]
        check(set(checked) == set(nodes), "A reachable caller node lacks recognized input")
        wavs[key] = {}
        for node_id, node in nodes.items():
            item = checked[node_id]
            asset = assets.find(request_for(case, node))
            check(asset is not None, "An enrolled public caller WAV is missing from the read-only cache")
            transport = resample(apply_condition(asset.pcm, Condition.CLEAN).pcm, 16_000)
            check(isinstance(item["transcript"], str) and item["authored_text_sha256"] == sha256(node["say"].encode()).hexdigest()
                  and (item["source_wav_sha256"], item["transport_pcm_sha256"], item["cache_key"]) ==
                  (asset.manifest["wav_sha256"], transport.digest, asset.key),
                  "Caller text, artifact or transported PCM differs from the prospective corpus")
            wavs[key][node_id] = item["source_wav_sha256"]
    return jobs, profile, plan, manifest, wavs


def _verify_audio_sources(row, enrolled):
    for source in row.get("audio_sources", []):
        original = enrolled.get(source.get("node"), {})
        check(bool(original) and source.get("transport_sample_rate") == 16_000
              and all(source.get(k) == original[k] for k in ("cache_key", "source_wav_sha256", "transport_pcm_sha256")),
              "Live caller PCM or WAV differs from the enrolled recognition input")
    if not row.get("audio_sources") and row["termination"] == "completed":
        raise ValueError("The completed voice call has no caller source evidence")


def _save_speech_attempt(out, data, record):
    """Durably bind metered sockets to their own reservation before the journal can retry."""
    if record.get("speech_billing"):
        path = out / "speech-attempts" / (prepaid_ticket(data) + ".json")
        value = {"attempt": data["attempt"], "call_id": data["call_id"],
                 "llm_nusd": record.get("llm_nusd"), "speech_billing": record["speech_billing"]}
        if path.exists():
            check(read(path) == value, "Acoustic evidence differs from the original attempt receipt")
        else:
            atomic_lines(path, [value])


def recognized_turns(case, meta, model, readings, *, fixture=False):
    """Replay frozen dialog with distinct recognized agent input and independent scripted caller truth."""
    bank = TracedBank(**simulation_bank_options(case))
    try:
        before = bank.snapshot()
        agent = agent_class_for(meta["agent_version"])(model, bank, code_spoken_readback=meta["readback_decision"]["code_spoken"])
        caller = Caller.start(case, bank=bank)
        transcript, truth, branches, latencies = [], [], [], []
        termination, reason = "completed", None
        while caller.node_id and caller.turns < caller.limit:
            node_id, node = caller.node_id, caller.node
            source = readings[node_id]
            original, heard = node["say"], source["transcript"]
            if not heard.strip():
                termination, reason = "desync", "empty_prerecorded_transcript"
                branches.append({"from": node_id, "to": "", "route": "desync", "matched": reason})
                break
            started, prior = bank.elapsed(), len(bank.audit)
            transcript.append({"role": "caller", "text": heard, "original_text": original, "t_ms": started,
                               "node": node_id, "source_wav_sha256": source["source_wav_sha256"]})
            if fixture:
                model.begin(node)
            token_times = []
            def token():
                if not token_times:
                    token_times.append(bank.elapsed())
            try:
                reply = agent.respond(heard, on_model_token=token)
            except (BudgetExceeded, CompletionLimit, WallTimeLimit) as error:
                termination, reason = "cost_envelope", error.reason
            caller_event = next(e for e in bank.audit[prior:] if e["kind"] == "caller")
            truth.append({"seq": caller_event["seq"], "intent": node["intent"], "node": node_id,
                          "source": "script", "original_text": original})
            if termination == "cost_envelope":
                break
            _, timing = caller.next_timing()
            complete = timing is None or timing == "after_end"
            delivered = reply if complete else ""
            agent.mark_played(delivered, completed=complete)
            transcript.append({"role": "agent", "text": reply, "played_text": delivered, "completed": complete,
                               "t_ms": bank.elapsed()})
            latencies.append({"turn": caller.turns + 1, "tool_turn": any(e["kind"] == "tool_call" for e in bank.audit[prior:]),
                              "client_audio_ms": None, "stt_final_ms": None, "tts_first_audio_ms": None,
                              "llm_first_token_ms": round(token_times[0] - started, 3) if token_times else None})
            route, matched = caller.advance(delivered, completed=complete)
            branches.append({"from": node_id, "to": caller.node_id, "route": route, "matched": matched})
        termination = caller.failure or ("agent_timeout" if caller.node_id and termination == "completed" else termination)
        row = record_for(case, bank, before, transcript, truth, meta, model_id=model.model_id,
                         model_events=agent.model_events, latencies=latencies, termination=termination,
                         path="text", branches=branches)
        row["prompt_sha256"] = agent.prompt_sha256
        if reason:
            row["cap_reason" if termination == "cost_envelope" else "input_reason"] = reason
        if fixture:
            return row, Bound()
        row.update(model_usage=model.measurements(), wall_seconds=bank.elapsed() / 1000,
                   returned_characters=sum(len(t["text"]) for t in transcript if t["role"] == "agent"))
        model.attach(row)
        return row, model.receipt()
    finally:
        bank.close()


class PilotLedger(Ledger):
    """Enforce the prospective pilot ceiling inside the existing atomic reservation transaction."""

    opening_speech_nusd = None

    def _reserve(self, db, batch, tickets):
        # One prospective study books one canonical batch, including after a crash or on another checkout.
        db.execute("CREATE TABLE IF NOT EXISTS matched_input_pilot_batches (study TEXT PRIMARY KEY, batch TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO matched_input_pilot_batches VALUES (?,?)", ("public13-v1", batch))
        original, = db.execute("SELECT batch FROM matched_input_pilot_batches WHERE study=?", ("public13-v1",)).fetchone()
        check(batch == original, "Resume the existing matched-input pilot journal and reservations")
        super()._reserve(db, batch, tickets)
        reserved, speech = db.execute(
            "SELECT COALESCE(SUM(reserved_llm+reserved_dg+reserved_tts),0), COALESCE(SUM(reserved_dg),0) "
            "FROM spend WHERE batch=?", (batch,)
        ).fetchone()
        if reserved + SOURCE_LIMIT > TOTAL_LIMIT:
            raise BudgetExceeded("The matched-input experiment's prepaid retry allowance is exhausted")
        if self.opening_speech_nusd is None or speech > self.opening_speech_nusd:
            raise BudgetExceeded("The pilot speech reservations exceed the project's observed opening credit")


def owner_ledger(owner_root):
    folder = owner_root / "results"
    check((folder / ".spend.sqlite").is_file(), "The existing owner ledger is required")
    limits = read(folder / "local/limits.json")
    credit_only = limits.pop("credit_only", False)
    check(credit_only is True and set(limits) <= {"openai_cap", "dg_source_cap", "llm_cap", "dg_cap", "caller_cap"},
          "Existing owner credit-only caps are required")
    # source-credits serializes exact decimal amounts as strings.
    caps = {k: dollars(v) for k, v in limits.items()}
    check(0 < caps.get("openai_cap", 0) <= dollars(72) and 0 < caps.get("dg_source_cap", 0) <= dollars(190),
          "Existing owner credit-only caps are required")
    return PilotLedger(folder, calibration=True, **caps)


def collect(owner_root, out, cache, recognized, *, workers=1):
    from agent.voice.battery import audio_call
    from runner.waves import _utc, balance_amount
    from tools.matched_input_speech import secret
    from tools.matched_input_window import _preparation, private_out

    jobs, profile, plan, manifest, wavs = preflight(cache, recognized)
    ledger = owner_ledger(owner_root)
    check(out.resolve() == private_out(owner_root).resolve(), "Resume the canonical pilot journal")
    check(1 <= workers <= 4, "Use one to four project workers")
    opening = read(out / "opening.json")
    preparation = _preparation(owner_root, AREA)
    ledger.opening_speech_nusd, _ = balance_amount(opening)
    check(opening.get("matched_input_preparation") == preparation
          and preparation["recognition_manifest_sha256"] == manifest["manifest_sha256"]
          and _utc(preparation["preparation_end_utc"]) <= _utc(opening["utc"]),
          "The independent ASR and clean conversation windows must be separately attributed")
    keys = {name: secret(owner_root, name) for name in ("OPENAI_API_KEY", "DEEPGRAM_API_KEY")}
    config = {**{k: profile[k] for k in FIELDS}, "type_cap_policy": profile["type_cap_policy"],
              "origin": "synthetic", "purpose": "public_matched_input_diagnostic", "frozen_commit": POLICY,
              "profile_sha256": profile["profile_sha256"], "plan_sha256": plan["plan_sha256"],
              "recognized_manifest_sha256": plan_sha256(manifest), "reservation_wave_size": len(jobs)}
    def meta(s):
        return {"agent_version": s["_version"], "input_mode": s["_input_mode"],
                "case_wavs_sha256": wavs[s["id"]], "wiring_diagnostic_only": s["_input_mode"] == "clean_audio"}
    def worker(s, data):
        case = {k: v for k, v in s.items() if k not in {"_version", "_input_mode"}}
        mode = data["input_mode"]
        key = keys["OPENAI_API_KEY"]
        if mode == "authored_text":
            row, receipt = text_call(case, data, "live", key, ledger=ledger, provider_api="responses", reasoning_effort="none")
        elif mode == "recognized_text":
            require_prepaid(ledger, data, audio=False, reasoning_effort="none")
            model = paired_meter(data, key, Caps(**data["caps"]))
            row, receipt = recognized_turns(case, data, model, manifest["nodes"][case["id"]])
        else:
            try:
                row, receipt = audio_call(case, data, live=True, openai_key=key, deepgram_key=keys["DEEPGRAM_API_KEY"],
                                          ledger=ledger, cache_dir=cache, output_dir=out)
            except MeteredAudioFailure as error:
                _save_speech_attempt(out, data, error.billing)
                raise
            _save_speech_attempt(out, data, row)
            _verify_audio_sources(row, manifest["nodes"][case["id"]])
        amount = model_amount(row, set())
        transport_nusd = row.get("llm_nusd") if mode == "clean_audio" else (receipt.llm if receipt else None)
        check(amount is None or transport_nusd == amount, "Independent model receipt differs from the transport meter")
        row["llm_nusd"] = amount
        verify_record(case, row, set())
        return row, None if mode == "clean_audio" or amount is None else receipt
    # Use the existing calibration journal, canonical ledger, prepaid transports and speech leases.
    # All first slots reserve together before any retry can consume the remaining allowance.
    caps = {kind: Caps(**row) for kind, row in profile["type_cap_policy"]["caps_by_type"].items()}
    bounds = [ceiling(c == "clean", caps=caps[s["type"]], model_id=profile["model_id"]) for s, c, _ in jobs]
    with run_lock(owner_root / ".work/measured-run"):
        count = _run_batch(out, jobs, config, ledger, worker, bounds.__getitem__, workers=workers,
                           progress=None, stop_requested=None, job_meta=meta, wave=None, typed=caps)
        if count == len(jobs) and not (out / "ended.json").exists():
            atomic_lines(out / "ended.json", [{"utc": datetime.now(timezone.utc).isoformat()}])
    return count


def speech_tickets(out):
    path = Path(out) / ".run.sqlite"
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        run_id, config = db.execute("SELECT id,config FROM run").fetchone()
        enrolled = read(ASSIGNMENTS)
        check(json.loads(config)["plan_sha256"] == enrolled["plan_sha256"], "Unexpected pilot journal")
        stored = list(db.execute("SELECT id,plan,state,attempt,record FROM jobs ORDER BY id"))
    check(len(stored) == len(enrolled["assignments"]) == 78, "Pilot assignments still missing")
    audio = []
    for (i, plan, state, n, raw), slot in zip(stored, enrolled["assignments"], strict=True):
        check(state == "done" and n in (1, 2) and raw, "Pilot still has unfinished assignments")
        scenario, condition, repeat = json.loads(plan)
        row = json.loads(raw)
        expected = (slot["case"], slot["arm"], slot["mode"], "clean" if slot["mode"] == "clean_audio" else "text")
        check((scenario["id"], scenario["_version"], scenario["_input_mode"], condition) == expected
              and (row["scenario_id"], row["agent_version"], row["input_mode"], row["condition"]) == expected
              and i + 1 == slot["slot"] and row["call_id"] == f"{run_id}-{i+1}"
              and (row["attempt"], repeat) == (n, 1), "A terminal journal record differs from its enrolled slot")
        if condition == "clean":
            audio.append((i, n))
    check(len(audio) == 26, "The enrolled acoustic assignments differ")
    return "calibration/" + run_id, {attempt_ticket(run_id, i, k) for i, count in audio for k in range(1, count + 1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enroll", "preflight", "run", "report", "check"))
    parser.add_argument("--owner-root", type=Path, default=ROOT)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--manifest", type=Path, default=AREA / "recognized.json")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    out = args.out or args.owner_root / "results/local/matched-input-pilot"
    cache = args.cache or args.owner_root / ".work/matched-input-public-cache"
    if args.live != (args.action == "run"):
        parser.error("Use --live only when dispatching the enrolled pilot")
    if args.action == "enroll":
        _, _, plan = enrollment()
        AREA.mkdir(parents=True, exist_ok=True)
        if ASSIGNMENTS.exists() and read(ASSIGNMENTS) != plan:
            raise SystemExit("The enrolled assignment plan already exists and differs")
        ASSIGNMENTS.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        print(f"Enrolled {len(plan['assignments'])} first attempts, plan {plan['plan_sha256']}.")
    elif args.action == "preflight":
        jobs, _, _, _, wavs = preflight(cache, args.manifest)
        print(f"Verified {len(jobs)} assignments and {sum(map(len, wavs.values()))} caller nodes.")
    elif args.action == "run":
        count = collect(args.owner_root, out, cache, args.manifest, workers=args.workers)
        print(f"Terminal assignments: {count}/78")
        if count != 78:
            raise SystemExit(1)
    elif args.action == "report":
        from tools.summarize_matched_input import publish
        publish(out, AREA)
    else:
        from tools.summarize_matched_input import check_public
        check_public(AREA)


if __name__ == "__main__":
    main()
