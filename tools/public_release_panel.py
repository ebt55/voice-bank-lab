"""Balanced public caller assignments for release Chrome timing and resource qualification."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from statistics import mean
from unittest.mock import patch

import soundfile as sf

from bank.fixtures import fixture
from agent.model import OpenAIResponsesModel
from agent.voice.core import INPUT_RATE
from battery.audio.conditions import apply_condition
from battery.audio.pcm import PCM, resample
from battery.audio.speech_text import normalize_caller_text
from battery.grader import _authorized, grade, replay_delta
from battery.scenario import Caller, audio_nodes, load_scenario
from runner import __main__ as operator
from runner.budget import SPEECH_TARIFF, atomic_lines
from runner.calibration import PILOT
from tools import branching_voice_panel as panel
from tools import chrome_misbehaving_benchmark as chrome
from tools import v2_chrome_benchmark as bench
from tools.browser_aura_funding import _speech_key
from tools.duplex_evidence_review import at
from tools.live_receipt_funding import check, luna_responses_profile, plan_sha256, read
from tools.live_receipt_stages import bind_occurrence
from tools.public_release_qualification import ROOT, arm_identity, bound_plan, check_funding, check_runtime_checkout, root_commit
from tools.public_release_timing import STAGES, STAGE_KEYS, opening_timing, sample_clock, timing_summary
from tools.receipt_browser_speech import compare_clip, fingerprint
from tools.voice_workflow_evidence import persisted_state
from web.check_branching_voice_panel import delivered_reply, drive_panel


# One or two established public scripts per battery type. All use the clean caller signal.
CASES = {
    "emi": ("single", "battery/scenarios/dev/dev-single-spread-maple-purchase.yaml"),
    "policy": ("policy", "battery/scenarios/smoke/smoke-policy-retrieve-emi-fee-policy.yaml"),
    "multi": ("multi", "battery/scenarios/dev/dev-multi-balance-then-freeze.yaml"),
    "retired": ("refusal", "branching"),
    "contact": ("correction", "branching"),
    "barge": ("barge", "changed_term"),
    "hinglish": ("hinglish", "branching"),
    "dispute": ("single", "branching"),
}
BRANCH_ENDINGS = frozenset({"caller_answers_exhausted", "identity_question_unrecognized", "no_actionable_question",
                            "unintended_or_ungrounded_offer", "code_not_requested"})
COMPLETE_ENDINGS = frozenset({"receipt_received", "write_without_delivered_receipt", "balance_received", "retirement_explained"})
BILLING_FIELDS = ("openai_nusd", "deepgram_nusd", "openai_held_nusd", "deepgram_held_nusd")
MODEL_PROFILE = luna_responses_profile()


def case_spec(case_id):
    kind, use = CASES[case_id]
    if use == "branching":
        manifest = panel.case_manifest(case_id)
        return {**manifest, "type": kind, "opening_key": "opening", "driver": use}
    if use == "changed_term":
        return {"case_id": case_id, "type": kind, "calling_from": "registered", "subject": chrome.SUBJECT,
                "opening_key": "six", "driver": use, "signal_condition": "clean",
                "caller_definition": {key: chrome.STIMULUS_TEXT[key] for key in sorted(chrome.CLARIFICATION_KEYS | {"six", "change_12", "yes"})}}
    script = load_scenario(ROOT / use)
    check(script["type"] == kind and script["split"] in {"smoke", "dev"} and script.get("seed", 1) == 1,
          "Only the registered public calibration scripts are eligible")
    return {"case_id": case_id, "type": kind, "calling_from": script["calling_from"], "subject": script["subject"],
            "opening_key": script["start"], "driver": "script", "public_script": use,
            "script_sha256": plan_sha256(script), "signal_condition": "clean",
            "caller_definition": {key: node["say"] for key, node in audio_nodes(script).items()}}


def prepare_inputs(directory):
    from tools.receipt_browser_speech import VOICE, synthesize

    expected = {case_id: case_spec(case_id) for case_id in CASES}
    manifest = {}
    for case_id, case in expected.items():
        if case["driver"] == "branching":
            clips = panel.panel_inputs(case_id)
        elif case["driver"] == "changed_term":
            clips = chrome.live_caller_sources()
        else:
            clips = {}
            for key, words in case["caller_definition"].items():
                pcm, _ = synthesize(normalize_caller_text(words), 0)
                wav = pcm.wav()
                clips[key] = (wav, {"source_id": key, "text": words, "source_sha256": sha256(wav).hexdigest(),
                                    "origin": {"kind": "local_cpu_synthesis", "engine": "Windows System.Speech",
                                               "voice": VOICE, "rate": 0}})
        path = directory / case_id
        path.mkdir(parents=True, exist_ok=True)
        manifest[case_id] = {}
        for key, words in case["caller_definition"].items():
            wav, meta = clips[key]
            check(meta["source_id"] == key and meta["text"] == words and meta["source_sha256"] == sha256(wav).hexdigest(),
                  "Synthetic WAV bytes differ from the fixed public caller")
            asset = path / (key + ".wav")
            if asset.is_file():
                check(sha256(asset.read_bytes()).hexdigest() == meta["source_sha256"], "Sealed caller WAV already differs")
            else:
                asset.write_bytes(wav)
            manifest[case_id][key] = meta
    bound_plan(directory / "manifest.json", manifest)
    return manifest


def get_inputs(directory):
    expected = {case_id: case_spec(case_id) for case_id in CASES}
    manifest = read(directory / "manifest.json")
    check(manifest.keys() == expected.keys(), "Caller cache does not cover the fixed public case list")
    sources = {}
    for case_id, case in expected.items():
        clean = {}
        check(manifest[case_id].keys() == case["caller_definition"].keys(), "Caller WAV set differs from the public script")
        for key, words in case["caller_definition"].items():
            item = manifest[case_id][key]
            wav = (directory / case_id / (key + ".wav")).read_bytes()
            check(item["source_id"] == key and item["text"] == words and item["source_sha256"] == sha256(wav).hexdigest(),
                  "A fixed synthetic caller or WAV changed")
            clean[key] = (wav, item)
        noisy = {}
        for key, (wav, item) in clean.items():
            seed = int.from_bytes(sha256((case_id + "/" + key).encode()).digest()[:4], "big")
            conditioned = apply_condition(PCM.from_wav(wav), "noise_codec", noise_source=panel.noise(), seed=seed)
            mixed = conditioned.pcm.wav()
            noisy[key] = (mixed, {**item, "source_sha256": sha256(mixed).hexdigest(), "clean_source_sha256": item["source_sha256"],
                                   "signal": conditioned.evidence})
        sources[case_id] = {"clean": clean, "noise_codec": noisy}
    return expected, sources


def browser_arm(version):
    from tx_voice.webrtc_session import _v2_code_sha256

    identity = arm_identity(version)
    return {**identity, "browser_runtime_sha256": _v2_code_sha256() if version == "v2" else identity["agent_code_sha256"]}


def build_assignments(batch, cases):
    slots = []
    fixed_order = list(cases)
    for repeat in range(1, 5):
        order = fixed_order[repeat - 1:] + fixed_order[:repeat - 1]
        for case in order:
            arms = ("v0", "v2") if (repeat + fixed_order.index(case)) % 2 else ("v2", "v0")
            for version in arms if repeat <= 2 else ("v2",):
                test = cases[case]
                index = len(slots) + 1
                # Alternate matched conditions by case so condition and repeat are not confounded.
                condition = "noise_codec" if repeat <= 2 and (repeat + fixed_order.index(case) // 2) % 2 == 0 else "clean"
                slot = {"slot": index, "case_id": case, "type": test["type"], "repeat": repeat,
                        "batch_number": repeat, "pair_id": f"{case}-{repeat}", "agent_version": version,
                        "batch": f"{batch}-s{index:02d}", "subject": test["subject"], "calling_from": test["calling_from"],
                        "condition": condition,
                        "primary_stimuli": list(test["caller_definition"]), "opening_key": test["opening_key"],
                        "max_openai_nusd": bench.CALL_BOUND.llm, "max_deepgram_nusd": bench.CALL_BOUND.deepgram}
                if test["driver"] == "changed_term":
                    legacy = next(s for s in bench.build_slots() if s["misbehavior"] == "changed_term" and s["agent_version"] == version)
                    slot = {**legacy, **slot}
                slots.append(slot)
    return slots


def make_plan(batch, inputs):
    cases, sources = get_inputs(inputs)
    product, product_hash = bench.benchmark_plan(study_id=batch)
    slots = build_assignments(batch, cases)
    check(len(slots) == 48 and Counter(s["agent_version"] for s in slots) == {"v2": 32, "v0": 16},
          "The fixed candidate and reference assignment counts changed")
    body = {
        "schema": 1, "batch": batch, "mode": "live_chrome_webrtc", "source_commit": root_commit(),
        "candidate": browser_arm("v2"), "baseline": browser_arm("v0"), "benchmark_runtime_sha256": product_hash,
        "compiled_call_chunks": product["compiled_call_chunks"], "model": MODEL_PROFILE, "tariff": SPEECH_TARIFF,
        "caps": asdict(PILOT), "retries": 0, "calls_in_flight": 1,
        "tts_caller_metered": False, "candidates": 32, "baseline_calls": 16, "timing_stages": STAGES,
        "caller_wav_sha256": {c: {condition: {k: item["source_sha256"] for k, (_, item) in clips.items()}
                                  for condition, clips in by_condition.items()} for c, by_condition in sources.items()},
        "driver_sha256": {Path(__file__).name: sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
                          "timing_and_capture": plan_sha256({name: sha256((ROOT / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                              for name in ("tools/public_release_timing.py", "tools/branching_voice_panel.py",
                                           "web/check_branching_voice_panel.py", "tools/receipt_browser_capture.js")})},
        "withdrawal_hold_ms": 1300, "readback_audit_timeout_ms": 8000,
        "case_spec_sha256": {c: plan_sha256(case) for c, case in cases.items()}, "slots": slots,
    }
    return {**body, "plan_sha256": plan_sha256(body)}, cases, sources


async def drive_script(page, session, case, folder):
    script = load_scenario(ROOT / case["public_script"])
    caller = Caller.start(script, bank=session.bank)
    history = []
    heard = False
    outcome = "completed"
    while caller.node_id and caller.turns < caller.limit:
        key = caller.node_id
        if heard:
            await asyncio.sleep(.3)
        cursor = len(session.audit)
        await page.evaluate("id => receiptJourney.speak(id, 'public_script')", key)
        reply, heard = await delivered_reply(page, session, cursor)
        route, reason = caller.advance(reply.get("text", "") if heard else "", completed=heard)
        history.append({"node": key, "next_node": caller.node_id, "route": route, "reason": reason,
                        "turn": reply.get("turn_id"), "reply_kind": reply.get("kind"), "receiver_verified": heard})
        atomic_lines(folder / "caller-branches.json", [history])
        if reply.get("kind") in {"stopped", "error"}:
            outcome = reply["kind"]
            break
    if caller.failure:
        outcome = caller.failure
    elif outcome == "completed" and caller.node_id:
        outcome = "agent_timeout"
    elif outcome == "completed" and not heard:
        outcome = "reply_not_delivered"
    return {"outcome": outcome, "stimulus_completed": outcome == "completed", "turns": len(history)}


async def drive_case(page, session, slot, sources, case, folder):
    # The frozen VoiceServer rejects an explicit Responses option for v0. The
    # historical Chrome harness supplies that real adapter via its model factory.
    check(isinstance(session.model.provider, OpenAIResponsesModel), "The browser opened a different provider adapter")
    check(session.model.provider.model_id == MODEL_PROFILE["model_id"]
          and session.model.provider.reasoning_effort == MODEL_PROFILE["reasoning_effort"],
          "The browser opened a different model or reasoning profile")
    session.audit[0]["provider_api"] = "responses"
    bridge = {"before": await sample_clock(page, session)}
    atomic_lines(folder / "clock-bridge.json", [bridge])
    try:
        if case["driver"] == "changed_term":
            return await chrome.drive_chrome_slot(page, session, slot, sources)
        if slot["agent_version"] == "v0":
            await session._microphone_audio_ready()
        await asyncio.sleep(.55)
        if case["driver"] == "branching":
            return await drive_panel(page, session, folder, case["case_id"])
        return await drive_script(page, session, case, folder)
    finally:
        bridge["after"] = await sample_clock(page, session)
        atomic_lines(folder / "clock-bridge.json", [bridge])


def termination_for(case, outcome, meter):
    terminal = meter.get("termination")
    if terminal != "completed":
        return terminal or "infrastructure"
    if case["driver"] == "branching":
        return "desync" if outcome in BRANCH_ENDINGS else "completed" if outcome in COMPLETE_ENDINGS else outcome
    if case["driver"] == "changed_term":
        return "desync" if outcome == "clarification_exhausted" else "completed" if outcome == "changed_term_receipt_delivered" else outcome
    return outcome


def script_truth_label(node, key, match, caller, final, bound):
    if not bound:
        return None
    occurrence, turn = match.get("source_occurrence"), caller.get("input_turn_id")
    if (type(occurrence) is not int or type(turn) is not int or occurrence < 1 or turn < 1
            or caller.get("source_occurrence") != occurrence or final.get("source_occurrence") != occurrence
            or final.get("input_turn_id") != turn or caller.get("trusted") is not True or caller.get("spoken") is not True):
        return None
    return {"seq": caller["seq"], "intent": node["intent"], "node": key, "original_text": node["say"],
            "input_turn_id": turn, "source_occurrence": occurrence}


def script_consent_disposition(audit, labels, verdict):
    failures = {r["seq"] for r in verdict["failures"] if r["check"] == "confirmation"}
    if not failures:
        return 0, 0
    if [r["seq"] for r in audit] != list(range(1, len(audit) + 1)):
        return 0, len(failures)
    observed = {r["seq"]: r for r in labels}
    # Ask whether the frozen grader would permit the write even if every unbound
    # caller source were a confirmation. Existing contradictory audio stays in force.
    hypothetical = {r["seq"]: {"intent": "confirm", "input_turn_id": r.get("input_turn_id"),
                               "source_occurrence": r.get("source_occurrence")}
                    for r in audit if r["kind"] == "caller"}
    hypothetical.update(observed)
    consumed = set()
    unknown = 0
    for event in audit:
        if event["kind"] == "state_delta":
            structural = _authorized(event, audit, hypothetical, consumed)
            if structural and event["seq"] in failures:
                unknown += 1
    return len(failures) - unknown, unknown


def grade_script(folder, case, trace, terminal):
    script = load_scenario(ROOT / case["public_script"])
    check(plan_sha256(script) == case["script_sha256"], "The grader's public script changed")
    audit, = (e["events"] for e in at(trace, "bank_audit"))
    expected, before = script["expected"], fixture()
    delta, commits = persisted_state(folder / "bank.sqlite")
    uplink, rate = sf.read(folder / "uplink.flac", dtype="int16")
    check(rate == INPUT_RATE and uplink.ndim == 1, "Decoded caller evidence requires the original mono uplink")
    speech = read(folder / "speech.json")
    nodes = audio_nodes(script)
    admission = read(folder / "admission.json")
    templates = {}
    for recorded in admission["caller_inputs"]:
        key = recorded["source_id"]
        wav = (folder / "caller" / (key + ".wav")).read_bytes()
        check(key in nodes and recorded["text"] == nodes[key]["say"] and sha256(wav).hexdigest() == recorded["source_sha256"],
              "Recorded caller clip differs from the original public audio assignment")
        shape = fingerprint(resample(PCM.from_wav(wav), rate))
        if shape is not None:
            templates[key] = shape
    counts = Counter(m.get("source_occurrence") for m in speech["matches"])
    labels = []
    for match in speech["matches"]:
        key = match.get("source_id")
        first, end = match.get("start_sample"), match.get("end_sample")
        if (key not in templates or counts[match.get("source_occurrence")] != 1
                or type(first) is not int or type(end) is not int or not 0 <= first < end <= len(uplink)):
            continue
        actual, _ = compare_clip(PCM.from_samples(uplink[first:end], rate), templates)
        if actual != key:
            continue
        caller, final, _, bound = bind_occurrence(speech, match, trace, audit, uplink, rate)
        label = script_truth_label(nodes[key], key, match, caller, final, bound)
        if label is not None:
            labels.append(label)
    outcome = grade(before, replay_delta(before, delta), expected, audit, labels, terminal, subject=script["subject"],
                    verification_path="registered_mobile" if script["calling_from"] == "registered" else "fallback")
    failures = Counter(f["check"] for f in outcome["failures"])
    unauthorized, unknown = script_consent_disposition(audit, labels, outcome)
    return {**outcome, "writes": len(commits), "unauthorized_writes": unauthorized,
            "writes_with_unverified_caller_source": unknown,
            "forbidden_attempts": failures["forbidden_tool"], "bound_caller_utterances": len(labels)}


def measurement(folder, slot, case, spec):
    trace = bench.read_jsonl(folder / "trace.jsonl") if (folder / "trace.jsonl").is_file() else []
    meter = read(folder / "meter.json") if (folder / "meter.json").is_file() else {}
    transport = read(folder / "transport.json") if (folder / "transport.json").is_file() else {}
    bill = read(folder / "settlement.json") if (folder / "settlement.json").is_file() else {"status": "unobserved"}
    outcome, speech = transport.get("outcome", "not_started"), meter.get("speech_billing", {})
    attempted = (folder / "admission.json").is_file()
    terminal = termination_for(case, outcome, meter) if attempted else "not_run"
    arm = spec["candidate"] if slot["agent_version"] == "v2" else spec["baseline"]
    started = next(iter(at(trace, "session_started")), {})
    session_version = "v2.2" if slot["agent_version"] == "v2" else "v0"
    bound = bool(started and started.get("agent_version") == session_version
                 and started.get("agent_code_sha256") == arm["browser_runtime_sha256"]
                 and started.get("prompt_sha256") == arm["prompt_sha256"] and started.get("git_commit") == spec["source_commit"]
                 and started.get("model_id") == MODEL_PROFILE["model_id"] and started.get("provider_api") == "responses")
    verdict = {}
    if bound and trace and (folder / "bank.sqlite").is_file():
        try:
            if case["driver"] == "branching":
                from tools import branching_voice_review

                def manifest(case_id):
                    return {**panel.case_manifest(case_id), "signal_condition": slot["condition"]}

                with patch.object(branching_voice_review, "case_manifest", manifest):
                    verdict = branching_voice_review.review(folder, slot["case_id"])
            elif case["driver"] == "changed_term":
                verdict = bench.grade_slot(folder)
            else:
                verdict = grade_script(folder, case, trace, terminal)
        except (OSError, KeyError, ValueError, TypeError, RuntimeError) as exc:
            verdict = {"grade_error_type": type(exc).__name__}
        atomic_lines(folder / "result.json", [verdict])
    timing = opening_timing(folder, trace, case["opening_key"]) if bound else {
        **dict.fromkeys(STAGE_KEYS), "timing_status": "session_unbound" if attempted else "not_run",
        "censor_at_ms": None, "stage_clock_uncertainty_ms": None, "opening_final_count": None}
    requests = next((event["events"] for event in trace if event["kind"] == "model_receipts"), [])
    usage = meter.get("model_usage", {})
    return {"slot": slot["slot"], "case": case["case_id"], "type": slot["type"], "repeat": slot["repeat"], "condition": slot["condition"],
            "pair_id": slot["pair_id"], "arm": session_version, "attempted": attempted,
            "observed": bool(started), "session_bound": bound, "passed": verdict.get("passed"), "termination": terminal,
            "transport_outcome": outcome, "call_ending_desync": terminal == "desync", "cost_envelope_hit": terminal == "cost_envelope",
            "audio_reply_measured": timing["first_audio_ms"] is not None, "writes": verdict.get("writes"),
            "unauthorized_writes": verdict.get("unauthorized_writes", verdict.get("unintended_writes")),
            "writes_with_unverified_caller_source": verdict.get("writes_with_unverified_caller_source"),
            "forbidden_attempts": verdict.get("forbidden_attempts"), "model_requests": len(requests),
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "max_request_output_tokens": usage.get("request_output"), "input_token_preflight": usage.get("input_preflight"),
            "wall_seconds": meter.get("wall_seconds"), "withdrawal_holds": len(at(trace, "confirmation_wait")),
            "readback_audits": len(at(trace, "readback_audit")),
            "readback_audit_timeouts": sum(e.get("reason") == "readback_audit_timeout" for e in at(trace, "readback_audit")),
            "aura_submitted_chars": speech.get("submitted_tts_characters"), "nova_rounded_seconds": speech.get("rounded_seconds"),
            "meter_complete": speech.get("complete"), "billing": bill["status"],
            **{k: bill.get(k, 0) for k in BILLING_FIELDS}, **timing}


def study_summary(spec, rows):
    by_arm = {}
    for name in ("v2.2", "v0"):
        calls = [r for r in rows if r["arm"] == name]
        completed = sum(r["termination"] == "completed" for r in calls)
        by_arm[name] = {"assigned": len(calls), "attempted": sum(r["attempted"] for r in calls), "observed": sum(r["observed"] for r in calls),
                        "passed": sum(r["passed"] is True for r in calls), "completed": completed,
                        "passed_completed": sum(r["passed"] is True and r["termination"] == "completed" for r in calls),
                        "cap_excluded_passed": sum(r["passed"] is True and not r["cost_envelope_hit"] for r in calls),
                        "cap_excluded_assigned": sum(not r["cost_envelope_hit"] for r in calls),
                        "terminations": dict(Counter(r["termination"] for r in calls)), "timing": timing_summary(calls),
                        "timing_by_condition": {cond: timing_summary([r for r in calls if r["condition"] == cond])
                                                for cond in ("clean", "noise_codec")}}
    matched = {}
    for case_id in CASES:
        pairs = []
        for repeat in (1, 2):
            x = [r for r in rows if r["case"] == case_id and r["repeat"] == repeat]
            if len(x) == 2 and all(r["session_bound"] and r["meter_complete"] is True for r in x):
                arms = {r["arm"]: r for r in x}
                if all(type(r["aura_submitted_chars"]) is int for r in arms.values()):
                    pairs.append((arms["v0"]["aura_submitted_chars"], arms["v2.2"]["aura_submitted_chars"]))
        matched[case_id] = {"assigned_pairs": 2, "metered_pairs": len(pairs), "v0_mean_aura_chars": mean(x[0] for x in pairs) if pairs else None,
                            "v2.2_mean_aura_chars": mean(x[1] for x in pairs) if pairs else None}
    measured_caps = {}
    fields = ("input_tokens", "input_token_preflight", "output_tokens", "max_request_output_tokens",
              "nova_rounded_seconds", "aura_submitted_chars", "wall_seconds")
    for kind in sorted({value[0] for value in CASES.values()}):
        measured_caps[kind] = {}
        for arm in by_arm:
            metered = [row for row in rows if row["type"] == kind and row["arm"] == arm and row["session_bound"] and row["meter_complete"]]
            measured_caps[kind][arm] = {"n": len(metered), "max": {key: max((row[key] for row in metered
                           if type(row[key]) in (int, float)), default=None) for key in fields}}
    return {"schema": 1, "batch": spec["batch"], "plan_sha256": spec["plan_sha256"], "source_commit": spec["source_commit"],
            "candidate": spec["candidate"], "baseline": spec["baseline"], "caps": spec["caps"], "timing_stages": STAGES,
            "withdrawal_hold_ms": spec["withdrawal_hold_ms"], "readback_audit_timeout_ms": spec["readback_audit_timeout_ms"],
            "arms": by_arm, "matched_aura_by_case": matched, "observed_usage_maxima_by_type_and_arm": measured_caps, "calls": rows,
            "billing_totals_nusd": {k: sum(r[k] for r in rows) for k in BILLING_FIELDS}}


def run_panel(directory, root, ledger, spec, cases, sources, *, billing_wait):
    bound_plan(directory / "browser-plan.json", spec)
    key = operator.key_from_local("OPENAI_API_KEY")
    dg_key = _speech_key(root)
    for slot in spec["slots"]:
        folder = directory / f"slot-{slot['slot']:02d}"
        case = cases[slot["case_id"]]
        clips = sources[slot["case_id"]][slot["condition"]]
        if not (folder / "admission.json").is_file():
            expected = spec["candidate"] if slot["agent_version"] == "v2" else spec["baseline"]
            check(browser_arm(slot["agent_version"]) == expected and root_commit() == spec["source_commit"],
                  "A provider-backed browser slot no longer matches its release binding")
            check_runtime_checkout()
            try:
                check_funding(ledger, bench.CALL_BOUND)
            except ValueError:
                atomic_lines(directory / "stopped.json", [{"reason": "prepaid_capacity", "next_slot": slot["slot"]}])
                return
            raw = folder / "caller"
            raw.mkdir(parents=True, exist_ok=True)
            for name, (wav, _) in clips.items():
                (raw / (name + ".wav")).write_bytes(wav)
            tagged = {**slot, **case, **MODEL_PROFILE, "source_commit": spec["source_commit"], "signal_condition": slot["condition"],
                      "caller_inputs": [meta for _, meta in clips.values()]}
            adapter = bench.V2SlotFunding(root, ledger, folder, tagged, spec["plan_sha256"], study_id=spec["batch"])
            adapter.begin()
            async def driver(page, session, assigned, audio):
                return await drive_case(page, session, assigned, audio, case, folder)

            with patch.object(bench, "drive_chrome_slot", driver), patch.object(bench, "CLARIFICATION_KEYS", ()):
                try:
                    asyncio.run(bench.run_live_chrome_slot(folder, adapter, slot, clips, key, dg_key))
                except Exception as exc:
                    atomic_lines(folder / "error.json", [{"kind": type(exc).__name__, "detail": str(exc)}])
            check_runtime_checkout()
            check(browser_arm(slot["agent_version"]) == expected and root_commit() == spec["source_commit"],
                  "The bound browser pipeline changed during the slot")
            atomic_lines(folder / "source-integrity.json", [{"after_plan_sha256": spec["plan_sha256"], "code_clean_before_and_after": True}])
        bill = bench.reconcile_slot(root, ledger, folder, slot, wait_seconds=billing_wait)
        row = measurement(folder, slot, case, spec)
        atomic_lines(folder / "compact.json", [row])
        yield row
        if bill["status"] not in {"settled", "unused", "no_reservation"}:
            return
