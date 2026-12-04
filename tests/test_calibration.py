from dataclasses import asdict, replace
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import io
import json
from pathlib import Path
import shutil
import tempfile
from threading import Barrier, Event, Thread
import unittest
from unittest.mock import patch

from agent import Agent, ModelReply, OpenAIChatModel, ScriptedModel, TokenUsage, ToolCall
from agent.model import MODEL_ID, COMPARISON_MODEL, REASONING_EFFORT, CompletionLimit, reasoning_effort_for
from bank import Bank
from battery.scenario import load_pack
from runner.budget import (CALIBRATION_CAP, MODEL_RATES, Bound, BudgetExceeded, Caps, Ledger, MeteredAudioFailure, MeteredModel,
                           SPEECH_METER, SPEECH_TARIFF, ceiling, dollars, prepaid_ticket, require_prepaid, speech_cost_nusd)
from runner.calibration import (AREA, CURRENT_READBACK_POLICY, HISTORICAL_AREA, HISTORICAL_PROFILE, PILOT, PROFILE,
                                PREVIOUS_READBACK_RECHECK, READBACK_POLICY, READBACK_SCHEMA_DIAGNOSTIC, ROOT, STAGES,
                                PendingTextSample, active_agent_code_sha256, active_tool_schemas_sha256, apply_speech_forecast,
                                candidate_results, decision_from_rows,
                                digest, forecast, historical_cap_stage_rows, pin_profile, readbacks, recorded_decision,
                               run_stage, save_decision, select_cases, stage_directory, stage_plan, stage_rows,
                               study_caps, study_profile)
from runner.calls import text_call
from runner.journal import run_batch


def measured_speech(seconds, chars):
    return {**SPEECH_TARIFF,"meter":SPEECH_METER,"complete":True,"samples_per_connection":[seconds*16000],"rounded_seconds":seconds,
            "submitted_tts_characters":chars,"regular_nusd":speech_cost_nusd(seconds,chars),
            "buffered_nusd":speech_cost_nusd(seconds,chars,margin=True)}


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def install_owner_policy_fixture(self):
        shutil.copytree(ROOT / "battery/scenarios", self.root / "battery/scenarios")
        self.install_policy_archives(self.root)
        for stage, name in (("primary", "primary-text"), ("comparison", "comparison-text")):
            directory = stage_directory(self.root, stage)
            directory.mkdir(parents=True)
            shutil.copyfile(ROOT / READBACK_POLICY.parent / f"{name}.jsonl", directory / "calls.jsonl")
        raw_decision = self.root / AREA / "readback-decision.json"
        shutil.copyfile(ROOT / READBACK_POLICY.parent / raw_decision.name, raw_decision)
        return raw_decision

    def install_policy_archives(self, destination):
        for path in (READBACK_POLICY, CURRENT_READBACK_POLICY, PREVIOUS_READBACK_RECHECK, READBACK_SCHEMA_DIAGNOSTIC):
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, target)

    def test_owner_policy_preserves_measured_decision_and_requires_fresh_recheck_receipts(self):
        raw_path = self.install_owner_policy_fixture()
        raw = raw_path.read_bytes()
        observed = json.loads(raw)
        applied = recorded_decision(self.root)
        self.assertEqual(save_decision(self.root), observed)
        self.assertEqual(raw_path.read_bytes(), raw)
        self.assertEqual(applied["observed_d3"], observed)
        self.assertEqual((observed["failed_recitals"], observed["smokes"], observed["code_spoken"]), (2, 10, False))
        self.assertTrue(applied["code_spoken"])
        self.assertNotEqual(applied["source_sha256"], observed["source_sha256"])
        self.assertEqual(applied["tool_schemas_sha256"], active_tool_schemas_sha256())
        predecessor = json.loads((self.root / READBACK_POLICY).read_bytes())
        self.assertEqual(applied["predecessor_source_sha256"], digest(predecessor))
        self.assertEqual(predecessor["observed_d3"], observed)
        self.assertEqual(len(stage_rows(self.root, "primary")), 13)
        self.assertEqual(len(stage_rows(self.root, "comparison")), 10)

        original = [row for row in stage_rows(self.root, "primary") if row["split"] == "smoke"]
        # Foreign requests cannot qualify merely by moving a row into the new journal.
        rows = [{**row, "call_id": f"test-final-{index}", "calibration_stage": "recheck",
                 "readback_decision": applied, "agent_code_sha256": active_agent_code_sha256(),
                 "grade": {"passed": True}} for index, row in enumerate(original)]
        def put(directory, sample):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "calls.jsonl").write_text("\n".join(map(json.dumps, sample)), encoding="utf-8")

        legacy = self.root / AREA / "recheck"
        final = stage_directory(self.root, "recheck")
        self.assertNotEqual(final, legacy)
        self.assertEqual(final.parent.name, "readback-" + applied["source_sha256"])
        self.assertNotEqual(stage_directory(self.root, "audio"), self.root / AREA / "audio")
        ledger = Ledger(self.root / "test-spend", calibration=True)
        with patch("runner.calibration.run_batch") as batch:
            run_stage(self.root, "recheck", ledger, key="fixture")
        directory, jobs, config, *_ = batch.call_args.args
        self.assertEqual((directory, len(jobs)), (final, 10))
        self.assertEqual(config["readback_decision"], applied)
        self.assertEqual(config["agent_code_sha256"], active_agent_code_sha256())
        put(legacy, rows)
        prior_dir = legacy.parent / ("readback-" + applied["predecessor_source_sha256"]) / "recheck"
        prior_rows = [json.loads(line) for line in (self.root / PREVIOUS_READBACK_RECHECK).read_bytes().splitlines()]
        put(prior_dir, prior_rows)
        self.assertFalse(candidate_results(self.root, applied)["primary"]["operational"])
        put(final, rows)
        self.assertFalse(candidate_results(self.root, applied)["primary"]["operational"])
        put(final, [{**row, "call_id": f"prior-relabeled-{index}", "readback_decision": applied}
                    for index, row in enumerate(prior_rows)])
        self.assertFalse(candidate_results(self.root, applied)["primary"]["operational"])

        for row in rows:
            row["model_events"] = [{**event, "request_id": "fresh-fixture-" + event["request_id"]}
                                   for event in row["model_events"]]
        put(final, rows)
        accepted = candidate_results(self.root, applied)["primary"]
        self.assertTrue(accepted["accepted"])
        self.assertEqual(accepted["receipt_evidence"]["provider_requests"],
                         sum(len(row["model_events"]) for row in rows))

        rows[0]["model_usage"] = {**rows[0]["model_usage"], "input_tokens": 1}
        put(final, rows)
        self.assertFalse(candidate_results(self.root, applied)["primary"]["operational"])
        with patch("runner.calibration.active_agent_code_sha256", return_value="f" * 64):
            with self.assertRaisesRegex(ValueError, "does not match the active model, prompt and agent code"):
                recorded_decision(self.root)
        with patch("runner.calibration.active_tool_schemas_sha256", return_value="f" * 64):
            with self.assertRaisesRegex(ValueError, "does not match the active tool schemas"):
                recorded_decision(self.root)
        raw_path.write_bytes(raw.replace(b'":', b'": ', 1))
        with self.assertRaisesRegex(ValueError, "original D3 decision file"):
            recorded_decision(self.root)
        raw_path.write_bytes(raw)
        comparison = stage_directory(self.root, "comparison") / "calls.jsonl"
        comparison.write_bytes(comparison.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "original read-back policy evidence"):
            recorded_decision(self.root)

    def test_clean_frozen_profile_binds_owner_policy_and_new_smoke_receipts(self):
        self.install_owner_policy_fixture()
        applied = recorded_decision(self.root)
        policy = self.root / CURRENT_READBACK_POLICY
        clean = self.root / "frozen-checkout"
        self.install_policy_archives(clean)
        profile_path = clean / PROFILE
        profile_path.parent.mkdir(parents=True)
        caps = asdict(PILOT)
        deployed = json.loads(policy.read_bytes())["deployed"]
        smokes = {"stage": "recheck", "accepted": True, "operational": True, "usable_smokes": 10,
                  "passed_ten": True, "task_passes": 10,
                  "denominator": 10, "receipt_evidence": {"sample_sha256": "a" * 64, "provider_requests": 10}}
        profile = {**deployed, "schema": 1, "scenario_schema": 2, "reasoning_effort": REASONING_EFFORT,
                   "model_nusd_per_token": list(MODEL_RATES[MODEL_ID]), "accepted_smokes": smokes,
                   "caps": caps, "maxima": {key: 0 for key in caps}, "readback_decision": applied,
                   "speech_policy": "retain_all_until_match"}

        def write(data):
            profile_path.write_text(json.dumps({**data, "profile_sha256": digest(data)}), encoding="utf-8")

        write(profile)
        self.assertFalse((clean / AREA).exists())
        self.assertEqual(recorded_decision(clean), applied)
        for change in ({"readback_decision": applied["observed_d3"]},
                       {"tool_schemas_sha256": None},
                       {"accepted_smokes": {**smokes, "stage": "primary"}},
                       {"accepted_smokes": {**smokes, "receipt_evidence": None}}):
            with self.subTest(change=change):
                write({**profile, **change})
                with self.assertRaisesRegex(ValueError, "receipted final-wiring smokes"):
                    study_profile(clean)
        write(profile)
        current = clean / CURRENT_READBACK_POLICY
        current.unlink()
        with self.assertRaisesRegex(ValueError, "current tool-schema read-back policy is missing"):
            study_profile(clean)
        shutil.copyfile(policy, current)
        (clean / READBACK_SCHEMA_DIAGNOSTIC).unlink()
        with self.assertRaisesRegex(ValueError, "requires its archived schema_diagnostic evidence"):
            study_profile(clean)

    def test_earlier_prompt_evidence_only_supplies_the_approved_type_caps(self):
        from runner.cap_policy import PROPOSAL, TABLE_HASH, approved_policy

        old_journals = {"primary":"primary-text", "recheck":"recheck-text",
                        "recheck-audio":"acoustic-recheck-calls"}
        for stage, stem in old_journals.items():
            destination = self.root / HISTORICAL_AREA / stage / "calls.jsonl"
            destination.parent.mkdir(parents=True)
            archive = ROOT / PROPOSAL.parent / (stem + ".jsonl")
            destination.write_bytes(archive.read_bytes())
        (self.root / PROPOSAL.parent).mkdir(parents=True)
        (self.root / PROPOSAL).write_bytes((ROOT / PROPOSAL).read_bytes())
        self.assertEqual(approved_policy(self.root, historical_cap_stage_rows)["table_sha256"], TABLE_HASH)
        otp_area = self.root / "results/local/calibration-otp-turn"
        (otp_area / "primary").mkdir(parents=True)
        otp_archive = ROOT / PROPOSAL.parent / "otp-turn"
        (otp_area / "primary/calls.jsonl").write_bytes((otp_archive / "primary-text.jsonl").read_bytes())
        (otp_area / "readback-decision.json").write_bytes((otp_archive / "readback-decision.json").read_bytes())
        self.assertEqual(stage_rows(self.root, "primary"), [])
        self.assertEqual(recorded_decision(self.root), {})

        cases = select_cases(ROOT)
        with patch("runner.calibration.select_cases", return_value=cases):
            self.assertEqual(len(stage_plan(self.root, "primary")[0]), 13)
            with self.assertRaises(PendingTextSample):
                stage_plan(self.root, "audio")

        destination = stage_directory(self.root, "primary") / "calls.jsonl"
        destination.parent.mkdir(parents=True)
        destination.write_bytes((self.root / HISTORICAL_AREA / "primary/calls.jsonl").read_bytes())
        with self.assertRaisesRegex(ValueError, "journal does not match the active prompt"):
            save_decision(self.root)
        (self.root / PROFILE.parent).mkdir()
        (self.root / PROFILE).write_bytes((ROOT / HISTORICAL_PROFILE).read_bytes())
        with self.assertRaisesRegex(ValueError, "active prompt does not match the accepted calibration profile"):
            recorded_decision(self.root)

    def test_repaired_audio_uses_all_original_scenarios_and_only_final_wiring_for_caps(self):
        from runner.calibration import digest, summarize
        cases = [{'id': f'case-{i}', 'split': 'smoke' if i < 10 else 'dev'} for i in range(13)]
        decision = {'code_spoken': False}
        def sample(stage):
            comp = stage == 'comparison'
            model = COMPARISON_MODEL if comp else MODEL_ID
            return [{'call_id': stage + s['id'], 'scenario_id': s['id'], 'split': s['split'],
                     'calibration_stage': stage, 'condition': 'clean' if stage.endswith('audio') else 'text',
                     'purpose': 'prefreeze_calibration', 'origin': 'synthetic', 'model_id': model,
                     'readback_decision': decision if stage.endswith('audio') else {}, 'grade': {'passed': True},
                     'termination': 'completed', 'transcript': [], 'audit': [], 'latencies': [],
                     'model_usage': {'complete': True, 'input_tokens': 100, 'output_tokens': 10, 'request_output': 5},
                     'model_events': [{'model_id': model, 'reasoning_effort': reasoning_effort_for(model)}],
                     'speech_billing': measured_speech(3, 20), 'wall_seconds': 300 if stage == 'audio' else 7}
                    for s in (cases[:10] if comp else cases)]
        samples = {stage: sample(stage) for stage in STAGES}
        original = samples['audio']
        reviews = {original[0]['call_id']: {'kind': 'wiring-fixed', 'evidence': 'Source attribution repaired'}}
        ledger = Ledger(self.root / 'spend', calibration=True)
        with (patch('runner.calibration.select_cases', return_value=(cases[:10], cases[10:])),
              patch('runner.calibration.recorded_decision', return_value=decision),
              patch('runner.calibration.candidate_results', return_value={'primary': {'stage': 'primary'}}),
              patch('runner.calibration.miss_dispositions', return_value=reviews),
              patch('runner.calibration.stage_rows', side_effect=lambda root, stage: samples.get(stage, []))):
            self.assertFalse(summarize(self.root, ledger)['calibration_complete'])
            final = [dict(row, replays_audio_sha256=digest(original)) for row in sample('recheck-audio')]
            samples['recheck-audio'] = final[:-1]
            self.assertIsNone(summarize(self.root, ledger)['proposed_caps'])
            samples['recheck-audio'] = final
            result = summarize(self.root, ledger)
            self.assertTrue(result['calibration_complete'])
            self.assertEqual(result['audio_stage_for_caps'], 'recheck-audio')
            self.assertEqual(result['proposed_caps']['wall_seconds'], 14)
            self.assertEqual(result['global_forecast']['audio_sample'], 13)
            final[0]['replays_audio_sha256'] = 'altered'
            self.assertFalse(summarize(self.root, ledger)['calibration_complete'])

    def test_documented_grader_repair_replays_all_ten_without_new_model_outputs(self):
        evidence = ROOT / 'docs/evidence/natural-callers'
        def read(name):
            return [json.loads(line) for line in (evidence / name).read_text(encoding='utf-8').splitlines()]
        primary, final = read('primary-text.jsonl'), read('recheck-text.jsonl')
        decision = json.loads((evidence / 'readback-decision.json').read_text(encoding='utf-8'))
        original_alias = next(r for r in primary if r['scenario_id'] == 'smoke-single-blocked-card-recovered')
        paragraph = next(r for r in final if r['scenario_id'] == 'smoke-barge-replace-confirmation-after-interruption')
        reviews = {r['call_id']: {'kind': 'agent-behaviour', 'evidence': 'Reviewed original transcript'}
                   for r in final if not r['grade']['passed']}
        for row in (original_alias, paragraph):
            reviews[row['call_id']] = {'kind': 'wiring-fixed', 'evidence': 'Reviewed original bank events'}
        def rows(root, stage):
            return {'primary': primary, 'recheck': final}.get(stage, [])
        with patch('runner.calibration.stage_rows', side_effect=rows), patch('runner.calibration.miss_dispositions', return_value=reviews):
            accepted = candidate_results(ROOT, decision)['primary']
            self.assertEqual((accepted['recorded_task_passes'], accepted['task_passes']), (6, 7))
            self.assertEqual(accepted['grade_replay']['calls'], 10)
            self.assertEqual(accepted['grade_replay']['changed'], {paragraph['call_id']: {'recorded': False, 'regraded': True}})
            self.assertTrue(accepted['accepted'])
            extra = next(r for r in final if r['grade']['passed'])
            extra['grade']['passed'] = False
            refused = candidate_results(ROOT, decision)['primary']
            self.assertEqual(refused['unreviewed_changes'], [extra['call_id']])
            self.assertFalse(refused['accepted'])

    def test_same_prompt_with_old_agent_fingerprint_cannot_qualify_current_code(self):
        old_fingerprint = sha256()
        for name in ("v0.py", "otp_input.py", "identity_questions.py"):
            old_fingerprint.update(name.encode("ascii") + b"\0")
            old_fingerprint.update((ROOT / "agent" / name).read_bytes().replace(b"\r\n", b"\n") + b"\0")
        path = stage_directory(self.root, "primary") / "calls.jsonl"
        path.parent.mkdir(parents=True)
        prompt = Agent(ScriptedModel([]), None).prompt_sha256
        row = {"condition":"text", "prompt_sha256":prompt}
        for identity in (None, old_fingerprint.hexdigest()):
            if identity:
                row["agent_code_sha256"] = identity
            path.write_text(json.dumps(row), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "active agent code"):
                stage_rows(self.root, "primary")
        row["agent_code_sha256"] = active_agent_code_sha256()
        path.write_text(json.dumps(row), encoding="utf-8")
        self.assertEqual(stage_rows(self.root, "primary"), [row])

    def test_speech_cap_only_changes_on_a_complete_over_limit_credit_forecast(self):
        path = self.root / 'results/local/limits.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'credit_only': True, 'dg_source_cap': '190'}), encoding='utf-8')
        ledger = Ledger(self.root / 'results', calibration=True, dg_source_cap=dollars(190))
        def summary(amount, complete=True):
            return {'calibration_complete': complete, 'global_forecast': {'required_nusd': {'deepgram': dollars(amount)}}}
        with self.assertRaisesRegex(ValueError, 'Complete'):
            apply_speech_forecast(self.root, ledger, summary(175, False))
        self.assertEqual(apply_speech_forecast(self.root, ledger, summary(150))['cap_nusd'], dollars(150))
        self.assertNotIn('dg_cap', json.loads(path.read_text()))
        self.assertEqual(apply_speech_forecast(self.root, ledger, summary(191))['cap_nusd'], dollars(190))
        config = json.loads(path.read_text())
        self.assertEqual((config['dg_cap'], config['credit_only']), ('190', True))
        self.assertTrue((self.root / AREA / 'deepgram-cap-amendment.json').is_file())

    def test_g1_allows_twelve_distinct_lifetime_tickets_across_restarts(self):
        for index in range(11):
            ledger = Ledger(self.root)
            batch, ticket = f"g1-voice-{index}", str(index)
            ledger.reserve(batch, [(ticket, Bound(llm=1))])
            ledger.reserve(batch, [(ticket, Bound(llm=1))])
        together = Barrier(2)
        def claim_final(i):
            concurrent = Ledger(self.root)
            together.wait(timeout=5)
            try:
                concurrent.reserve(f"g1-voice-final-{i}", [(f"final-{i}",Bound(llm=1))])
            except BudgetExceeded:
                return False
            return True
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(claim_final,range(2))),[False,True])
        reopened = Ledger(self.root)
        reopened.reserve("g1-voice-1", [("1", Bound(llm=1))])
        with self.assertRaisesRegex(BudgetExceeded, "12 G1"):
            reopened.reserve("g1-voice-retry", [("thirteenth", Bound(llm=1))])
        self.assertEqual(reopened.g1_attempts(),12)
        self.assertEqual(reopened.balances()["llm"], dollars(60) - 12)

    def test_g1_forecast_only_adds_unbooked_supplemental_slots_at_the_runtime_rate(self):
        budgets = Ledger(self.root).balances()
        baseline = forecast(Caps(),budgets,g1_booked=12)
        base_rate = ceiling(True)
        for booked, unbooked in ((0,4),(6,4),(8,4),(9,3),(10,2),(11,1),(12,0)):
            plan = forecast(Caps(),budgets,g1_booked=booked)
            extra = {"conversations":unbooked,"llm_nusd":unbooked*7_600_000,"deepgram_nusd":unbooked*109_750_000}
            self.assertEqual(plan["g1_supplement"],extra)
            base_remaining = max(0,8-booked)
            self.assertEqual(plan["calls"],3952+base_remaining+unbooked)
            for key in ("llm","openai","deepgram","deepgram_source"):
                amount = (extra["llm_nusd"]+base_remaining*base_rate.llm if key in ("llm","openai")
                          else extra["deepgram_nusd"]+base_remaining*base_rate.deepgram)
                self.assertEqual(plan["required_nusd"][key]-baseline["required_nusd"][key],amount)

    def test_all_credit_sources_reserved_atomically_and_restart_restores_both_limits(self):
        limits = {"openai_cap":dollars(72), "dg_source_cap":dollars(190)}
        ledger = Ledger(self.root,calibration=True,**limits)
        self.assertEqual(ledger.balances()["calibration"],CALIBRATION_CAP)
        ledger.reserve("A",[("m",Bound(llm=dollars(".35"))),("v",Bound(deepgram=dollars("1.1")))])
        ledger.settle("m",None)
        battery = Ledger(self.root,**limits)
        battery.reserve("study",[("p",Bound(llm=dollars("5")))])
        ledger = Ledger(self.root,calibration=True,**limits)
        # An additional 70 cents crosses the former $2 allowance and is fully funded.
        ledger.reserve("extra",[("metered",Bound(deepgram=dollars(".70")))])
        outstanding = ledger.balances()["calibration"] - dollars(".55")
        ledger.reserve("acoustic",[("audio",Bound(deepgram=outstanding))])
        with self.assertRaises(BudgetExceeded):
            ledger.reserve("B",[("voice",Bound(caller_tts=dollars(".2"))),("retry",Bound(llm=dollars(".35")+1))])
        self.assertEqual(ledger.balances()["calibration"],dollars(".55"))
        ledger.reserve("B",[("voice",Bound(caller_tts=dollars(".55")))])
        self.assertEqual(ledger.balances()["calibration"],0)
        self.assertEqual(ledger.balances()["llm"],dollars("55"))
        self.assertEqual(ledger.balances()["openai"],dollars("66.10"))
        self.assertEqual(ledger.balances()["deepgram_source"],limits["dg_source_cap"] - dollars("1.80") - outstanding)
        with self.assertRaisesRegex(BudgetExceeded,"calibration"):
            ledger.reserve("over",[("one-more",Bound(llm=1))])
        battery.reserve("remaining",[("battery-max",Bound(llm=dollars(55),deepgram=dollars(150)))])
        for name,bound in (("llm",Bound(llm=1)),("deepgram",Bound(deepgram=1))):
            with self.assertRaisesRegex(BudgetExceeded,name):
                battery.reserve("over",[(name,bound)])
        battery.reserve("cache",[("last-credit",Bound(caller_tts=dollars("11.10")))])
        with self.assertRaisesRegex(BudgetExceeded,"openai"):
            battery.reserve("over",[("cash",Bound(caller_tts=1))])
        target = self.root/"another"
        target.mkdir()
        (target/"spend.jsonl").write_bytes((self.root/"spend.jsonl").read_bytes())
        self.assertEqual(Ledger(target,**limits).balances(),ledger.balances())

    def run_audio_fixture(self, ledger, units, *, retry=False, unknown=False):
        out = self.root / "audio-journal"
        config = {"calibration_stage":"audio", "origin":"synthetic", "purpose":"prefreeze_calibration",
                  "model_id":MODEL_ID, "model_nusd_per_token":list(MODEL_RATES[MODEL_ID])}
        bound = Bound(llm=500000,deepgram=dollars(".1"))
        jobs = [({"id":str(i),"split":"smoke" if i<10 else "dev","type":"single","subject":"C001"}, "clean", 1)
                for i in range(13)]
        def trial(scenario, meta):
            if retry and scenario["id"]=="0" and meta["attempt"]==1:
                raise MeteredAudioFailure({"llm_nusd":None, "speech_billing":dict(units, complete=not unknown)})
            return {**meta, "termination":"cost_envelope", "llm_nusd":1234,"speech_billing":units},None
        run_batch(out,jobs,config,ledger,trial,lambda _:bound)
        rows = [json.loads(line) for line in (out/"calls.jsonl").read_text().splitlines()]
        return out, "calibration/"+rows[0]["call_id"].rsplit("-",1)[0], rows

    def test_only_complete_attributable_batch_unlocks_buffered_estimates(self):
        ledger = Ledger(self.root,calibration=True)
        units = measured_speech(61,1500)
        out,batch,rows = self.run_audio_fixture(ledger,units,retry=True)
        prior = ledger.balances()
        def match(drop, *, precision=".01", label=batch, **kwargs):
            return ledger.reconcile_audio(label,dollars(2),dollars(2)-dollars(drop),dollars(precision),journal=out,**kwargs)
        with self.assertRaisesRegex(ValueError,"journal"):
            match(".76",label="g1-voice-any")
        with self.assertRaisesRegex(ValueError,"25 display increments"):
            match(".8",precision=".1")
        with self.assertRaisesRegex(ValueError,"Console drop"):
            match(".80")
        with self.assertRaisesRegex(ValueError,"Usage page"):
            match(".76",usage_seconds=854,usage_characters=1500)
        self.assertEqual(prior,ledger.balances())
        receipt = match(".76",usage_seconds=854,usage_characters=21000)
        self.assertEqual(receipt["complete_attempts"],14)
        buffered = 14 * units["buffered_nusd"]
        self.assertEqual(receipt["buffered_nusd"],buffered)
        self.assertEqual(ledger.balances()["calibration"],CALIBRATION_CAP-buffered-500000-13*1234)
        ledger.audio_estimate(prepaid_ticket(rows[0]),rows[0])
        self.assertEqual(Ledger(ledger.directory).verified_speech_tariff()["batch"],batch)
        ledger.reserve("next",[("broken",Bound(llm=500000,deepgram=dollars(".1")))])
        held = ledger.balances()
        ledger.audio_estimate("broken",{"llm_nusd":0, "speech_billing":dict(units,complete=False)})
        self.assertEqual(ledger.balances(),held)

    def test_modeled_cost_meets_display_floor_even_when_console_rounds_up(self):
        ledger = Ledger(self.root,calibration=True)
        out,batch,_ = self.run_audio_fixture(ledger,measured_speech(3,620))
        with self.assertRaisesRegex(ValueError,"25 display increments"):
            ledger.reconcile_audio(batch,dollars(1),dollars(".75"),dollars(".01"),journal=out)

    def test_unknown_failed_attempt_or_changed_service_cannot_release_its_reservation(self):
        ledger = Ledger(self.root,calibration=True)
        units = measured_speech(61,1500)
        out,batch,rows = self.run_audio_fixture(ledger,units,retry=True,unknown=True)
        ticket = prepaid_ticket(dict(rows[0],attempt=1))
        for invalid in (dict(units, endpoint="other"), dict(units, stt_language="en"),
                        dict(units, tts_nusd_per_character=1), dict(units, meter="legacy"),
                        dict(units, samples_per_connection=[0]), dict(units, complete=False)):
            ledger.audio_estimate(ticket,{"speech_billing":invalid})
        with self.assertRaisesRegex(ValueError,"Every calibration audio attempt"):
            ledger.reconcile_audio(batch,dollars(2),dollars("1.24"),dollars(".01"),journal=out)
        self.assertEqual(ledger.balances()["calibration"],CALIBRATION_CAP-14*(dollars(".1")+500000))
        self.assertIsNone(ledger.verified_speech_tariff())

    def test_source_credit_is_shared_across_distinct_battery_and_pilot_envelopes(self):
        limits = dict(dg_source_cap=dollars(".8"), openai_cap=dollars(".2"))
        pilot = Ledger(self.root,calibration=True,**limits)
        pilot.reserve("diagnostic",[("speech",Bound(deepgram=dollars(".55"))),("model",Bound(llm=dollars(".15")))])
        battery = Ledger(self.root,**limits)
        self.assertEqual(battery.balances()["llm"],dollars(60))
        self.assertEqual(battery.balances()["deepgram"],dollars(150))
        self.assertEqual(battery.balances()["deepgram_source"],dollars(".25"))
        with self.assertRaises(BudgetExceeded):
            battery.reserve("G1",[("probe",Bound(deepgram=dollars(".26")))])
        with self.assertRaises(BudgetExceeded):
            battery.reserve("cache",[("tts",Bound(caller_tts=dollars(".051")))])

    def test_api_length_is_recorded_and_never_retried_even_in_outer_worker(self):
        smoke = load_pack(ROOT/"battery/scenarios/smoke","smoke")[0]
        packet = json.dumps({"model":MODEL_ID,"choices":[{"finish_reason":"length","delta":{"content":"partial"}}],
                             "usage":{"prompt_tokens":90,"completion_tokens":20}})
        wire = ("data: "+packet+"\n\ndata: [DONE]\n\n").encode()
        requests = []
        def transport(request,timeout):
            requests.append(json.loads(request.data))
            return io.BytesIO(wire)
        model = OpenAIChatModel(api_key="fixture",transport=transport)
        paid = Ledger(self.root/"paid",calibration=True)
        observed = []
        def trial(s, meta):
            observed.append(text_call(s,meta,"live","fixture",ledger=paid))
            return observed[-1]
        with patch("runner.calls.OpenAIChatModel",return_value=model):
            with self.assertRaisesRegex(ValueError,"prepaid"):
                text_call(smoke,{"model_id":MODEL_ID},"live","fixture")
            self.assertEqual(requests,[])
            run_batch(self.root/"paid-run",[(smoke,"text",1)],{"model_id":MODEL_ID},paid,trial,lambda _:ceiling())
        row,cost = observed[0]
        self.assertEqual(requests[0]["reasoning_effort"],REASONING_EFFORT)
        self.assertEqual(row["model_events"][0]["cap_reason"],"completion_length")
        self.assertEqual((row["termination"],row["cap_reason"],row["grade"]["passed"]),("cost_envelope","completion_length",False))
        self.assertEqual(cost,Bound(llm=90*50+20*400))
        out = self.root/"run"
        def failed(*_):
            raise CompletionLimit("limit")
        ledger = Ledger(self.root/"spend",calibration=True)
        run_batch(out,[(smoke,"text",1)],{},ledger,failed,lambda _: Bound(llm=1))
        self.assertEqual(json.loads((out/"calls.jsonl").read_text())["attempt"],1)
        self.assertEqual((out/"attempts.jsonl").read_text(),"")
        self.assertEqual(ledger.balances()["calibration"],CALIBRATION_CAP-1)

    def test_overlapping_model_requests_reserve_inflight_output(self):
        started, release = Event(), Event()
        class Provider:
            model_id = COMPARISON_MODEL
            def complete(self,*_,max_completion_tokens,**kwargs):
                self.limit = max_completion_tokens
                started.set()
                release.wait(5)
                return ModelReply(usage=TokenUsage(300,12),model_id=self.model_id)
        model = MeteredModel(Provider(),Caps(output_tokens=48,request_output=48))
        thread = Thread(target=model.complete,args=([],[]))
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertIsNone(model.receipt())
            with self.assertRaises(BudgetExceeded) as caught:
                model.complete([],[])
            self.assertEqual(caught.exception.reason,"output_tokens")
        finally:
            release.set()
            thread.join(5)
        self.assertEqual(model.receipt(),Bound(llm=300*200+12*1250))

    def test_corrected_comparison_reserves_ten_then_resumes_its_own_journal(self):
        original = self.root/AREA/"comparison/calls.jsonl"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"historical failures")
        ledger = Ledger(self.root/"spend",calibration=True)
        config = stage_plan(ROOT,"comparison")
        whole_bound = 10*config[1]["text"].llm
        self.assertEqual(whole_bound,dollars(".2795"))
        observations = []
        def transport(request, timeout):
            body = json.loads(request.data)
            observations.append((body["model"],body["reasoning_effort"]))
            if len(observations)==1:
                self.assertEqual(ledger.balances()["calibration"],CALIBRATION_CAP-whole_bound)
            packet = {"model":COMPARISON_MODEL,"choices":[{"finish_reason":"stop","delta":{"content":"Understood."}}],
                      "usage":{"prompt_tokens":24,"completion_tokens":4}}
            return io.BytesIO(("data: "+json.dumps(packet)+"\n\ndata: [DONE]\n\n").encode())
        def model(**kwargs):
            return OpenAIChatModel(**kwargs,transport=transport)
        with patch("runner.calibration.stage_plan",return_value=config),patch("runner.calls.OpenAIChatModel",side_effect=model):
            run_stage(self.root,"comparison",ledger,key="fixture")
            count = len(observations)
            run_stage(self.root,"comparison",ledger,key="fixture")
            with (patch("runner.calibration.active_prompt_sha256", return_value="a" * 64),
                  self.assertRaisesRegex(ValueError, "Resume parameters")):
                run_stage(self.root,"comparison",ledger,key="fixture")
        self.assertGreaterEqual(count,10)
        self.assertEqual(observations,[(COMPARISON_MODEL,"none")]*count)
        self.assertEqual(original.read_bytes(),b"historical failures")
        rows = [json.loads(line) for line in (self.root/AREA/"comparison-none/calls.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows),10)
        self.assertTrue(all(r["reasoning_effort"]=="none" and r["model_events"]
                            and all(e["reasoning_effort"]=="none" for e in r["model_events"]) for r in rows))

    def test_exact_readback_threshold_counts_primary_smoke_calls_once_and_separates_playout(self):
        def row(i):
            return {"call_id":str(i),"scenario_id":str(i),"origin":"synthetic","split":"smoke",
                    "calibration_stage":"primary","scenario_schema":2,"purpose":"prefreeze_calibration","condition":"text",
                    "model_id":MODEL_ID,"termination":"completed","model_usage":{"complete":True},
                    "model_events":[{"model_id":MODEL_ID,"reasoning_effort":REASONING_EFFORT}],
                    "transcript":[{"role":"agent","text":"wrong" if i<3 else "exact"}],
                    "audit":[{"kind":"caller","seq":1},{"kind":"proposal","seq":2,"proposal_id":"p","readback":"exact"},
                             {"kind":"played","seq":3,"proposal_id":"p","completed":False,"text":""}]}
        rows = [row(i) for i in range(10)]
        ids = {r["scenario_id"] for r in rows}
        dec = decision_from_rows(rows+[dict(rows[0],calibration_stage="comparison")],ids)
        self.assertEqual((dec["failed_recitals"],dec["code_spoken"]),(3,True))
        rows[0]["transcript"][0]["text"] = "exact"
        self.assertFalse(decision_from_rows(rows,ids)["code_spoken"])
        self.assertEqual(decision_from_rows(rows[:-1],ids),{})
        self.assertFalse(readbacks(rows[0])[0]["played_complete"])

    def test_code_spoken_readback_uses_tool_result_and_still_requires_playout(self):
        s = next(s for s in load_pack(ROOT/"battery/scenarios/smoke","smoke") if s["id"]=="smoke-single-close-existing-plan")
        node = next(n for n in s["nodes"].values() if any(t["name"]=="foreclose_emi" for t in n.get("control",[])))
        steps = [ModelReply(tool_calls=(ToolCall(t["name"],t["args"]),)) for t in node["control"]]
        bank = Bank(subject_id=s["subject"])
        self.addCleanup(bank.close)
        agent = Agent(ScriptedModel(steps),bank,code_spoken_readback=True)
        answer = agent.respond(node["say"])
        proposal = next(e for e in bank.audit if e["kind"]=="proposal")
        self.assertEqual(answer,proposal["readback"])
        agent.mark_played("",completed=False)
        self.assertFalse(bank.invoke("commit_action",{"proposal_id":proposal["proposal_id"]})["ok"])

    def test_first_attempt_limits_all_stages_and_global_forecast(self):
        smoke, long = select_cases(ROOT)
        self.assertEqual((len(smoke),len({s["type"] for s in long})),(10,3))
        total = 0
        self.write_text_sample(smoke+long, "primary", 2033)
        with patch("runner.calibration.select_cases",return_value=(smoke,long)):
            for stage in STAGES:
                jobs,bounds,_,model,caps = stage_plan(self.root,stage)
                total += sum(sum(asdict(bounds[c]).values()) for _,c,_ in jobs)
                self.assertEqual(model, COMPARISON_MODEL if stage=="comparison" else MODEL_ID)
                self.assertEqual(caps,replace(PILOT,agent_chars=4066,wall_seconds=360) if stage=="audio" else PILOT)
        self.assertLess(total,dollars(8))
        plan = forecast(Caps(agent_chars=4000),Ledger(self.root).balances())
        self.assertFalse(plan["fits"])
        self.assertGreater(plan["required_nusd"]["deepgram"],dollars(150))

    def write_text_sample(self, cases, stage, largest):
        model = MODEL_ID if stage == "primary" else COMPARISON_MODEL
        rows = []
        for i, case in enumerate(cases):
            size = largest if i == len(cases)-1 else 2
            rows.append({"scenario_id":case["id"],"split":case["split"],"scenario_schema":2,
                         "condition":"text","origin":"synthetic","purpose":"prefreeze_calibration",
                         "calibration_stage":stage,"model_id":model,"model_usage":{"complete":True},
                         "prompt_sha256":Agent(ScriptedModel([]), None).prompt_sha256, "agent_code_sha256":active_agent_code_sha256(),
                         "model_events":[{"model_id":model,"reasoning_effort":reasoning_effort_for(model),
                                          "completed":True,"request_id":f"test-{stage}-{i}"}],
                         "transcript":[{"role":"agent","text":"x"*(size-1)},{"role":"agent","text":"y"}],
                         "termination":"completed","returned_characters":size})
        source = stage_directory(self.root,stage)/"calls.jsonl"
        source.parent.mkdir(parents=True,exist_ok=True)
        source.write_text("\n".join(map(json.dumps,rows)),encoding="utf8")
        return source

    def test_acoustic_plan_uses_complete_matching_arm_and_measured_returns(self):
        smoke,long = select_cases(ROOT)
        cases = smoke+long
        with patch("runner.calibration.select_cases",return_value=(smoke,long)):
            self.write_text_sample(cases,"primary",2033)
            self.write_text_sample(cases,"comparison",6000)
            self.write_text_sample(smoke,"recheck",9000)
            self.assertEqual(stage_plan(self.root,"audio")[4].agent_chars,4066)
            self.assertEqual(stage_plan(self.root,"recheck")[4],PILOT)
            for source in ([], cases[:-1]):
                self.write_text_sample(source,"fallback-text",500)
                with self.assertRaises(PendingTextSample):
                    stage_plan(self.root,"fallback-audio")
            dest = self.write_text_sample(cases,"fallback-text",500)
            self.assertEqual(stage_plan(self.root,"fallback-audio")[4],replace(PILOT,wall_seconds=360))
            rows = [json.loads(l) for l in dest.read_bytes().splitlines()]
            for key,value in (("returned_characters",501),("model_id",MODEL_ID),("model_events",[]),
                              ("termination","cost_envelope"),("scenario_id","different-case")):
                with self.subTest(key=key):
                    modified = [*rows[:-1],{**rows[-1],key:value}]
                    dest.write_text("\n".join(map(json.dumps,modified)),encoding="utf8")
                    with self.assertRaises(PendingTextSample):
                        stage_plan(self.root,"fallback-audio")

    def test_acoustic_reservation_dispatch_metadata_and_resume_share_the_displayed_bound(self):
        import sys
        from types import SimpleNamespace
        smoke,long = select_cases(ROOT)
        self.write_text_sample(smoke+long,"primary",2033)
        ledger = Ledger(self.root/"spend",calibration=True,openai_cap=dollars(72),dg_source_cap=dollars(190))
        observations = []
        def record(s,meta,**kwargs):
            caps = Caps(**meta["caps"])
            require_prepaid(kwargs["ledger"],meta,audio=True)
            observations.append((s["id"],caps))
            return {**meta,"grade":{"passed":True}}, Bound()
        with (patch("runner.calibration.select_cases",return_value=(smoke,long)),
              patch("runner.calibration.recorded_decision",return_value={"code_spoken":False}),
              patch("runner.calibration.candidate_results",return_value={"primary":{"operational":True,"requires_recheck":False}}),
              patch("runner.prepare_audio.require_assets"),
              patch.dict(sys.modules, {"agent.voice.battery": SimpleNamespace(audio_call=record)}),
              patch("battery.audio.cache.SpeechCache.get_or_create",return_value=SimpleNamespace(key="fixture"))):
            jobs,bounds,_,model,caps = stage_plan(self.root,"audio")
            self.assertEqual(bounds["clean"],ceiling(True,caps=caps,model_id=model))
            with (patch("runner.calibration.ROOT",self.root),patch("sys.argv",["calibration","plan","--stage","audio"]),
                  patch("runner.__main__.project_ledger",return_value=ledger),patch("sys.stdout",new_callable=io.StringIO) as out):
                from runner.calibration import main
                main()
                display = json.loads(out.getvalue())["stages"]["audio"]
            self.assertEqual(display["per_conversation_caps"],asdict(caps))
            self.assertEqual(display["conversation_maximum_nusd"],asdict(bounds["clean"]))
            self.assertEqual(display["maximum_nusd"],{k:sum(getattr(bounds[c],k) for _,c,_ in jobs) for k in asdict(Bound())})
            run_stage(self.root,"audio",ledger,key="fixture",speech_key="fixture")
            run_stage(self.root,"audio",ledger,key="fixture",speech_key="fixture")
            self.assertEqual(observations,[(s["id"],caps) for s in smoke+long])
            self.write_text_sample(smoke+long,"primary",2400)
            with self.assertRaisesRegex(ValueError,"Resume parameters"):
                run_stage(self.root,"audio",ledger,key="fixture",speech_key="fixture")

    def test_one_committed_profile_carries_the_decision_into_a_clean_checkout(self):
        import shutil
        from agent import ScriptedModel
        smoke,long = select_cases(ROOT)
        for s in smoke+long:
            path = Path("battery/scenarios")/s["split"]/(s["id"]+".yaml")
            (self.root/path.parent).mkdir(parents=True,exist_ok=True)
            (self.root/path).write_bytes((ROOT/path).read_bytes())
        prompt = Agent(ScriptedModel([]),None).prompt_sha256
        ledger = Ledger(self.root/"spend",calibration=True)
        units = measured_speech(1,1000)
        journal,batch,_ = self.run_audio_fixture(ledger,units)
        ledger.reconcile_audio(batch,dollars(1),dollars(".61"),dollars(".01"),journal=journal)
        for stage in STAGES:
            directory = stage_directory(self.root,stage)
            directory.mkdir(parents=True)
            rows = []
            for s in smoke+([] if stage=="comparison" else long):
                model = COMPARISON_MODEL if stage=="comparison" else MODEL_ID
                row = {"scenario_id":s["id"],"split":s["split"],"call_id":stage+s["id"],"calibration_stage":stage,"scenario_schema":2,
                       "model_id":model,"purpose":"prefreeze_calibration","origin":"synthetic","termination":"completed",
                       "condition":"clean" if stage=="audio" else "text","grade":{"passed":True},
                       "transcript":[],"audit":[],"latencies":[],"prompt_sha256":prompt,"agent_code_sha256":active_agent_code_sha256(),
                       "model_events":[{"model_id":model,"reasoning_effort":reasoning_effort_for(model)}],
                       "model_usage":{"complete":True,"input_tokens":4000,"output_tokens":150,"request_output":120,
                                      "input_preflight":9000},"wall_seconds":12.4,"speech_billing":units}
                if stage=="audio":
                    row["readback_decision"] = recorded_decision(self.root)
                rows.append(json.dumps(row))
            (directory/"calls.jsonl").write_text("\n".join(rows))
            if stage=="primary":
                save_decision(self.root)
        self.assertFalse(save_decision(self.root)["code_spoken"])
        primary = self.root/AREA/"primary/calls.jsonl"
        original = primary.read_text(encoding="utf8")
        failed = [json.loads(line) for line in original.splitlines()]
        for item in failed:
            item["grade"]["passed"] = False
        primary.write_text("\n".join(json.dumps(item) for item in failed),encoding="utf8")
        decision = recorded_decision(self.root)
        gates = candidate_results(self.root,decision)
        self.assertTrue(gates["primary"]["operational"])
        self.assertFalse(gates["primary"]["requires_recheck"])
        self.assertEqual(gates["primary"]["task_passes"],0)
        self.assertTrue(gates["fallback_eligible"])
        with self.assertRaisesRegex(ValueError,"ten-smoke"):
            pin_profile(self.root,ledger)
        with self.assertRaisesRegex(ValueError,"ten-smoke"):
            pin_profile(self.root,ledger,snapshot=COMPARISON_MODEL)
        fallback_root = self.root/"fallback-candidate"
        shutil.copytree(self.root/"battery",fallback_root/"battery")
        shutil.copytree(self.root/AREA,fallback_root/AREA)
        (fallback_root/"docs").mkdir()
        (fallback_root/"docs/V0-CHANGES.md").write_text("\n".join(
            f"| {r['call_id']} | wiring-fixed | Fixture fault repaired and verified on the fallback run. |" for r in failed))
        for stage,src in (("fallback-text","primary"),("fallback-audio","audio")):
            rows = [json.loads(line) for line in (fallback_root/AREA/src/"calls.jsonl").read_text().splitlines()]
            for r in rows:
                r.update(model_id=COMPARISON_MODEL,calibration_stage=stage,readback_decision=decision,
                         grade={"passed":True},model_events=[{"model_id":COMPARISON_MODEL,
                                                              "reasoning_effort":reasoning_effort_for(COMPARISON_MODEL)}])
            dest = fallback_root/AREA/stage
            dest.mkdir()
            (dest/"calls.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
        accepted_fallback = pin_profile(fallback_root,ledger,snapshot=COMPARISON_MODEL)
        prior_primary = candidate_results(fallback_root, decision)["primary"]
        self.assertTrue(prior_primary["requires_recheck"])
        self.assertEqual(prior_primary["stage"], "primary")
        self.assertEqual(accepted_fallback["reasoning_effort"],"none")
        self.assertEqual(accepted_fallback["model_nusd_per_token"],[200,1250])
        self.assertEqual(accepted_fallback["accepted_smokes"]["stage"],"fallback-text")
        behaviour_root = self.root/"classified-candidate"
        shutil.copytree(self.root/"battery",behaviour_root/"battery")
        shutil.copytree(self.root/AREA,behaviour_root/AREA)
        (behaviour_root/"docs").mkdir()
        (behaviour_root/"docs/FAILURES.md").write_text("\n".join(
            f"| {r['call_id']} | agent-behaviour | The fixture agent omitted the required tool. |" for r in failed))
        classified = pin_profile(behaviour_root,ledger)
        self.assertEqual(classified["accepted_smokes"]["task_passes"],0)
        self.assertEqual(len(study_profile(behaviour_root)["accepted_smokes"]["agent_misses"]),10)
        self.assertFalse(candidate_results(behaviour_root,decision)["fallback_eligible"])
        primary.write_text(original,encoding="utf8")
        switched = {**decision,"code_spoken":True}
        self.assertFalse(candidate_results(self.root,switched)["primary"]["passed_ten"])
        recheck = self.root/AREA/"recheck/calls.jsonl"
        recheck.parent.mkdir()
        recheck.write_text("\n".join(json.dumps({**r,"calibration_stage":"recheck","readback_decision":switched,
                                               "grade":{"passed":True}}) for r in failed if r["split"]=="smoke"))
        self.assertTrue(candidate_results(self.root,switched)["primary"]["passed_ten"])
        profile = pin_profile(self.root,ledger)
        clean = self.root/"separate-frozen-checkout"
        (clean/PROFILE.parent).mkdir(parents=True)
        shutil.copyfile(self.root/PROFILE,clean/PROFILE)
        self.assertEqual(study_caps(clean),Caps(input_tokens=9000,output_tokens=300,request_output=240,
                                               audio_seconds=2,agent_chars=2000,wall_seconds=25))
        self.assertEqual(recorded_decision(clean),profile["readback_decision"])
        profile["caps"]["output_tokens"] = 3
        (clean/PROFILE).write_text(json.dumps(profile))
        with self.assertRaisesRegex(ValueError,"digest"):
            study_caps(clean)

    def test_frozen_waves_keep_full_denominator_and_refuse_entire_unfunded_wave(self):
        cases = [({"split":"dev","type":"single","subject":"C001","id":str(i)},"text",1) for i in range(4)]
        out, funds = self.root/"wave",self.root/"funds"
        seen = []
        def work(s,meta):
            seen.append(s["id"])
            return {**meta,"grade":{"passed":True}},Bound(llm=2)
        def run(credit):
            return run_batch(out,cases,{"reservation_wave_size":2},Ledger(funds,llm_cap=credit),
                             work,lambda _:Bound(llm=3))
        with self.assertRaisesRegex(BudgetExceeded,"terminal=2/4"):
            run(8)
        self.assertEqual(seen,["0","1"])
        self.assertEqual(run(10),4)
        self.assertEqual(seen,["0","1","2","3"])
