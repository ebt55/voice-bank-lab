from contextlib import closing
from datetime import datetime, timezone
from dataclasses import asdict
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import json
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from runner.budget import Bound, BudgetExceeded, Ledger, MeteredAudioFailure, dollars
from runner.journal import run_batch
from runner.waves import POLICY, WaveRun, _available, close_wave, verify_archive
from tests.test_calibration import measured_speech


class Reader:
    def __init__(self, ledger):
        self.ledger = ledger
        self.premium = 0
        self.unit_error = 0
        self.pending = False
        self.balance_calls = self.usage_calls = 0
        self.balance = dollars(190)

    def total(self):
        with closing(self.ledger._db()) as db:
            return db.execute("""SELECT COALESCE(sum(regular),0),COALESCE(sum(seconds),0),COALESCE(sum(characters),0)
                FROM owner_windows w JOIN owner_tickets t ON w.id=t.window_id JOIN speech_submissions USING(ticket)
                WHERE w.state='ready'""").fetchone()

    def observe_balance(self, root):
        self.balance_calls += 1
        with closing(self.ledger._db()) as db:
            paid, = db.execute("SELECT COALESCE(sum(settled),0) FROM owner_windows WHERE state='posted'").fetchone()
        meter = self.total()[0]
        charge = max(0,meter + self.premium) if meter else 0
        return {"utc":datetime.now(timezone.utc).isoformat(),"project_fingerprint":"fixture",
                "total_usd":f"{(self.balance-paid-charge)/1e9:.9f}","precision_usd":"0.000000001"}

    def observe_usage(self, root, start, end):
        self.usage_calls += 1
        total,secs,chars = self.total()
        with closing(self.ledger._db()) as db:
            samples=[json.loads(raw) for raw, in db.execute("""SELECT samples FROM owner_windows w JOIN owner_tickets t
                ON w.id=t.window_id JOIN speech_submissions USING(ticket) WHERE w.state='ready'""")]
        return {"utc":datetime.now(timezone.utc).isoformat(),"start_utc":start,"end_utc":end,"project_fingerprint":"fixture",
                "requests_by_endpoint":{"listen":sum(map(len,samples)),"speak":len(samples)},
                "status":"pending" if self.pending else "complete","stt_seconds":secs,
                "tts_characters":chars+self.unit_error,"provider_cost_usd":f"{max(0,total+self.premium)/1e9:.9f}"}


class WaveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)/"run"
        self.ledger = Ledger(Path(tmp.name)/"spend",openai_cap=dollars(72),dg_source_cap=dollars(190))
        self.reader = Reader(self.ledger)
        self.config = {"speech_policy":POLICY,"origin":"synthetic","purpose":"battery","agent_version":"v0","profile_sha256":"fixture"}
        self.units = measured_speech(6,2000)
        self.bound = Bound(llm=dollars(".01"),deepgram=dollars(".1"))
        self.called = []

    def work(self, case, meta):
        self.called.append((case["id"],meta["condition"],meta["attempt"]))
        return {**meta,"speech_billing":self.units,"llm_nusd":50,"grade":{"passed":True}},None

    def jobs(self,n):
        return [({"id":str(i),"subject":"C001","type":"single","split":"dev"},
                 "noise_codec" if i%2 else "clean",1) for i in range(n)]

    def run_jobs(self,n,work=None,stop=None):
        return run_batch(self.out,self.jobs(n),self.config,self.ledger,work or self.work,
                         lambda _:self.bound,billing_reader=self.reader,stop_requested=stop)

    def state(self):
        with closing(self.ledger._db()) as db:
            return db.execute("SELECT id,state,settled FROM owner_windows ORDER BY rowid").fetchall()

    def test_dispatches_150_then_500_then_remainder_under_posted_readings(self):
        # Verify the durable scheduler sizes without launching hundreds of local worker threads.
        import json
        engine = WaveRun(self.ledger,self.config,self.reader)
        jobs = self.jobs(700)
        ready = list(enumerate([0]*700))
        for size in (150,500,50):
            group = engine.choose("batch",ready,jobs,lambda _:self.bound)
            self.assertEqual(len(group),size)
            if size==150:
                self.assertTrue(all(jobs[i][1]=="noise_codec" for i,_ in group))
            with closing(self.ledger._db()) as db:
                self.assertEqual(len(json.loads(db.execute("SELECT slots FROM owner_windows WHERE id=?",(engine.id,)).fetchone()[0])),size)
                db.execute("UPDATE owner_windows SET state='posted' WHERE id=?",(engine.id,))
                if size==150:
                    db.execute("""INSERT INTO owner_windows(id,batch,profile,lane,opening,precision,slots,state,opening_evidence)
                                  VALUES('human-window','human-batch','fixture','human-v1',1000,1,'[[0,"clean"]]','posted','{}')""")
            ready = [slot for slot in ready if slot not in set(group)]
        self.assertFalse(ready)

    def test_exact_debit_discount_one_window_under_full_holds_and_idempotent_resume(self):
        self.reader.premium = -dollars(".02")
        def work(case,meta):
            self.assertEqual(self.ledger.balances()["deepgram"],dollars(150)-5*self.bound.deepgram)
            other = Ledger(self.ledger.directory,calibration=True,openai_cap=dollars(72),dg_source_cap=dollars(190))
            with self.assertRaisesRegex(ValueError,"isolated"):
                other.reserve("other",[("g1",self.bound)])
            with self.assertRaisesRegex(ValueError,"existing measured wave"):
                WaveRun(self.ledger,self.config,self.reader).choose("different",[(0,0)],self.jobs(1),lambda _:self.bound)
            return self.work(case,meta)
        self.assertEqual(self.run_jobs(5,work),5)
        wave,state,total = self.state()[0]
        self.assertEqual((state,total),("posted",5*self.units["regular_nusd"]-dollars(".02")))
        self.assertEqual(self.ledger.balances()["deepgram"],dollars(150)-total)
        self.assertEqual(self.ledger.balances()["llm"],dollars(60)-250)
        self.assertEqual(self.run_jobs(5),5)
        self.assertEqual(close_wave(self.ledger,wave,self.reader)["speech_nusd"],total)
        self.assertEqual((self.reader.balance_calls,self.reader.usage_calls,len(self.called)),(2,1,5))

    def test_prepaid_workers_cannot_cross_a_wave_opening(self):
        import subprocess
        import sys
        from runner.budget import Caps, ceiling, prepaid_ticket, require_prepaid
        from runner.speech_lease import provider_lease
        from agent.model import MODEL_ID
        old={"call_id":"old-1","attempt":1,"model_id":MODEL_ID,"caps":asdict(Caps())}
        ticket=prepaid_ticket(old)
        self.ledger.reserve("old",[(ticket,ceiling(True))])
        other=Ledger(self.ledger.directory,openai_cap=dollars(72),dg_source_cap=dollars(190))
        command=("import sys;from runner.speech_lease import provider_lease;"
                 "cm=provider_lease(sys.argv[1],sys.argv[2]);cm.__enter__();print('entered',flush=True);"
                 "sys.stdin.readline();cm.__exit__(None,None,None)")
        with subprocess.Popen([sys.executable,"-c",command,str(other.path),ticket],stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(),"entered")
                with self.assertRaisesRegex(ValueError,"speech is active"):
                    self.run_jobs(5)
                self.assertEqual(self.reader.balance_calls,0)
            finally:
                child.communicate("\n",timeout=15)
        base=self.reader.observe_balance
        def observed(root):
            with self.assertRaisesRegex(ValueError,"billing observation"):
                other.reserve("unmanaged",[("new-ticket",self.bound)])
            with self.assertRaisesRegex(ValueError,"billing observation"):
                require_prepaid(other,old,audio=True)
            return base(root)
        self.reader.observe_balance=observed
        def run(case,meta):
            with self.assertRaisesRegex(ValueError,"outside the active"):
                require_prepaid(other,old,audio=True)
            with provider_lease(other,prepaid_ticket(meta)):
                return self.work(case,meta)
        self.assertEqual(self.run_jobs(5,run),5)
        self.assertEqual(require_prepaid(other,old,audio=True),other.path.resolve())

    def test_mismatched_units_hold_every_ticket_corrected_reading_recovers_without_dispatch(self):
        self.reader.unit_error=1
        with patch("runner.waves.sleep") as pause, self.assertRaisesRegex(ValueError,"usage units"):
            self.run_jobs(6)
        self.assertEqual(pause.call_count,10)
        wave,state,_ = self.state()[0]
        self.assertEqual(state,"ready")
        self.assertEqual(self.ledger.balances()["deepgram"],dollars(150)-6*self.bound.deepgram)
        self.reader.unit_error=0
        self.assertEqual(self.run_jobs(6),6)
        self.assertEqual(self.state()[0][1],"posted")
        self.assertEqual(len(self.called),6)

    def test_retry_after_partial_progress_uses_same_window_and_preserves_unknown_exposure(self):
        def work(case,meta):
            if not self.called:
                self.called.append(("failed",meta["condition"],meta["attempt"]))
                raise MeteredAudioFailure({"speech_billing":{"complete":False}})
            return self.work(case,meta)
        self.assertLess(self.run_jobs(5,work,lambda:len(self.called)>=2),5)
        self.assertEqual(self.state()[0][1],"open")
        self.assertEqual(self.reader.usage_calls,0)
        with self.assertRaisesRegex(ValueError,"missing or uncertain"):
            self.run_jobs(5)
        self.assertEqual(len(self.state()),1)
        self.assertEqual(self.state()[0][1],"ready")
        self.assertEqual(self.ledger.balances()["deepgram"],dollars(150)-6*self.bound.deepgram)
        self.assertEqual(self.reader.balance_calls,2)

    def test_chunk_admission_and_cross_cohort_priority(self):
        self.reader.balance = dollars(".499")
        with self.assertRaises(BudgetExceeded):
            self.run_jobs(5)
        self.assertEqual((self.called,self.state()),([],[]))
        self.assertTrue(_available("paired",0,{}))
        self.assertTrue(_available("paired",1,{}))
        self.assertFalse(_available("paired",2,{("paired",0):360,("paired",1):358}))
        self.assertTrue(_available("paired",2,{("paired",0):360,("paired",1):360}))
        self.assertTrue(_available("dev-v1",1,{("dev-v1",0):420,("paired",0):360}))
        self.assertFalse(_available("dev-v1",2,{("dev-v1",0):420,("paired",0):360}))
        self.assertFalse(_available("serial-v1",0,{}))
        self.assertTrue(_available("serial-v1",0,{("dev-v1",0):924,("paired",0):792}))

    def test_paired_coprimary_waves_run_first_without_dev_v0_and_preserve_pairs(self):
        from battery.schema import EXTERNAL_MIX
        from runner.paired import PROTOCOL, paired_jobs

        cases = [{"id": f"ext-{kind}-{n:02d}", "type": kind, "split": "heldout", "subject": "C001"}
                 for kind, count in EXTERNAL_MIX.items() for n in range(count)]
        self.assertEqual(len(cases), 60)
        jobs = paired_jobs(cases, audio_only=True, conditions="clean,noise_codec")
        self.assertEqual(len(jobs), 720)
        paired_cfg = {**self.config, "protocol": PROTOCOL}
        engine = WaveRun(self.ledger, paired_cfg, self.reader)
        ready = [(i, 0) for i in range(len(jobs))]

        # Partial credit for 251 calls must admit 250 calls (125 complete noise_codec pairs) with zero dev-v0 windows.
        self.reader.balance = 251 * self.bound.deepgram
        first = engine.choose("paired-coprimary", ready, jobs, lambda _: self.bound)
        self.assertEqual(len(first), 250)
        self.assertTrue(all(jobs[i][1] == "noise_codec" for i, _ in first))
        for k in range(0, len(first), 2):
            i0, i1 = first[k][0], first[k + 1][0]
            self.assertEqual(i1, i0 + 1)
            self.assertEqual(jobs[i0][0]["id"], jobs[i1][0]["id"])
            self.assertEqual({jobs[i0][0]["_version"], jobs[i1][0]["_version"]}, {"v0", "v1"})
        with closing(self.ledger._db()) as db:
            db.execute("UPDATE owner_windows SET state='posted',settled=0 WHERE id=?", (engine.id,))
        chosen_set = set(first)
        ready = [slot for slot in ready if slot not in chosen_set]

        # Remaining 470 calls (110 noise_codec + 360 clean) run without waiting on dev-v0 or dev-v1.
        self.reader.balance = dollars(190)
        second = engine.choose("paired-coprimary", ready, jobs, lambda _: self.bound)
        self.assertEqual(len(second), 470)
        self.assertEqual([jobs[i][1] for i, _ in second[:110]], ["noise_codec"] * 110)
        self.assertEqual([jobs[i][1] for i, _ in second[110:]], ["clean"] * 360)
        for k in range(0, len(second), 2):
            self.assertEqual(second[k + 1][0], second[k][0] + 1)

    def test_pending_posting_retry_and_release_proof(self):
        observe = self.reader.observe_usage
        def first_pending(root,start,end):
            self.reader.pending = self.reader.usage_calls==0
            return observe(root,start,end)
        self.reader.observe_usage = first_pending
        with patch("runner.waves.sleep") as pause:
            self.assertEqual(self.run_jobs(5),5)
        pause.assert_called_once()
        archive = [json.loads(l) for l in (self.out/"speech-waves.jsonl").read_bytes().splitlines()]
        wanted = [(i,c) for i,(_,c,_) in enumerate(self.jobs(5))]
        verify_archive(archive,archive[0]["batch"],"fixture",wanted)
        archive[0]["posted_nusd"] += 1
        with self.assertRaisesRegex(ValueError,"totals"):
            verify_archive(archive,archive[0]["batch"],"fixture",wanted)

    def test_nonempty_partial_request_logs_wait_for_the_last_socket_and_its_posted_debit(self):
        balance,usage = self.reader.observe_balance,self.reader.observe_usage
        def read_balance(root):
            result=balance(root)
            if self.reader.balance_calls in (2,3):
                result["total_usd"]=f"{(self.reader.balance-4*self.units['regular_nusd'])/1e9:.9f}"
            return result
        def read_usage(root,start,end):
            result=usage(root,start,end)
            n=4 if self.reader.usage_calls==1 else 5
            return {**result,"status":"complete","requests_by_endpoint":{"listen":n,"speak":n},
                    "stt_connection_seconds":["6"]*n,"tts_connection_characters":[2000]*n,
                    "stt_seconds":6*n,"tts_characters":2000*n,
                    "provider_cost_usd":f"{(n*self.units['regular_nusd'])/1e9:.9f}"}
        self.reader.observe_balance,self.reader.observe_usage=read_balance,read_usage
        def held(_seconds):
            self.assertEqual(self.ledger.balances()["deepgram"],dollars(150)-5*self.bound.deepgram)
            self.assertEqual(self.state()[0][1],"ready")
        with patch("runner.waves.sleep",side_effect=held) as pause:
            self.assertEqual(self.run_jobs(5),5)
        self.assertEqual((pause.call_count,self.reader.usage_calls,len(self.called)),(2,3,5))
        self.assertEqual(self.state()[0][2],5*self.units["regular_nusd"])

    def test_wrong_tts_socket_count_cannot_hide_behind_equal_totals(self):
        observe=self.reader.observe_usage
        def wrong_count(root,start,end):
            result=observe(root,start,end)
            return {**result,"requests_by_endpoint":{"listen":5,"speak":4},
                    "tts_connection_characters":[2000,2000,2000,4000]}
        self.reader.observe_usage=wrong_count
        with patch("runner.waves.sleep"),self.assertRaisesRegex(ValueError,"per-socket TTS"):
            self.run_jobs(5)
        self.assertEqual(self.state()[0][1],"ready")
        self.assertEqual(self.ledger.balances()["deepgram"],dollars(150)-5*self.bound.deepgram)

    def test_rehashed_archives_require_coherent_observations_and_independent_ledger_evidence(self):
        from copy import deepcopy
        from hashlib import sha256
        from runner.waves import json_text
        self.run_jobs(5)
        row=json.loads((self.out/"speech-waves.jsonl").read_bytes())
        slots=[(i,c) for i,(_,c,_) in enumerate(self.jobs(5))]
        def verify(r,path=None):
            r["receipt_sha256"]=sha256(json_text({k:v for k,v in r.items() if k!="receipt_sha256"}).encode()).hexdigest()
            verify_archive([r],r["batch"],r["profile"],slots,ledger_path=path)
        verify(row,self.ledger.path)
        for field,value in (("closing",{"utc":"2021-01-01T00:00:00Z"}),("usage",{"status":"pending"}),
                            ("usage",{"project_fingerprint":"other"}),("usage",{"requests_by_endpoint":{"listen":0,"speak":5}}),
                            ("usage",{"provider_cost_usd":"0.000001"}),("usage",{"end_utc":row["opening"]["utc"]})):
            with self.subTest(change=value):
                changed=deepcopy(row)
                changed[field].update(value)
                with self.assertRaises(ValueError):
                    verify(changed)
        retained={**deepcopy(row),"state":"retained","posted_nusd":None}
        with self.assertRaisesRegex(ValueError,"owner decision"):
            verify(retained)
        changed=deepcopy(row)
        changed["usage"]["source"]="A different but coherent observation"
        with self.assertRaisesRegex(ValueError,"independently"):
            verify(changed,self.ledger.path)

    def test_small_pilot_is_deferred_without_credit_release(self):
        from tests.test_calibration import CalibrationTests
        helper = CalibrationTests()
        helper.root = self.out
        pilot = Ledger(self.out/"pilot",calibration=True)
        units = measured_speech(1,120)
        journal,batch,_ = helper.run_audio_fixture(pilot,units)
        held = pilot.balances()
        result = pilot.reconcile_audio(batch,dollars(3),dollars("2.95"),dollars(".01"),
                                       journal=journal,defer_small=True)
        self.assertEqual(result["status"],"deferred_to_first_measured_wave")
        self.assertEqual(pilot.balances(),held)
        self.assertIsNone(pilot.verified_speech_tariff())

    def test_only_matching_posted_pilot_counts_and_positive_subcent_charge_must_post(self):
        from runner.cap_policy import PILOT_BATCH
        from tests.test_type_caps import frozen_table
        from agent.model import MODEL_ID
        self.config.update(type_cap_policy=frozen_table(),model_id=MODEL_ID)
        self.units=measured_speech(1,1)
        with closing(self.ledger._db()) as db:
            db.executemany("INSERT INTO posted_pilots VALUES(?,?,?)",[
                ("unrelated","{}",'{"status":"posted"}'),(PILOT_BATCH,"{}",'{"status":"deferred_to_first_measured_wave"}')])
        with self.assertRaisesRegex(ValueError,"first measured tariff"):
            self.run_jobs(1)
        self.assertEqual(len(self.called),1)
        # Simulate an independent prefreeze fixture whose actual pilot did post.
        with closing(self.ledger._db()) as db:
            db.execute("UPDATE posted_pilots SET result=? WHERE batch=?",('{"status":"posted"}',PILOT_BATCH))
        original=self.reader.observe_balance
        def observed(root):
            result=original(root)
            debit = 0 if self.reader.balance_calls==3 else 2_000
            result.update(total_usd=f"{(self.reader.balance-debit)/1e9:.9f}",precision_usd="0.000000001",
                          balance_resolution_usd="0.000000001")
            return result
        old=self.reader.observe_usage
        self.reader.observe_balance=observed
        self.reader.observe_usage=lambda root,start,end:{**old(root,start,end),"provider_cost_usd":"0.000002",
                                                          "provider_cost_resolution_usd":"0.00001"}
        with patch("runner.waves.sleep") as pause:
            self.assertEqual(self.run_jobs(1),1)
        self.assertEqual((pause.call_count,self.state()[0][2],len(self.called)),(1,2000,1))

    def test_posted_pilot_uses_attributable_charge_and_keeps_other_batches_fully_reserved(self):
        from tests.test_calibration import CalibrationTests
        helper = CalibrationTests()
        helper.root = self.out
        pilot = Ledger(self.out/"pilot",calibration=True)
        units = measured_speech(60,1000)
        journal,batch,_ = helper.run_audio_fixture(pilot,units)
        pilot.reserve("another",[("other",Bound(deepgram=dollars(".2")))])
        pilot.audio_estimate("other",{"speech_billing":units})
        before = {"utc":"2026-11-20T09:00:00+00:00","project_fingerprint":"F","total_usd":"10.0","precision_usd":".01"}
        after = {**before,"utc":"2026-11-20T09:40:00+00:00","total_usd":"9.55"}
        usage = {"project_fingerprint":"F","status":"complete","stt_seconds":780,"tts_characters":13000,
                 "provider_cost_usd":"0.45","start_utc":before["utc"],"end_utc":after["utc"]}
        wrong = pilot.reconcile_posted_pilot(batch,before,after,{**usage,"stt_seconds":17},journal=journal)
        self.assertEqual(wrong["status"],"decision_required")
        usage.update(stt_seconds=767,actual_processed_seconds="765.7",stt_connection_seconds=["58.9"]*13,
                     requests_by_endpoint={"listen":13,"speak":13},tts_connection_characters=[1000]*13)
        for mismatch in ({"stt_connection_seconds":["58.9"]*12+["60.002"]},
                         {"tts_connection_characters":[1000]*11+[990,1010]},
                         {"requests_by_endpoint":{"listen":14,"speak":13}},{"provider_cost_usd":".26"}):
            change=pilot.reconcile_posted_pilot(batch,before,after,{**usage,**mismatch},journal=journal)
            self.assertEqual(change["status"],"decision_required",mismatch)
        result = pilot.reconcile_posted_pilot(batch,before,after,usage,journal=journal)
        self.assertEqual((result["status"],result["console_drop_nusd"]),("posted",dollars(".45")))
        self.assertEqual(pilot.reconcile_posted_pilot(batch,before,after,usage,journal=journal),result)
        with closing(pilot._db()) as db:
            self.assertEqual(db.execute("SELECT sum(dg) FROM spend WHERE batch=?",(batch,)).fetchone()[0],dollars(".45"))
            self.assertEqual(db.execute("SELECT dg,state FROM spend WHERE ticket='other'").fetchone(),(dollars(".2"),"reserved"))

    def test_provisional_pin_does_not_require_full_study_ceiling(self):
        from agent import Agent, ScriptedModel
        from runner.budget import Caps
        from runner.calibration import forecast, pin_profile, study_profile
        caps = Caps(agent_chars=5000)
        observations=[{"stage":s,"llm_nusd":200_000,"buffered_nusd":dollars(".035")} for s in ("primary","audio")]
        projection=forecast(caps,self.ledger.balances(),observations)
        self.assertFalse(projection["fits"])
        self.assertTrue(projection["owner_read_forecast_fits"])
        summary={"global_forecast":projection,"readback_decision":{"smokes":10},"calibration_complete":True,
                 "stages":["primary"],"maxima":{k:0 for k in asdict(caps)},"proposed_caps":asdict(caps),
                 "audio_stage_for_caps":"recheck-audio","original_audio_wiring_repairs":[],"verified_speech_tariff":None,
                 "candidate_acceptance":{"primary":{"accepted":True,"passed_ten":True,"denominator":10,"task_passes":10}}}
        row={"grade":{"passed":True},"condition":"text","prompt_sha256":Agent(ScriptedModel([]),None).prompt_sha256}
        from tests.test_type_caps import frozen_table
        with (patch("runner.calibration.summarize",return_value=summary),patch("runner.calibration.stage_rows",return_value=[row]),
              patch("runner.cap_policy.approved_policy",return_value=frozen_table())):
            with self.assertRaisesRegex(ValueError,"forecast"):
                pin_profile(self.out,self.ledger)
            pin_profile(self.out,self.ledger,owner_read_waves=True)
            self.assertEqual(study_profile(self.out)["speech_policy"],POLICY)

    def test_postfreeze_coordinator_alternates_without_opening_private_pack(self):
        from runner.postfreeze import run_queues
        args=SimpleNamespace(workers=3,live=True,stop_at=None,v0_checkout="unused0",pack="unused1",cache="unused2",out="unused3")
        commands=[]
        states=iter((75,75,0,0,0,0))
        def fake(cmd):
            commands.append(cmd)
            return next(states)
        self.assertEqual(run_queues(args,fake),0)
        self.assertEqual([cmd[2] for cmd in commands],["runner.paired","runner","runner.paired","runner","runner","runner"])
        self.assertTrue(all(cmd.count("--live")==1 for cmd in commands))
        self.assertEqual(commands[-1][-4:],["serial","--workers","1","--live"])

    @unittest.skipUnless(find_spec("pipecat") and find_spec("aiohttp"), "requires the pinned WebRTC environment")
    def test_human_microphone_uses_its_own_attributable_window(self):
        from agent.model import MODEL_ID, ScriptedModel
        from agent.voice.server import BrowserSession, VoiceServer
        from battery.scenario import load_scenario
        from runner.calibration import ROOT
        scenario=load_scenario(ROOT/"battery/scenarios/smoke/smoke-single-blocked-card-recovered.yaml")
        scenario={**scenario,"split":"dev"}
        self.run_jobs(5)
        self.reader.premium = -dollars(".001")
        original_usage = self.reader.observe_usage
        def human_usage(root,start,end):
            return {**original_usage(root,start,end),"stt_seconds":1,"actual_processed_seconds":"0.999",
                    "stt_connection_seconds":["0.999"],"tts_connection_characters":[100],
                    "requests_by_endpoint":{"listen":1,"speak":1}}
        self.reader.observe_usage = human_usage
        with patch("agent.voice.server._git_identity",return_value={}):
            server=VoiceServer(port=8765,live=True,ledger=self.ledger,trace_dir=self.out/"interactive",
                               human_scenario=scenario,agent_version="v0",owner_read_profile="fixture",
                               openai_key="fixture",deepgram_key="fixture")
        session=BrowserSession(config=server,fixture=None,session_id="f"*32)
        def speech(_key,caps,**kwargs):
            self.assertTrue(session.reservation_ticket)
            self.ledger.audio_estimate(session.reservation_ticket,{"speech_billing":measured_speech(2,100),
                                                                   "llm_nusd":300})
            raise RuntimeError("fixture disconnect")
        async def exercise():
            # The real microphone transport proves its peer before billing starts.
            # This test supplies that event and exercises the real wave and ledger.
            async def negotiate(_sdp):
                from tests.test_voice_server import VoiceBudgetPreflightTests
                VoiceBudgetPreflightTests.mock_connected(session)
                return {"type":"answer", "sdp":"fixture"}

            with (patch("runner.waves.WaveRun",side_effect=lambda ledger,config:WaveRun(ledger,config,self.reader)),
                  patch.object(session,"_negotiate",side_effect=negotiate),
                  patch("agent.voice.server.OpenAIChatModel", return_value=ScriptedModel([], MODEL_ID)),
                  patch("agent.voice.server.deepgram_services",side_effect=speech)):
                await session.offer("fixture")
                self.assertIsNone(session.speech_wave)
                self.assertIsNone(session.reservation_ticket)
                session._transport_message('{"type":"ready"}')
                challenge=json.loads(session.browser_channel.send.call_args.args[0])
                session._transport_message(json.dumps({"type":"connection_proof","nonce":challenge["nonce"]}))
                await session.expiry_task
                self.assertTrue(any(r["kind"]=="stopped" and r["reason"]=="setup_failed" for r in session.audit))
        asyncio.run(exercise())
        self.assertEqual([s for _,s,_ in self.state()],["posted","posted"])
        archive=json.loads((server.human_dir/session.id/"speech-waves.jsonl").read_text())
        self.assertEqual(archive["usage"]["actual_processed_seconds"],"0.999")
        self.assertEqual(archive["posted_nusd"],measured_speech(2,100)["regular_nusd"]-dollars(".001"))
