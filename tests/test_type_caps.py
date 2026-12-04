import unittest
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from runner.type_caps import AUDIO, TEXT, assignments, estimate, wave_bounds, workload
from runner.cap_policy import PROPOSAL, TABLE_HASH, approved_policy, cost_totals, for_type, untyped_canary, validate


ROOT = Path(__file__).resolve().parents[1]


def archived_rows(root,stage):
    name = {"primary":"primary-text","recheck":"recheck-text","recheck-audio":"acoustic-recheck-calls"}[stage]
    return [json.loads(line) for line in (root/PROPOSAL.parent/(name+".jsonl")).read_bytes().splitlines()]


def frozen_table():
    return approved_policy(ROOT,archived_rows)


class TypeCapTests(unittest.TestCase):
    def test_published_table_evidence_fallback_and_all_fixed_allocations(self):
        source=json.loads((ROOT/PROPOSAL).read_bytes())
        policy=frozen_table()
        self.assertEqual(cost_totals(policy),source["typed_cost"])
        self.assertEqual(cost_totals(policy)["deepgram_nusd"],270942508508)
        self.assertEqual(cost_totals(policy)["openai_nusd"],25801844100)
        self.assertEqual(asdict(untyped_canary({"type_cap_policy":policy})),source["typed_cost"]["untyped_canary_caps"])
        self.assertEqual(policy["table_sha256"],TABLE_HASH)
        with self.assertRaisesRegex(ValueError,"approved cap sample"):
            approved_policy(ROOT,lambda root,stage:archived_rows(root,stage)[:-1])
        policy["caps_by_type"]["policy"]["wall_seconds"]+=1
        with self.assertRaisesRegex(ValueError,"approved table"):
            validate(policy)

    def test_heterogeneous_live_entry_bounds_before_dispatch_and_same_quote_on_retry(self):
        from agent.model import MODEL_ID
        from runner.budget import Ledger, MeteredAudioFailure, ceiling, dollars, prepaid_ticket, require_prepaid
        from runner.journal import run_batch
        from runner.waves import POLICY
        from tests.test_owner_waves import Reader
        from tests.test_calibration import measured_speech
        policy=frozen_table()
        config={"model_id":MODEL_ID,"profile_sha256":"fixture","speech_policy":POLICY,"purpose":"battery","agent_version":"v0",
                "type_cap_policy":policy}
        cases=[({"id":str(i),"type":kind,"subject":"C001","split":"dev"},"noise_codec",1)
               for i,kind in enumerate(list(policy["caps_by_type"])*4)]
        expected=[ceiling(True,caps=for_type(config,s["type"]),model_id=MODEL_ID) for s,_,_ in cases]
        seen=[]
        with TemporaryDirectory() as tmp:
            path=Path(tmp)
            ledger=Ledger(path/"spend",openai_cap=dollars(72),dg_source_cap=dollars(190))
            reader=Reader(ledger)
            reader.balance=sum(b.deepgram for b in expected)+expected[0].deepgram
            self.assertLess(reader.balance,len(cases)*max(b.deepgram for b in expected))
            def call(s,meta):
                index=int(s["id"])
                caps=for_type(config,s["type"])
                self.assertEqual(meta["caps"],asdict(caps))
                self.assertEqual(meta["cap_table_sha256"],TABLE_HASH)
                self.assertNotIn("type_cap_policy",meta)
                require_prepaid(ledger,meta,audio=True)
                if not seen:
                    self.assertEqual(ledger.balances()["deepgram"],dollars(150)-sum(b.deepgram for b in expected))
                seen.append((index,meta["attempt"]))
                billing={"speech_billing":measured_speech(5,500),"llm_nusd":100}
                if (index,meta["attempt"])==(0,1):
                    raise MeteredAudioFailure(billing)
                return {**meta,**billing,"grade":{"passed":True}},None
            def unused(_):
                self.fail("A typed slot used a legacy uniform bound")
            with self.assertRaisesRegex(ValueError,"approved scenario type"):
                run_batch(path/"bad",[(dict(cases[0][0],type="unknown"),"noise_codec",1)],config,ledger,
                          call,unused,billing_reader=reader)
            self.assertEqual((reader.balance_calls,seen),(0,[]))
            self.assertEqual(run_batch(path/"run",cases,config,ledger,call,unused,billing_reader=reader),len(cases))
            self.assertEqual(seen.count((0,2)),1)
            batch=json.loads((path/"run"/"calls.jsonl").read_bytes().splitlines()[0])["call_id"].rsplit("-",1)[0]
            with closing(ledger._db()) as db:
                for i,attempt in seen:
                    ticket=prepaid_ticket({"call_id":f"{batch}-{i+1}","attempt":attempt})
                    stored=db.execute("SELECT reserved_llm,reserved_dg FROM spend WHERE ticket=?",(ticket,)).fetchone()
                    self.assertEqual(stored,(expected[i].llm,expected[i].deepgram))

    def test_paired_worker_checks_nonpriced_dimensions_before_prepaid_dispatch(self):
        from unittest.mock import patch
        from agent.model import MODEL_ID, reasoning_effort_for
        from runner.paired_worker import perform
        profile={"type_cap_policy":frozen_table(),"profile_sha256":"fixture","readback_decision":{},
                 "model_id":MODEL_ID,"reasoning_effort":reasoning_effort_for(MODEL_ID)}
        meta={**{k:v for k,v in profile.items() if k!="type_cap_policy"},"agent_version":"v0","frozen_commit":"abc",
              "caps":asdict(for_type(profile,"policy")),"cap_table_sha256":TABLE_HASH}
        payload={"scenario":{"type":"policy"},"meta":meta}
        with (patch("runner.paired_worker.frozen_code",return_value="abc"),patch("pathlib.Path.cwd",return_value=ROOT),
              patch("runner.calibration.study_profile",return_value=profile),
              patch("runner.paired_worker.prepaid",side_effect=RuntimeError("verified metadata")) as dispatch):
            with self.assertRaisesRegex(RuntimeError,"verified metadata"):
                perform(payload)
            meta["caps"]["wall_seconds"]+=1
            with self.assertRaisesRegex(ValueError,"configuration differs"):
                perform(payload)
            payload["scenario"]["type"]="unassigned"
            with self.assertRaisesRegex(ValueError,"approved scenario type"):
                perform(payload)
            self.assertEqual(dispatch.call_count,1)

    def test_missing_modality_uses_measured_pooled_dimension_and_guard(self):
        def row(t,mode,tokens,chars,seconds,guard):
            return {"type":t,"mode":mode,"input_tokens":tokens,"output_tokens":20,"request_output":10,
                    "input_preflight":guard,"agent_chars":chars,"wall_seconds":4.001,"audio_seconds":seconds}
        data=[row("policy",TEXT,100,10,None,900),row("single",TEXT,500,80,None,600),
              row("single",AUDIO,75,70,13,100),row("barge",AUDIO,50,40,6,70)]
        est=estimate(data)
        self.assertEqual(est["policy"]["caps"]["agent_chars"],140)
        self.assertEqual(est["policy"]["caps"]["input_tokens"],900)
        self.assertEqual(est["policy"]["caps"]["audio_seconds"],26)
        self.assertEqual(est["barge"]["caps"]["agent_chars"],160)
        self.assertEqual(est["barge"]["caps"]["audio_seconds"],12)
        self.assertEqual(est["barge"]["caps"]["wall_seconds"],9)
        self.assertEqual(est["hinglish"]["caps"],estimate(data,typed=False)["pooled"]["caps"])
        mix=assignments()
        totals=workload(est,mix)
        self.assertEqual(sum(g["conversations"] for g in totals["cohorts"].values()),3960)
        from runner.cap_policy import cost_totals
        policy = {"caps_by_type":{kind:row["caps"] for kind,row in est.items()}}
        remaining = cost_totals(policy, g1_booked=6)
        self.assertEqual(remaining["cohorts"]["wiring_g1_untyped"]["conversations"],2)
        self.assertEqual(totals["cohorts"]["wiring_g1_untyped"]["conversations"],8)
        self.assertEqual(remaining["cohorts"]["matrix_audio"],totals["cohorts"]["matrix_audio"])
        self.assertEqual(remaining["judge_nusd"],totals["judge_nusd"])
        self.assertEqual(totals["openai_nusd"],totals["llm_nusd"]+totals["caller_cache_nusd"])
        self.assertGreaterEqual(totals["untyped_g1_caps"]["audio_seconds"],240)
        for field,ranges in wave_bounds(est).items():
            for key in ("first_150_nusd","next_500_nusd"):
                self.assertLessEqual(*ranges[key])
