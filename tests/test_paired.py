"""Disposable repositories and in-process bank controls; no private pack or service connections."""
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent import Agent, ScriptedModel
from agent.model import MODEL_ID, REASONING_EFFORT
from battery.schema import DEV_MIX, validate
from runner.budget import Caps, Ledger, MODEL_RATES
from runner.calibration import digest as profile_digest, study_profile
from reports.records import UnreleasedEvidence, read_project_calls
from runner.paired import PROTOCOL, check_paths, import_completed, paired_jobs, run_paired
from runner.plan import digest_files, frozen_code
from runner.paired_worker import worker_slot
from tests.scenario_fixtures import card_case

ROOT = Path(__file__).resolve().parents[1]


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), "-c", "user.name=Offline fixture",
                                    "-c", "user.email=fixture@example.invalid", *args],
                                   stderr=subprocess.PIPE, text=True).strip()


class FrozenPairTests(unittest.TestCase):
    def test_assignments_and_private_directory_boundaries(self):
        cases = [{"id":f"assignment-{kind}-{n}","type":kind,"split":"dev"}
                 for kind in DEV_MIX for n in range(2)]
        plan = paired_jobs(cases)
        self.assertEqual(plan, paired_jobs(list(cases)))
        for n in range(0, len(plan), 2):
            (first, cond, rep), (second, cond2, rep2) = plan[n:n+2]
            self.assertEqual((first["id"], cond, rep), (second["id"], cond2, rep2))
            self.assertEqual((first["_version"], second["_version"]),
                             ("v1","v0") if n % 4 else ("v0","v1"))
        coprimary = paired_jobs(cases, audio_only=True, conditions="clean,noise_codec")
        self.assertEqual(len(coprimary), len(cases) * 2 * 3 * 2)
        self.assertEqual({cond for _, cond, _ in coprimary}, {"clean", "noise_codec"})
        for n in range(0, len(coprimary), 2):
            (first, cond, rep), (second, cond2, rep2) = coprimary[n:n+2]
            self.assertEqual((first["id"], cond, rep), (second["id"], cond2, rep2))
            self.assertEqual((first["_version"], second["_version"]),
                             ("v1", "v0") if n % 4 else ("v0", "v1"))
        with self.assertRaisesRegex(ValueError, "audio-only"):
            paired_jobs(cases, audio_only=True, conditions="text,clean")
        with self.assertRaisesRegex(ValueError, "Unknown paired condition"):
            paired_jobs(cases, conditions="clean,bogus")
        with self.assertRaises(ValueError):
            check_paths({"v1":ROOT, "v0":ROOT / "nested"}, ())

    def test_dev_140_interleaved_text_runner_plan_offline_fixture_and_budget_settlement(self):
        import io
        from contextlib import redirect_stdout
        from runner import paired_dev_text as dev_text
        from runner.budget import Bound, dollars
        from runner.paired_resource_decision import TABLE
        from runner.paired_selection import DEV_SHA

        jobs, config = dev_text.plan(ROOT)
        self.assertEqual(config["dev_pack_sha256"], DEV_SHA)
        self.assertEqual(config["cap_table_sha256"], TABLE)
        self.assertEqual((config["scenarios"], config["repeats_per_arm"], config["max_attempts"]), (140, 3, 840))
        self.assertEqual(len(jobs), 840)
        for idx in range(0, len(jobs), 2):
            (c0, v0, r0), (c1, v1, r1) = jobs[idx], jobs[idx + 1]
            self.assertEqual((c0["id"], r0), (c1["id"], r1))
            self.assertEqual((v0, v1), ("v1", "v0") if idx % 4 else ("v0", "v1"))

        with TemporaryDirectory() as scratch:
            tmp = Path(scratch)
            fixture_out = tmp / "fixture-out"
            fixture_summary = tmp / "evidence/summary.json"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(dev_text.main(["--fixture", "--limit", "12", "--out", str(fixture_out),
                                                "--summary-out", str(fixture_summary)]), 0)
            parsed = json.loads(stdout.getvalue())
            self.assertEqual((parsed["mode"], parsed["assigned"], parsed["observed"], parsed["complete"]),
                             ("fixture", 840, 12, False))
            self.assertEqual(parsed["arms"]["v0"]["observed"], 6)
            self.assertEqual(parsed["arms"]["v1"]["observed"], 6)
            self.assertEqual(json.loads(fixture_summary.read_text(encoding="utf8")), parsed)

            ledger = Ledger(tmp / "ledger", openai_cap=dollars(72))
            live_out = tmp / "live-sim"
            live_summary = tmp / "live-evidence/summary.json"

            def fake_live(case, meta, service, key, *, ledger=None, reasoning_effort=None, provider_api=None):
                from runner.calls import text_call
                row, _ = text_call(case, meta, "fake")
                idx = int(meta["call_id"].rsplit("-", 1)[1])
                req_id = f"req_dev140_{idx}"
                resp_id = f"resp_dev140_{idx}"
                usage = {"input_tokens": 1200, "output_tokens": 80, "reasoning_tokens": 0}
                event = {"request_id": req_id, "response_id": resp_id, "requested_model_id": "gpt-6-luna",
                         "model_id": "gpt-6-luna", "provider_api": "responses", "reasoning_effort": "none",
                         "cached_input_tokens": 0, "cache_write_tokens": 0, "completed": True, "usage": usage}
                cost = 1200 * 100 + 80 * 500
                row.update(model_id="gpt-6-luna", model_events=[event],
                           provider_receipts=[{k: event[k] for k in ("request_id", "response_id", "model_id",
                                              "provider_api", "cached_input_tokens", "cache_write_tokens",
                                              "completed", "usage")}],
                           model_usage={"input_tokens": 1200, "output_tokens": 80, "reasoning_tokens": 0,
                                        "request_output": 80, "input_preflight": 1500, "complete": True},
                           llm_nusd=cost)
                return row, Bound(llm=cost)

            first = dev_text.run(live_out, jobs, config, ledger, "offline-key", limit=4, workers=2,
                                 summary_out=live_summary, call=fake_live)
            self.assertEqual((first["observed"], first["paired"]["complete_pairs"]), (4, 2))
            second = dev_text.run(live_out, jobs, config, ledger, "offline-key", limit=2, workers=2,
                                  summary_out=live_summary, call=fake_live)
            self.assertEqual((second["observed"], second["paired"]["complete_pairs"]), (6, 3))
            self.assertEqual(dev_text.review(live_out), second)
            self.assertEqual(json.loads(live_summary.read_text(encoding="utf8")), second)

    def test_abandoned_coordinator_cannot_start_a_fifth_paid_process(self):
        with TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.sqlite"
            with ExitStack() as occupied:
                for _ in range(4):
                    occupied.enter_context(worker_slot(ledger, 0))
                with self.assertRaises(TimeoutError):
                    with worker_slot(ledger, 0):
                        self.fail("Admitted a fifth call")
            with worker_slot(ledger, 0):
                pass

    def test_legacy_single_version_path_refuses_before_opening_any_pack(self):
        from runner.__main__ import main, parser
        args = parser().parse_args(["measure", "--split", "heldout", "--mode", "audio", "--live"])
        with patch("runner.__main__.load_pack", side_effect=AssertionError("Opened pack before refusal")):
            with self.assertRaisesRegex(ValueError, "paired operator"):
                main(args)

    def test_issued_tags_exclude_scripts_and_postrelease_changes_are_data_only(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch) / "source"
            corpus = root / "battery/scenarios/heldout"
            corpus.mkdir(parents=True)
            ledger = root / "battery/FREEZE.md"
            base_text = "Reviewed synthetic fixtures.\n" + "dev_sha256=" + "a"*64 + "\nheldout_sha256=" + "b"*64 + "\n"
            ledger.write_text(base_text)
            git(root, "init", "-q")
            git(root, "add", ".")
            git(root, "commit", "-qm", "synthetic baseline")
            git(root, "tag", "v0-frozen")
            dummy = corpus / "dummy.yaml"
            dummy.write_text("disposable test data")
            with self.assertRaises(ValueError):
                frozen_code(root, "v0")
            dummy.unlink()
            ledger.write_text(base_text + "Synthetic v1 checkpoint.\n")
            git(root, "add", ".")
            git(root, "commit", "-qm", "synthetic candidate")
            git(root, "tag", "v1-frozen")
            frozen = frozen_code(root, "v1", exact_head=True)
            ledger.write_text(ledger.read_text() + "Synthetic import documented.\n")
            dummy.write_text("disposable test data")
            git(root, "add", ".")
            self.assertEqual(frozen_code(root, "v1"), frozen)
            with self.assertRaises(ValueError):
                frozen_code(root, "v1", exact_head=True)
            git(root, "commit", "-qm", "publish synthetic data")
            clone = Path(scratch) / "released"
            git(Path(scratch), "clone", "--quiet", str(root), str(clone))
            self.assertEqual(frozen_code(clone, "v1"), frozen)
            with self.assertRaises(ValueError):
                frozen_code(clone, "v1", exact_head=True)
            for path in ("battery/scenarios/heldout/engine.py", "battery/scenarios/heldout/nested/dummy.yaml",
                         "battery/scenarios/dev/dummy.yaml", "battery/controls/test_change.py"):
                with self.subTest(path=path):
                    extra = clone / path
                    extra.parent.mkdir(parents=True, exist_ok=True)
                    extra.write_text("unexpected fixture delta")
                    with self.assertRaises(ValueError):
                        frozen_code(clone, "v1")
                    extra.unlink()
            released_ledger = clone / "battery/FREEZE.md"
            old = released_ledger.read_text()
            for bad in (old.replace("b"*64, "c"*64), old.replace("Reviewed synthetic fixtures.\n", ""),
                        old + "dev_sha256=" + "a"*64 + "\n"):
                released_ledger.write_text(bad)
                with self.assertRaises(ValueError):
                    frozen_code(clone, "v1")
            released_ledger.write_text(old)
            git(clone, "tag", "-f", "v1-frozen")
            with self.assertRaisesRegex(ValueError, "absent from the frozen tags"):
                frozen_code(clone, "v1", exact_head=True)
            git(clone, "tag", "-f", "v1-frozen", frozen)
            git(clone, "tag", "-f", "v0-frozen")
            with self.assertRaisesRegex(ValueError, "absent from the frozen tags"):
                frozen_code(clone, "v1")

    def test_report_gate_accepts_only_the_full_canonical_import(self):
        with TemporaryDirectory() as scratch:
            tmp = Path(scratch).resolve()
            root, out = tmp / "fixture-checkout", tmp / "fixture-batch"
            (root / "battery").mkdir(parents=True)
            out.mkdir()
            digest = "b" * 64
            (root / "battery/FREEZE.md").write_text(f"heldout_sha256={digest}\n")
            git(root, "init", "-q")
            git(root, "add", ".")
            git(root, "commit", "-qm", "disposable frozen fixture")
            git(root, "tag", "v0-frozen")
            git(root, "tag", "v1-frozen")
            commits = {v:git(root, "rev-parse", "HEAD") for v in ("v0","v1")}
            # Metadata-only, never loaded as authored scenarios or sent to an agent.
            cases = [{"id":f"placeholder-{n}","type":"single","split":"heldout"} for n in range(60)]
            jobs = paired_jobs(cases)
            config = {"protocol":PROTOCOL, "pack_sha256":digest, "frozen_commits":commits,
                      "origin":"synthetic", "purpose":"battery"}
            target = root / "results/released/paired-heldout"
            with sqlite3.connect(out / ".run.sqlite") as db:
                db.executescript("CREATE TABLE run(id,config);CREATE TABLE jobs(id,plan,record,state,attempt);"
                                 "CREATE TABLE faults(id,attempt,reason);")
                db.execute("INSERT INTO run VALUES(?,?)", ("fixture", json.dumps(config)))
                for i,(case,condition,repeat) in enumerate(jobs):
                    version = case["_version"]
                    row = {"schema":1, "origin":"synthetic","purpose":"battery","attempt":1,"split":"heldout",
                           "scenario_id":case["id"],"condition":condition,"repeat":repeat,"agent_version":version,
                           "call_id":f"fixture-{i+1}","frozen_commit":commits[version],
                           "termination":"infrastructure","grade":{"passed":None}}
                    db.execute("INSERT INTO jobs VALUES(?,?,?,?,1)",
                               (i,json.dumps([case,condition,repeat]),json.dumps(row),"done" if i else "planned"))
                db.commit()
                with self.assertRaises(ValueError):
                    import_completed(out,target,jobs,commits,digest)
                self.assertFalse(target.exists())
                db.execute("UPDATE jobs SET state='done',attempt=0 WHERE id=0")
                db.commit()
                with self.assertRaises(ValueError):
                    import_completed(out,target,jobs,commits,digest)
                db.execute("UPDATE jobs SET attempt=1 WHERE id=0")
            db.close()
            self.assertEqual(import_completed(out,target,jobs,commits,digest),1152)
            self.assertEqual(len(read_project_calls(target,root)),1152)
            with (target / "calls.jsonl").open("a",encoding="utf8") as stream:
                stream.write("\n")
            with self.assertRaises(UnreleasedEvidence):
                read_project_calls(target,root)

    def test_checkout_dispatch_reservations_cutoff_resume_and_verified_import(self):
        with TemporaryDirectory() as scratch:
            tmp = Path(scratch).resolve()
            roots = {v: tmp / v for v in ("v0","v1")}
            base = roots["v1"]
            base.mkdir()
            # Freeze the actual worker, assignment and ledger checks. Replace only the hosted service entry points.
            for name in ("agent/model.py","runner/paired_worker.py","runner/budget.py","runner/plan.py","runner/calibration.py","runner/journal.py",
                         "runner/trial_stages.py","runner/waves.py","runner/speech_lease.py","runner/type_caps.py",
                         "runner/cap_policy.py","battery/scenario.py","battery/schema.py"):
                dest = base / name
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(ROOT / name, dest)
                (dest.parent / "__init__.py").touch()
            for name in ("__init__.py", "v0.py", "otp_input.py", "identity_questions.py"):
                shutil.copyfile(ROOT / "agent" / name, base / "agent" / name)
            shutil.copytree(ROOT / "bank", base / "bank", ignore=shutil.ignore_patterns("__pycache__"))
            (base / ".gitignore").write_text("__pycache__/\n.work/\n")
            (base / "runner/calls.py").write_text(
                "from pathlib import Path\nfrom runner.budget import Bound\n"
                "def text_call(case, meta, service, key, *, ledger=None):\n"
                " assert key == 'fixture' and service == 'live' and meta['readback_decision']['code_spoken']\n"
                " return {**meta,'schema':1,'termination':'completed','grade':{'passed':True},"
                "'fixture_checkout':Path.cwd().name}, Bound(llm=1)\n")
            voice = base / "agent/voice"
            voice.mkdir()
            for name in ("__init__.py", "dob_words.py"):
                shutil.copyfile(ROOT / "agent/voice" / name, voice / name)
            (voice / "battery.py").write_text(
                "from pathlib import Path\nfrom runner.budget import Bound\n"
                "def audio_call(case, meta, **opts):\n"
                " assert opts['live'] and opts['deepgram_key']=='fixture' and opts['ledger'].exists()\n"
                " assert meta['readback_decision']['code_spoken']\n"
                " rel='audio/'+meta['call_id']+'.wav'\n"
                " target=Path(opts['output_dir'])/rel\n"
                " target.parent.mkdir(exist_ok=True); target.write_bytes(b'fixture')\n"
                " return {**meta,'schema':1,'termination':'completed','grade':{'passed':True},"
                "'fixture_checkout':Path.cwd().name,'cache_path':str(opts['cache_dir']),'audio_path':rel}, Bound(llm=1)\n")
            caps = Caps()
            decision = {"code_spoken":True,"smokes":10,"source_sha256":"f"*64}
            profile = {"schema":1,"scenario_schema":2,"model_id":MODEL_ID,"model_nusd_per_token": list(MODEL_RATES[MODEL_ID]),
                       "reasoning_effort":REASONING_EFFORT,"caps":asdict(caps),
                       "maxima":{k:0 for k in asdict(caps)},"verified_speech_tariff":{"test":"local"},
                       "speech_policy":"verified_buffered_estimates", "reservation_wave_size":None,
                       "accepted_smokes":{"passed_ten":True,"task_passes":10,"denominator":10},
                       "readback_decision":decision, "prompt_sha256":Agent(ScriptedModel([]),None,code_spoken_readback=True).prompt_sha256}
            profile["profile_sha256"] = profile_digest(profile)
            (base / "agent/study_profile.json").write_text(json.dumps(profile))
            self.assertEqual(study_profile(base), profile)
            git(base, "init", "-q")
            git(base, "add", ".")
            git(base, "commit", "-qm", "freeze fake service adapters")
            git(base, "tag", "v0-frozen")
            git(tmp, "clone", "--quiet", str(base), str(roots["v0"]))
            (base / "agent/v1.py").write_text("VERSION = 'v1'\n")
            git(base, "add", "agent/v1.py")
            git(base, "commit", "-qm", "fake v1")
            git(base, "tag", "v1-frozen")
            commits = {v:frozen_code(root,v,exact_head=True) for v,root in roots.items()}

            case = validate(card_case())
            pack = [case]
            jobs = [({**case, "_version": v}, cond, 1) for cond, order in
                    (("text", ("v0","v1")), ("clean", ("v1","v0"))) for v in order]
            filename = case["id"] + ".yaml"
            files = [(filename, (json.dumps(case) + "\n").encode())]
            digest = digest_files(files)
            scripts = base / "published-synthetic"
            config = {"protocol":PROTOCOL, "purpose":"battery", "origin":"synthetic",
                      "pack_sha256":digest, "frozen_commits":commits, "caps":asdict(caps), "model_id":MODEL_ID,
                      "readback_decision":decision, "profile_sha256":profile["profile_sha256"], "reasoning_effort":REASONING_EFFORT}
            out, cache, imported = tmp / "results-private", tmp / "cache-private", base / "released/paired"
            ledger = Ledger(tmp / "shared-ledger")
            env = {**os.environ,"OPENAI_API_KEY":"fixture","DEEPGRAM_API_KEY":"fixture"}
            def run(stop=None):
                return run_paired(pack,jobs,config,roots,cache,out,ledger,caps,workers=4,stop_at=stop,env=env)
            # The frozen fixture implements its own audio adapter and has no WAV cache to prepare.
            with patch.dict("sys.modules", {"runner.prepare_audio": SimpleNamespace(require_assets=Mock())}):
                self.assertEqual(run(datetime(2000,1,1,tzinfo=timezone.utc)), 0)
                with self.assertRaises(ValueError):
                    import_completed(out, imported, jobs, commits, digest, scripts=scripts, files=files)
                self.assertFalse(imported.exists())
                self.assertFalse(scripts.exists())
                self.assertEqual(run(), 4)
                spent = ledger.balances()
                self.assertEqual(run(), 4)
                self.assertEqual(spent, ledger.balances())

            self.assertEqual(import_completed(out, imported, jobs, commits, digest, scripts=scripts, files=files), 4)
            self.assertEqual(import_completed(out, imported, jobs, commits, digest, scripts=scripts, files=files), 4)
            self.assertEqual((scripts / filename).read_bytes(), files[0][1])
            (scripts / filename).unlink()
            self.assertEqual(import_completed(out, imported, jobs, commits, digest, scripts=scripts, files=files), 4)
            self.assertEqual((scripts / filename).read_bytes(), files[0][1])
            (scripts / filename).write_bytes(b"owner changed the copy")
            with self.assertRaises(ValueError):
                import_completed(out, imported, jobs, commits, digest, scripts=scripts, files=files)
            self.assertEqual((scripts / filename).read_bytes(), b"owner changed the copy")
            rows = [json.loads(line) for line in (imported / "calls.jsonl").read_text().splitlines()]
            self.assertEqual([(r["termination"], r["grade"]["passed"]) for r in rows],
                             [("completed", True)] * 4, [r["grade"] for r in rows])
            self.assertTrue(all(r["paired_started_utc"] <= r["paired_finished_utc"] for r in rows))
            self.assertEqual([r["fixture_checkout"] for r in rows], ["v0","v1","v1","v0"])
            self.assertEqual({r["cache_path"] for r in rows if "cache_path" in r}, {str(cache)})
            self.assertEqual(len(list((imported / "audio").glob("*.wav"))), 2)
            self.assertEqual(json.loads((imported / "paired-complete.json").read_text())["terminal"], 4)
            (base / "runner/journal.py").write_text("# untracked evaluator change\n")
            with self.assertRaises(ValueError):
                frozen_code(base, "v1")
            git(base, "add", "runner/journal.py")
            git(base, "commit", "-qm", "alter evaluator")
            git(base, "tag", "-f", "v1-frozen")
            with self.assertRaises(ValueError):
                frozen_code(base, "v1")
