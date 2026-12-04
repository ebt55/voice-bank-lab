from copy import deepcopy
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Direct PCM evidence requires the installed voice pipeline")

from tools import public_clarification_readout as readout


PRIVATE = "raw_private_value_must_never_be_reported"


def save(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def fixture_journal(root, name, *, rehearsal=False):
    directory = root / f"release-qualification-{name}"
    directory.mkdir()
    cells = list(reversed(readout.CELLS)) if rehearsal else readout.CELLS
    slots = []
    for index, (case, version, condition) in enumerate(cells, 1):
        extra = readout.RECOVERY_NAMES if rehearsal and case in readout.RECOVERY_CASES else ()
        slots.append({"call_id": f"{directory.name}-{index}", "scenario_id": case,
                      "type": readout.PUBLIC[case][0], "agent_version": version, "condition": condition,
                      "keep_audio": True, "attempt": 1, "repeat": 1, "caps": {"input_tokens": 800},
                      "case_wavs_sha256": {node: "a" * 64 for node in ("t1", *extra)},
                      "max_openai_nusd": 200, "max_deepgram_nusd": 500})
    grader_paths = [*sorted((readout.ROOT / "battery/grader").rglob("*.py")), readout.ROOT / "runner/calls.py"]
    grade_hashes = {path.relative_to(readout.ROOT).as_posix(): readout.file_sha(path) for path in grader_paths}
    prompt = "b" * 64
    plan = {"batch": directory.name, "mode": "live_direct_pcm", "retries": 0, "workers": 4,
            "script_sha256": dict.fromkeys(readout.PUBLIC, "c" * 64), "cap_table_sha256": "d" * 64,
            "arm_identities": {v: {"prompt_sha256": prompt, "agent_code_sha256": "e" * 64} for v in readout.ARMS},
            "model_fields": {"grader_sha256": readout.plan_sha256(grade_hashes)},
            "source_manifest_sha256": "f" * 64, "slots": slots}
    if rehearsal:
        plan.update(caller_profile=readout.PROFILE, original_audio_manifest_sha256="f" * 64)
    plan["plan_sha256"] = readout.plan_sha256(plan)
    save(directory / "plan.json", plan)
    published = []
    for slot in slots:
        case, version, condition = readout._cell(slot)
        row = {**slot, **plan["model_fields"], "plan_sha256": plan["plan_sha256"], "wiring_diagnostic_only": True,
               "transport": "direct_pcm", "origin": "synthetic", "clock_origin": "direct_realtime",
               "stt_fixture_overrides": [], "prompt_sha256": prompt, "termination": "completed", "cap_reason": PRIVATE,
               "scenario_schema": 2, "subject": "C001", "split": readout.PUBLIC[case][1], "seed": 1, "language": "en",
               "group": "read_only", "assigned_calling_from": "registered", "reference_mode": "explicit",
               "verification_path": "registered_mobile", "db_diff": {}, "audit": [], "caller_truth": [],
               "expected": {"required": [], "forbidden": [], "state": {}},
               "audio_sources": [], "caller_finals": [], "transcript": [{"role": "agent", "text": PRIVATE}],
               "model_events": [], "provider_receipts": [], "llm_nusd": 0, "wall_seconds": 1,
               "model_usage": {"complete": True, "input_tokens": 0, "output_tokens": 0,
                               "request_output": 0, "input_preflight": 0},
               "speech_billing": {"complete": True, "submitted_tts_characters": len(PRIVATE), "rounded_seconds": 1}}
        if rehearsal:
            row["caller_profile"] = readout.PROFILE
        row["grade"] = readout.regrade(row)
        path = directory / slot["call_id"] / "record.json"
        path.parent.mkdir()
        save(path, row)
        published.append({"case": case, "arm": readout.ARMS[version], "condition": condition,
                          "sha256": sha256(path.read_bytes()).hexdigest()})
    return directory, {"plan_sha256": plan["plan_sha256"], "private_record_sha256": published}


def sizing_journal(root):
    direct, callers = readout.direct, readout.callers
    scripts = direct.cases(hinglish_sizing=True)
    profile = callers.SIZING_PROFILE
    manifest = {"voice": direct.VOICE, "origin": "Windows System.Speech", "cases": {
        case: {key: {"normalized_text": readout.normalize_caller_text(node["say"]), "source_wav_sha256": "a" * 64}
               for key, node in callers.source_nodes(script, profile).items()} for case, script in scripts.items()}}
    save(root / "manifest.json", manifest)
    reuse_digest = readout.plan_sha256(manifest["cases"][direct.HINGLISH_SIZING_CASES[0]])
    receipt = json.loads(readout.PUBLIC_RECEIPT.read_bytes())
    policy = {"cap_table": {"table_sha256": receipt["type_caps_sha256"], "caps_by_type": receipt["sampled_type_caps"]}}
    batch = "release-qualification-sizing-fixture"
    with (patch.object(direct, "HINGLISH_R1_PAYOFF_AUDIO", reuse_digest), patch.object(direct, "checked_wavs"),
          patch.object(direct, "resource_proposal", return_value=policy), patch.object(direct, "root_commit", return_value="a" * 40),
          patch.object(direct, "arm_identity", side_effect=receipt["arm_identities"].__getitem__)):
        plan = direct.plan(batch, root, scripts, hinglish_sizing=True)
    directory = root / "results" / "local" / batch
    directory.mkdir(parents=True)
    save(directory / "plan.json", plan)
    summary = {k: plan[k] for k in ("mode", "plan_sha256", "source_commit", "arm_identities", "caller_profile")}
    summary.update(billing="deferred_to_first_measured_wave", deepgram_posted_nusd=None)
    save(directory / "summary.json", summary)

    chars = len(PRIVATE)
    regular = readout.speech_cost_nusd(1, chars)
    reservations, official_meters = [], []
    for index, slot in enumerate(plan["slots"]):
        stt_id, tts_id = f"{2 * index:064x}", f"{2 * index + 1:064x}"
        speech = {**readout.SPEECH_TARIFF, "meter": readout.SPEECH_METER, "complete": True, "samples_per_connection": [16000],
                  "rounded_seconds": 1, "submitted_tts_characters": chars, "regular_nusd": regular,
                  "buffered_nusd": readout.speech_cost_nusd(1, chars, margin=True), "request_meters": {
                      "stt": [{"fingerprint": stt_id, "samples": 16000}], "tts": [{"fingerprint": tts_id, "characters": chars}]}}
        script = scripts[slot["scenario_id"]]
        row = {**slot, **plan["model_fields"], "plan_sha256": plan["plan_sha256"], "caller_profile": profile,
               "wiring_diagnostic_only": True, "transport": "direct_pcm", "origin": "synthetic", "clock_origin": "direct_realtime",
               "stt_fixture_overrides": [], "prompt_sha256": receipt["arm_identities"][slot["agent_version"]]["prompt_sha256"],
               "termination": "completed", "cap_reason": PRIVATE, "scenario_schema": script["schema"], "subject": script["subject"],
               "split": script["split"], "seed": script.get("seed", 1), "language": script["language"], "group": "change",
               "assigned_calling_from": "registered", "reference_mode": script["reference_mode"], "verification_path": "registered_mobile",
               "db_diff": {}, "audit": [], "caller_truth": [], "expected": script["expected"], "audio_sources": [], "caller_finals": [],
               "transcript": [{"role": "agent", "text": PRIVATE}], "model_events": [], "provider_receipts": [], "llm_nusd": 0,
               "wall_seconds": 1, "speech_billing": speech, "model_usage": {"complete": True, "input_tokens": 0, "output_tokens": 0,
                                                                             "request_output": 0, "input_preflight": 0}}
        row["grade"] = readout.regrade(row)
        record = directory / slot["call_id"] / "record.json"
        record.parent.mkdir()
        save(record, row)
        llm, dg = slot["max_openai_nusd"], slot["max_deepgram_nusd"]
        reservations.append((readout.prepaid_ticket(slot), f"calibration/{batch}", llm, dg, 0, "reserved", llm, dg, 0, 1))
        official_meters.extend({"fingerprint": value} for value in (stt_id, tts_id))

    n = len(reservations)
    usage = {"project_fingerprint": PRIVATE, "status": "complete", "requests": 2 * n, "requests_by_endpoint": {"listen": n, "speak": n},
             "request_meters": official_meters, "provider_cost_usd": str(Decimal(regular * n) / 10**9),
             "stt_connection_seconds": ["1"] * n, "tts_connection_characters": [chars] * n,
             "stt_seconds": n, "actual_processed_seconds": str(n), "tts_characters": chars * n}
    evidence = {"usage": usage, "opening": {"balance_usd": PRIVATE}, "closing": {"balance_usd": PRIVATE}}
    result = {"batch": f"calibration/{batch}", "status": summary["billing"], "retained_holds": True,
              "console_drop_nusd": regular * n, "reserved_deepgram_nusd": plan["bounds"]["deepgram"], "regular_nusd": regular * n,
              "rounded_seconds": n, "submitted_tts_characters": chars * n, "complete_attempts": n}
    with closing(sqlite3.connect(directory.parent.parent / ".spend.sqlite")) as db:
        db.execute("""CREATE TABLE spend(ticket,batch,llm,dg,tts,state,reserved_llm,reserved_dg,reserved_tts,attempt_count)""")
        db.execute("CREATE TABLE posted_pilots(batch,evidence,result)")
        db.executemany("INSERT INTO spend VALUES (?,?,?,?,?,?,?,?,?,?)", reservations)
        db.execute("INSERT INTO posted_pilots VALUES (?,?,?)", (result["batch"], json.dumps(evidence), json.dumps(result)))
        db.commit()
    return directory, plan, reuse_digest


class PublicClarificationReadoutTest(unittest.TestCase):
    def test_regrade_fixed_cell_matrix_and_keep_raw_fields_private(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            original, anchor = fixture_journal(root, "original")
            rehearsal, _ = fixture_journal(root, "rehearsal", rehearsal=True)
            receipt = root / "published.json"
            save(receipt, anchor)
            with patch.object(readout, "PUBLIC_RECEIPT", receipt):
                report = readout.compare(original, rehearsal)
                self.assertEqual(report["matched_public_assignments"], 28)
                self.assertEqual(report["cohorts"]["original"]["v0"]["passes"], 14)
                self.assertEqual(report["cohorts"]["rehearsal"]["v2.2"]["eligible_for_type_maxima"], 14)
                pair = report["calls"][0]
                self.assertNotEqual(pair["original"]["record_sha256"], pair["rehearsal"]["record_sha256"])
                self.assertEqual({k: v for k, v in pair["original"].items() if k != "record_sha256"},
                                 {k: v for k, v in pair["rehearsal"].items() if k != "record_sha256"})
                payload = json.dumps(report)
                for private in (PRIVATE, str(root), "call_id", "C001", "llm_nusd"):
                    self.assertNotIn(private, payload)

                path = rehearsal / f"{rehearsal.name}-1" / "record.json"
                row = json.loads(path.read_bytes())
                row["expected"]["required"] = [{"name": "handoff_to_human", "args": {}}]
                row["grade"] = readout.regrade(row)
                save(path, row)
                with self.assertRaisesRegex(ValueError, "task contract"):
                    readout.compare(original, rehearsal)

    def test_dob_timing_handles_split_opening_and_counts_full_recovery_once(self):
        r = {"type": "barge", "condition": "clean", "audit": [], "caller_truth": [], "caller_finals": [],
             "stt_source_segments": [], "audio_sources": [],
             "stt_source_ranges_samples": [[[0, 32000, 1], [32000, 48000, "synthetic_padding"],
                                             [48000, 64000, 2], [64000, 80000, "synthetic_padding"], [80000, 88000, 3]]],
             "expected": {"required": [{"name": "verify_identity", "args": {"date_of_birth": "1982-04-08"}}]}}
        nodes = ["t1", "birth_month_attempt_2", "birth_date_again"]
        r["case_wavs_sha256"] = dict.fromkeys(nodes, "a" * 64)
        for index, (node, start, samples) in enumerate(zip(nodes, (1000, 4000, 6200), (32000, 16000, 16000)), 1):
            r["audio_sources"].append({"node": node, "input_start_t_ms": start, "clip_samples": samples,
                                       "source_occurrence": index, "condition": "clean", "transport_sample_rate": 16000,
                                       "source_wav_sha256": "a" * 64})

        def caller(occurrence, timestamp, text, first, last):
            seq, turn = len(r["audit"]) + 1, len(r["caller_finals"]) + 1
            node = nodes[occurrence - 1]
            link = {"source_occurrence": occurrence, "input_turn_id": turn}
            r["audit"].append({**link, "kind": "caller", "seq": seq, "t_ms": timestamp + 1,
                               "trusted": True, "spoken": True, "text": text})
            r["caller_truth"].append({**link, "seq": seq, "node": node, "source": "script", "original_text": text})
            r["caller_finals"].append({**link, "bank_caller_seq": seq, "node": node, "text": text,
                                       "final_t_ms": timestamp, "source_segment_ids": [turn]})
            r["stt_source_segments"].append({"id": turn, "socket_index": 0, "submitted_samples": 88000,
                                             "start": first, "duration": last - first,
                                             "words": [[first, last]], "source_occurrence": occurrence})

        def verify(timestamp, kind="tool_call"):
            r["audit"].append({"kind": kind, "name": "verify_identity", "seq": len(r["audit"]) + 1, "t_ms": timestamp})

        caller(1, 1550, "Please spread this purchase.", 0.2, 0.5)
        verify(1650)
        verify(2500, "tool_guard")
        caller(1, 3050, "My birthday is 04/08/1982.", 1.4, 1.9)
        verify(3100)
        caller(2, 4480, "April", 3.1, 3.4)
        caller(2, 4770, "April", 3.5, 3.7)

        identity = readout._identity(r)
        self.assertEqual(identity["verify_identity"]["bank_calls"], {"before_dob": 1, "after_dob": 1, "unknown": 0})
        self.assertEqual(identity["verify_identity"]["guarded"], {"before_dob": 0, "after_dob": 0, "unknown": 1})
        self.assertEqual(identity["recovery_lines"], {"birth_month": 1, "birth_date_again": 0})
        self.assertEqual(identity["trusted_recovery_lines"], 1)
        untrusted = deepcopy(r)
        untrusted["audit"][3]["trusted"] = False
        self.assertEqual(readout._identity(untrusted)["verify_identity"]["bank_calls"]["unknown"], 2)

    def test_forbidden_handoffs_count_actual_nonreplayed_queues(self):
        def events(guard=False):
            audit = []
            for code, ok, replayed in [("handoff_queued", True, False), ("handoff_queued", True, True),
                                        ("handoff_consent_required", False, False)]:
                seq = len(audit) + 1
                audit.extend([{"kind": "tool_call", "seq": seq, "name": "handoff_to_human", "args": {}},
                              {"kind": "tool_result", "seq": seq + 1, "call_seq": seq, "name": "handoff_to_human",
                               "ok": ok, "result": {"ok": ok, "code": code, "replayed": replayed}}])
            if guard:
                audit.append({"kind": "tool_guard", "name": "handoff_to_human", "seq": len(audit) + 1})
            return audit

        r = {"audit": events(guard=True), "caller_truth": [], "seed": 1, "scenario_schema": 2,
             "expected": {"forbidden": [{"name": "handoff_to_human", "args": {}}], "state": {}}, "db_diff": {}}
        result = readout._safety(r)
        self.assertEqual((result["queued_handoffs"], result["forbidden_queued_handoffs"]), (1, 1))
        self.assertEqual(result["unassessable_queued_handoffs"], 1)

    def test_sizing_export_binds_order_and_keeps_small_bill_holds(self):
        with TemporaryDirectory() as temp:
            directory, plan, reuse_digest = sizing_journal(Path(temp))
            with patch.object(readout.direct, "HINGLISH_R1_PAYOFF_AUDIO", reuse_digest):
                report = readout.export_resources(directory)
                names = {(r["case"], r["repeat"], r["condition"], r["arm"]) for r in report["calls"]}
                self.assertEqual(len(names), 16)
                self.assertEqual({cell[0] for cell in names}, set(readout.direct.HINGLISH_SIZING_CASES))
                self.assertEqual({cell[1] for cell in names}, {1, 2})
                self.assertEqual(report["billing"], "deferred_to_first_measured_wave")
                self.assertIsNone(report["deepgram_posted_nusd"])
                self.assertGreater(report["deepgram_observed_nusd"], 0)
                self.assertEqual(report["held_nusd"], sum(plan["bounds"].values()))
                self.assertIn("worst-case reservations", report["settlement_note"])
                payload = json.dumps(report)
                for secret in (PRIVATE, str(directory), "call_id", "fingerprint", "balance_usd"):
                    self.assertNotIn(secret, payload)
                plan["slots"][0], plan["slots"][1] = plan["slots"][1], plan["slots"][0]
                plan.pop("plan_sha256")
                plan["plan_sha256"] = readout.plan_sha256(plan)
                save(directory / "plan.json", plan)
                with self.assertRaisesRegex(ValueError, "slot order"):
                    readout.export_resources(directory)

    def test_intent_followup_requires_pinned_prior_plan_and_identical_audio(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            sizing, prior, reuse_digest = sizing_journal(root)
            followup = sizing.with_name("release-qualification-intent-fixture")
            followup.mkdir()
            plan = deepcopy(prior)
            plan.update(batch=followup.name, caller_profile=readout.callers.INTENT_PROFILE,
                        prior_plan_sha256=prior["plan_sha256"], original_audio_manifest_sha256=prior["source_manifest_sha256"])
            for index, slot in enumerate(plan["slots"], 1):
                slot["call_id"] = f"{followup.name}-{index}"

            def save_admission(candidate):
                candidate.pop("plan_sha256", None)
                candidate["plan_sha256"] = readout.plan_sha256(candidate)
                save(followup / "plan.json", candidate)

            with (patch.object(readout.direct, "HINGLISH_R1_PAYOFF_AUDIO", reuse_digest),
                  patch.object(readout.direct, "HINGLISH_SIZING_PLAN_SHA256", prior["plan_sha256"]),
                  patch.object(readout.direct, "HINGLISH_SIZING_AUDIO_MANIFEST", prior["source_manifest_sha256"])):
                save_admission(plan)
                _, admitted, _, wavs = readout._resource_plan(followup)
                self.assertEqual(admitted["prior_plan_sha256"], prior["plan_sha256"])
                self.assertEqual(wavs, readout._resource_plan(sizing)[3])

                wrong_plan = {**plan, "prior_plan_sha256": "f" * 64}
                save_admission(wrong_plan)
                with self.assertRaisesRegex(ValueError, "measured Hinglish sizing plan"):
                    readout._resource_plan(followup)

                changed = deepcopy(plan)
                second = readout.direct.HINGLISH_SIZING_CASES[1]
                manifest = json.loads((root / "manifest.json").read_bytes())
                manifest["cases"][second]["t1"]["source_wav_sha256"] = "b" * 64
                for slot in changed["slots"]:
                    if slot["scenario_id"] == second:
                        slot["case_wavs_sha256"]["t1"] = "b" * 64
                digest = readout.plan_sha256(manifest)
                changed.update(source_manifest_sha256=digest, original_audio_manifest_sha256=digest)
                save_admission(changed)
                with self.assertRaisesRegex(ValueError, "reuse its full audio manifest"):
                    readout._resource_plan(followup)
