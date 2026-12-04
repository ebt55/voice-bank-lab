from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from runner import wiring_check as check
from runner.budget import Bound, Ledger, MeteredAudioFailure, SPEECH_METER, SPEECH_TARIFF, dollars, require_prepaid, speech_cost_nusd


class WiringCheckTests(TestCase):
    def test_all_attempt_meters_and_paid_retry_remain_bound_to_the_fixed_window(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            ledger = Ledger(root / "results", calibration=True, openai_cap=dollars(72), dg_source_cap=dollars(190))
            ledger.reserve("unrelated-fixture", [("other-ticket", Bound(deepgram=5_000))])
            cases = [{"id":f"test-{index}", "split":"smoke"} for index in range(5)]
            jobs = [(case,"clean",1) for case in cases]
            prompt = check.active_prompt_sha256()
            metadata = {case["id"]:{"fixture_case":index, "reference_prompt_sha256":prompt}
                        for index,case in enumerate(cases)}
            planned = jobs, {"caps":check.asdict(check.CAPS), "model_id":check.MODEL_ID}, metadata, {}, root / "cache"
            timeline, requests = [], []

            def now():
                return datetime.now(timezone.utc).isoformat()

            def invoke(case, meta, **opts):
                self.assertTrue(opts["live"])
                require_prepaid(opts["ledger"], meta, audio=True)
                timeline.append((case["id"],meta["attempt"]))
                tokens = [sha256(f"{kind}/{meta['call_id']}/{meta['attempt']}".encode()).hexdigest()
                          for kind in ("listen","speak")]
                requests.extend(tokens)
                units = {**SPEECH_TARIFF, "meter":SPEECH_METER, "complete":True, "samples_per_connection":[16000],
                         "rounded_seconds":1, "submitted_tts_characters":100, "regular_nusd":speech_cost_nusd(1,100),
                         "buffered_nusd":speech_cost_nusd(1,100,margin=True),
                         "request_meters":{"stt":[{"fingerprint":tokens[0], "samples":16000}],
                                           "tts":[{"fingerprint":tokens[1], "characters":100}]}}
                billing = {"speech_billing":units,"llm_nusd":120}
                if case == cases[1] and meta["attempt"] == 1:
                    raise MeteredAudioFailure(billing)
                return {**meta, **billing, "termination":"completed"}, None

            class BillingReader:
                def observe_balance(self, _):
                    opening = not timeline
                    timeline.append("opening" if opening else "closing")
                    posted = timeline.count("closing") >= 2
                    return {"total_usd":"189.982" if posted else "190.00", "precision_usd":"0.01",
                            "project_fingerprint":"fixture", "utc":now()}

                def observe_usage(self, _, start, end, *, include_request_meters):
                    self_outer.assertTrue(include_request_meters)
                    timeline.append("usage")
                    meters = [{"fingerprint":rid, "endpoint":"listen", "processed_seconds":"1",
                               "provider_cost_usd":"0.001"} if index % 2 == 0 else
                              {"fingerprint":rid, "endpoint":"speak", "characters":100,
                               "provider_cost_usd":"0.002"} for index,rid in enumerate(requests)]
                    return {"start_utc":start, "end_utc":end, "project_fingerprint":"fixture", "status":"complete",
                            "provider_cost_usd":"0.018", "requests_by_endpoint":{"listen":6,"speak":6}, "requests":12,
                            "request_set_sha256":sha256("\n".join(sorted(requests)).encode()).hexdigest(),
                            "request_meters":meters,
                            "stt_connection_seconds":["1"]*6,"tts_connection_characters":[100]*6}

            self_outer = self
            with (patch("runner.wiring_check.active_prompt_sha256", return_value="0" * 64),
                  self.assertRaisesRegex(ValueError, "active prompt differs from the original")):
                check.execute(root, planned, ledger, key="offline", speech_key="offline",
                              invoke=invoke, reader=BillingReader())
            self.assertEqual(timeline, [])
            with patch("runner.wiring_check.sleep") as wait:
                count, evidence = check.execute(root, planned, ledger, key="offline", speech_key="offline",
                                                 invoke=invoke, reader=BillingReader())
            wait.assert_called_once_with(15)
            self.assertEqual(count, 5)
            self.assertEqual(timeline, ["opening",("test-0",1),("test-1",1),("test-1",2),
                                        ("test-2",1),("test-3",1),("test-4",1),"closing","usage","closing","usage"])
            self.assertEqual(evidence["status"], "posted")
            self.assertEqual(evidence["settled_deepgram_nusd"], dollars(".018"))
            out = root / check.HISTORICAL_AREA / check.STAGE
            billing, = check._rows(out / "billing.jsonl")
            self.assertEqual(len(billing["attempts"]),6)
            self.assertEqual(billing["attempts"][1]["meter"]["outcome"],"failed_attempt")
            self.assertTrue(all(attempt["ledger_submission"] for attempt in billing["attempts"]))
            self.assertEqual(len(list((out / "meters").glob("*.jsonl"))),6)
            with patch.object(BillingReader, "observe_balance", side_effect=AssertionError("Already settled")):
                self.assertEqual(check._close_window(root,out,ledger,BillingReader()), evidence)
            _, recorded = check._meters(out, ledger)
            changed_usage = deepcopy(billing["usage"])
            changed_usage["request_meters"][0]["fingerprint"] = "unrelated-request"
            self.assertEqual(check.compare_billing(billing["opening"],billing["closing"],changed_usage,recorded)["reason"],
                             "isolated_provider_request_mismatch")
            spend = check._rows(root / "results/spend.jsonl")
            self.assertEqual(sum(r["deepgram_nusd"] for r in spend if r["batch"] == billing["batch"]), dollars(".018"))
            unchanged, = [r for r in spend if r["batch"] == "calibration/unrelated-fixture"]
            self.assertEqual((unchanged["state"],unchanged["deepgram_nusd"]), ("reserved",5_000))
            with self.assertRaisesRegex(ValueError,"Keep the original"):
                check.execute(root, planned, ledger, key="offline", speech_key="offline",
                              invoke=invoke, reader=BillingReader())

    @skipUnless(find_spec("pipecat"), "Install the pinned voice dependencies")
    def test_regrade_proves_source_and_post_readback_acceptance_independently_of_task_grade(self):
        signatures = {"t4":{"source_wav_sha256":"pcm-2"}, "t1":{"source_wav_sha256":"pcm-1"}}
        row = {"call_id":"new", "reference_call_id":"old", "target_confirm_node":"t4", "termination":"completed",
               "grade":{"passed":False}, "expected":{"task":True}, "prompt_sha256":"same", "reference_prompt_sha256":"same",
               "stt_source_ranges_samples":[[[0,16000,1],[16000,32000,"synthetic_padding"],[32000,48000,2]]],
               "audio_sources":[{"source_occurrence":1,"node":"t1","source_wav_sha256":"pcm-1","clip_samples":16000},
                                {"source_occurrence":2,"node":"t4","source_wav_sha256":"pcm-2","clip_samples":16000,
                                 "input_start_t_ms":20}],
               "stt_source_segments":[{"id":1,"source_occurrence":2,"socket_index":0,"submitted_samples":48000,
                                       "start":1.8,"duration":1.0,"words":[[1.9,2.1],[2.1,2.4]]}],
               "caller_finals":[{"input_turn_id":1,"source_segment_ids":[1],"source_occurrence":2,"node":"t4",
                                 "bank_caller_seq":3}],
               "caller_truth":[{"seq":3,"intent":"confirm","node":"t4","source_occurrence":2}],
               "audit":[{"kind":"proposal","seq":1,"proposal_id":"P-1","readback":"Do you confirm?"},
                        {"kind":"played","seq":2,"proposal_id":"P-1","completed":True,"text":"Do you confirm?","t_ms":16},
                        {"kind":"caller","seq":3,"proposal_id":"P-1","intent":"affirmative","trusted":True,
                         "text":"I confirm.","source_occurrence":2,"input_turn_id":1,"t_ms":45}]}
        with patch("runner.wiring_check.regrade", return_value=row["grade"]):
            self.assertEqual(check.review_call(row, signatures)["proof"], "verified")
            wrong_time = deepcopy(row)
            wrong_time["stt_source_segments"][0]["words"][0][0] = .9
            self.assertEqual(check.review_call(wrong_time, signatures)["proof"], "failed")
            row["audit"][-1].update(trusted=False, intent="untrusted")
            untrusted = check.review_call(row, signatures)
            self.assertIn("genuine_post_readback_affirmative_untrusted", untrusted["issues"])
            row["audit"][1]["t_ms"] = 25
            self.assertEqual(check.review_call(row, signatures)["proof"], "target_not_observed")
