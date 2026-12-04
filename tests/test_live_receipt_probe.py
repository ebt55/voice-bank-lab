"""One-call admission, microphone consent and two-provider settlement without any network or browser."""

from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from agent.model import MODEL_ID, reasoning_effort_for
from runner import deepgram_billing as billing
from runner.budget import Bound, Ledger, SPEECH_METER, SPEECH_TARIFF, USD, atomic_lines, speech_cost_nusd
from runner.speech_lease import provider_lease
from tools.live_receipt_funding import BOUND, BrowserFunding, model_cost, reconcile, reservation, save, speech_charge


OPEN = "2026-11-28T00:00:00+00:00"
END = "2026-11-28T00:01:00+00:00"
CLOSE = "2026-11-28T00:01:05+00:00"
TICKET = "voice-" + "a" * 32
SESSION = "interactive-voice-" + "b" * 32


def balance(utc, amount):
    return {"utc":utc, "project_fingerprint":"project", "total_usd":str(amount),
            "precision_usd":"0.01", "balance_resolution_usd":"0.00000001"}


def submissions():
    identify = lambda name: sha256(name.encode()).hexdigest()
    return {**SPEECH_TARIFF, "meter":SPEECH_METER, "complete":True, "samples_per_connection":[32000],
            "rounded_seconds":2, "submitted_tts_characters":200, "regular_nusd":speech_cost_nusd(2, 200),
            "buffered_nusd":speech_cost_nusd(2, 200, margin=True), "request_meters":{
                "stt":[{"fingerprint":identify("listen-1"), "samples":32000}],
                "tts":[{"fingerprint":identify("speak-1"), "characters":200}]}}


def official():
    rows = [{"project_uuid":"project", "created":"2026-11-28T00:00:02Z", "request_id":"listen-1", "path":"/v1/listen",
             "response":{"completed":True, "details":{"total_audio":"1.98", "usd":"0.00031"}}},
            {"project_uuid":"project", "created":"2026-11-28T00:00:04Z", "request_id":"speak-1", "path":"/v1/speak",
             "response":{"completed":True, "details":{"usd":"0.00600"}, "tts_details":{"speech_segments":[{"characters":200}]}}}]
    report = billing._summarize(rows, "project", billing._time(OPEN), billing._time(CLOSE), include_request_meters=True)
    return {**report, "start_utc":OPEN, "end_utc":CLOSE, "project_fingerprint":"project", "provider_cost_resolution_usd":"0.00001"}


def model_record():
    tokens = {"input_tokens":216, "output_tokens":12}
    event = {"model_id":MODEL_ID, "requested_model_id":MODEL_ID, "reasoning_effort":reasoning_effort_for(MODEL_ID),
             "request_id":"synthetic-test-id", "completed":True, "usage":tokens}
    meter = {"llm_nusd":15600, "model_usage":{**tokens, "complete":True}, "speech_billing":submissions()}
    trace = [{"kind":"model_receipts", "events":[event]}, {"kind":"exploratory_billing", "t_ms":4500, **deepcopy(meter)}]
    return trace, meter


@unittest.skipUnless(find_spec("pipecat") and find_spec("playwright"), "requires the pinned browser voice environment")
class CallEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global probe
        from web import check_live_receipt as probe

    def test_dry_plan_only_reads_source_and_existing_build(self):
        with TemporaryDirectory() as temp, ExitStack() as stack:
            front = Path(temp)
            (front / ".next").mkdir()
            (front / ".next/BUILD_ID").write_text("test-build")
            (front / "public").mkdir()
            (front / "public/playout-observer.js").write_text("// offline dry-plan fixture")
            chunk = front / ".next/static/chunks/app/call/page-test.js"
            chunk.parent.mkdir(parents=True)
            chunk.write_text("// compiled fixture")
            stack.enter_context(patch.object(probe, "FRONT", front))
            for function in ("run_call", "canonical_ledger", "key_from_local", "caller_sources", "_speech_key"):
                stack.enter_context(patch.object(probe, function, side_effect=AssertionError(function)))
            for name in ("observe_balance", "observe_usage"):
                stack.enter_context(patch.object(billing, name, side_effect=AssertionError(name)))
            stack.enter_context(patch("builtins.print"))
            stack.enter_context(patch("sys.stderr"))
            self.assertEqual(probe.main([]), 0)
            with self.assertRaises(SystemExit):
                probe.main(["--live", "--expect-plan", "stale"])

    def test_receiver_ack_and_exact_bank_text_are_both_required(self):
        rows = probe.read_rows(probe.REFERENCE / "trace.jsonl")
        audit = next(r["events"] for r in rows if r["kind"] == "bank_audit")
        p = next(r for r in audit if r["kind"] == "proposal")
        readback = p["readback"]
        played = next(r for r in rows if r["kind"] == "assistant_played" and r["text"] == readback)
        boundary = audit.index(next(r for r in audit if r["kind"] == "played" and r["text"] == readback)) + 1
        audit = audit[:boundary]
        self.assertEqual(probe.confirmed_terms(audit, rows, played, readback), "send_fresh_yes")
        self.assertEqual(probe.confirmed_terms(audit, [r for r in rows if r["kind"] != "playout_ack"], played, readback), "receiver_ack_missing")
        self.assertEqual(probe.confirmed_terms(audit, rows, played, readback + " changed"), "different_readback")
        self.assertEqual(probe.confirmed_terms([], rows, played, readback), "clarification_or_refusal")
        altered = deepcopy(audit)
        next(r for r in altered if r["kind"] == "proposal")["args"]["term_months"] = 6
        self.assertEqual(probe.confirmed_terms(altered, rows, played, readback), "different_terms")

    def test_handshake_failure_cannot_dispatch_a_second_request(self):
        connect = Mock(side_effect=OSError())
        first = probe.one_connection(connect)
        with self.assertRaises(OSError):
            first()
        with self.assertRaisesRegex(ValueError, "second paid connection"):
            first()
        connect.assert_called_once()

    def test_tap_forwards_only_real_recognizer_frames_without_using_a_template(self):
        from contextvars import ContextVar
        from types import SimpleNamespace
        seen = []
        async def recognize(audio):
            seen.append(audio)
            yield "September 23rd, 1991"
        live = SimpleNamespace(run_stt=recognize, _source_input=ContextVar("test", default=(3,0)),
              _client=SimpleNamespace(listen=SimpleNamespace(v1=SimpleNamespace(connect=Mock()))), _dob_recovery=SimpleNamespace())
        aura = SimpleNamespace(_websocket_connect=Mock())
        capture = probe.SpeechCapture()
        async def deliver():
            return [f async for f in live.run_stt(b"\x02\x03")]
        with patch.object(probe, "deepgram_services", return_value=(live,aura)) as factory, patch.object(probe, "compare_clip", side_effect=AssertionError):
            pair = capture.build("synthetic", probe.PILOT, enable_dob_recovery=True, track_input_sources=True)
            self.assertEqual(pair, (live, aura))
            # Both async generators have synchronous in-memory producers, so no browser or socketpair is needed.
            with self.assertRaises(StopIteration) as completed:
                deliver().send(None)
            self.assertEqual(completed.exception.value, ["September 23rd, 1991"])
            self.assertEqual((seen, capture.spans), ([b"\x02\x03"], {3:[0,1]}))
            self.assertTrue(factory.call_args.kwargs["smart_format"])
            live._client.listen.v1.connect()
            with self.assertRaises(ValueError):
                live._dob_recovery.connect()

    def test_assessment_grounds_consent_in_the_recording_while_preserving_formatted_transcript(self):
        archive = probe.ROOT / "docs/evidence/live-speech-receipt-final"
        with TemporaryDirectory() as temp:
            out = Path(temp)
            for name in ("audio.flac", "uplink.flac", "browser.json", "transport.json", "meter.json", "speech.json"):
                shutil.copyfile(archive/name, out/name)
            speech = json.loads((archive/"speech.json").read_bytes())
            trace = probe.read_rows(archive/"trace.jsonl")
            audit = next(r["events"] for r in trace if r["kind"] == "bank_audit")
            for row in [*trace, *audit]:
                if row["kind"] in {"caller_transcript", "caller"} and row.get("source_occurrence") == 2:
                    row["text"] = "Yes. I confirm!"
            atomic_lines(out/"trace.jsonl", trace)
            config = json.loads((archive/"admission.json").read_bytes())
            result = probe.assess(out, config)
            self.assertTrue(result["passed"], result.get("failed_check"))
            self.assertEqual(result["live_final_transcripts"][-1]["text"], "Yes. I confirm!")
            self.assertGreater(result["receipt_browser_played_frame"], 0)
            client = json.loads((out/"browser.json").read_bytes())
            original = deepcopy(client)
            last_ack = [event for event in client["events"] if event["type"] == "assistant_played"][-1]
            client["events"].remove(last_ack)
            save(out/"browser.json", client)
            missing_receipt = probe.assess(out, config)
            self.assertEqual((missing_receipt["failed_check"], missing_receipt["verified_receipts"]), ("receipt_browser_delivery_unconfirmed",0))
            save(out/"browser.json", original)
            drift = deepcopy(trace)
            other = probe.fixture()["accounts"]["C001"]
            after = {**other, "available_balance_paise":other["available_balance_paise"] - 1}
            bank = next(r["events"] for r in drift if r["kind"] == "bank_audit")
            for diff in (next(r["changes"] for r in bank if r["kind"] == "state_delta"),
                         next(r["changes"] for r in drift if r["kind"] == "exploratory_db_diff")):
                diff["accounts"] = {"C001":{"before":other, "after":after}}
            atomic_lines(out/"trace.jsonl", drift)
            unexpected = probe.assess(out, config)
            self.assertEqual((unexpected["passed"], unexpected["unintended_writes"], unexpected["failed_check"]),
                             (False,1,"unexpected_complete_database_state"))
            atomic_lines(out/"trace.jsonl", trace)
            for fault in ("missing", "empty_words", "no_samples", "other_occurrence", "one_word_only"):
                changed = deepcopy(speech)
                segments = changed["live_stt_segments"]
                if fault == "missing":
                    segments.pop()
                elif fault == "empty_words":
                    for s in segments:
                        s["words"] = []
                elif fault == "no_samples":
                    del segments[-1]["submitted_samples"]
                elif fault == "other_occurrence":
                    segments[-1].update(words=segments[0]["words"], start=segments[0]["start"], duration=segments[0]["duration"])
                else:
                    segments[0]["words"] = segments[0]["words"][:1]
                save(out/"speech.json", changed)
                missing = probe.assess(out, config, persist=False)
                with self.subTest(fault=fault):
                    self.assertFalse(missing["passed"])
                    self.assertEqual((missing["writes"], missing["verified_receipts"]), (1, 0))
                    self.assertLess(missing["caller_sources_verified"], 2)

    def test_capture_gaps_in_a_live_offer_or_receipt_invalidate_only_the_covered_interval(self):
        import numpy as np
        import soundfile as sf
        archive = probe.ROOT / "docs/evidence/live-speech-receipt-final"
        config = probe.read(archive / "admission.json")
        browser = probe.read(archive / "browser.json")
        stereo, rate = sf.read(archive / "audio.flac", dtype="int16")
        with TemporaryDirectory() as temp:
            out = Path(temp)
            for name in ("uplink.flac", "transport.json", "meter.json", "speech.json", "trace.jsonl"):
                shutil.copyfile(archive / name, out / name)
            for turn in (1, 2):
                start = next(e["frame"] for e in browser["events"] if e["type"] == "assistant_start" and e.get("turn_id") == turn)
                end = next(e["frame"] for e in browser["events"] if e["type"] == "assistant_played" and e.get("turn_id") == turn)
                for lo, hi in ((start+4, start+100), (start-3, start+1), (end-1, end+3), (start-3, start)):
                    measured = np.ones(len(stereo), dtype=bool)
                    measured[lo-browser["first_frame"]:hi-browser["first_frame"]] = False
                    audio = stereo.copy()
                    audio[~measured] = 0
                    sf.write(out / "audio.flac", audio, rate, subtype="PCM_16")
                    save(out / "browser.json", {**browser, "capture_gaps": [{"start_frame": lo, "end_frame": hi}],
                                               "observed_pcm_sha256": sha256(audio[measured].astype("<i2").tobytes()).hexdigest()})
                    with self.subTest(turn=turn, gap=(lo, hi)):
                        result = probe.assess(out, config, persist=False)
                        self.assertEqual(result["passed"], hi == start, result.get("failed_check"))

    def test_reconstruction_exit_and_required_task_success_are_distinct(self):
        recorded = {"batch": probe.BATCH, "passed": False}
        with patch.object(probe, "check_archive", return_value=recorded), patch("builtins.print"):
            self.assertEqual(probe.main(["--check", "recorded"]), 0)
            self.assertEqual(probe.main(["--check", "recorded", "--require-task-pass"]), 1)
            recorded["passed"] = True
            self.assertEqual(probe.main(["--check", "recorded", "--require-task-pass"]), 0)


class Accounting(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "call"
        self.ledger = Ledger(self.root/"results", calibration=True, dg_source_cap=10*USD, openai_cap=10*USD)
        self.opening, self.closing = balance(OPEN, 10), balance(CLOSE, "9.99369289")
        self.reader = Mock()
        self.reader.observe_balance.side_effect = [self.opening, self.closing]
        self.reader.observe_usage.return_value = official()
        self.funding = BrowserFunding(self.root, self.ledger, self.out, self.reader)

    def admit(self):
        self.funding.begin({}, "fixed-plan")
        self.funding.reserve(SESSION, [(TICKET, BOUND)])
        self.assertEqual(reservation(self.ledger)[1:5], ("reserved", BOUND.llm, BOUND.deepgram, 0))
        with provider_lease(self.funding, TICKET):
            pass

    def finish(self):
        trace, meter = model_record()
        atomic_lines(self.out/"trace.jsonl", trace)
        self.funding.audio_estimate(TICKET, meter)
        save(self.out/"ended.json", {"utc":END})

    def test_one_combined_charge_is_exact_and_replays_without_management_or_second_debit(self):
        self.admit()
        self.finish()
        with self.assertRaises(ValueError):
            self.funding.reserve(SESSION, [(TICKET, BOUND)])
        with self.assertRaises(ValueError):
            BrowserFunding(self.root,self.ledger,self.root/"moved",self.reader).begin({}, "attempt-to-repeat")
        self.assertEqual(reservation(self.ledger)[1], "reserved")
        decision = reconcile(self.root,self.ledger,self.out,self.reader)
        self.assertEqual((decision["status"],decision["openai_nusd"],decision["deepgram_nusd"]), ("settled",15600,6_307_110))
        self.assertEqual(reservation(self.ledger)[1:5], ("settled",15600,6_307_110,0))
        self.reader.observe_usage.assert_called_once_with(self.root, OPEN, CLOSE, include_request_meters=True)
        self.assertEqual(reconcile(self.root,self.ledger,self.out,self.reader), decision)
        self.assertEqual(self.reader.observe_balance.call_count, 2)
        self.assertEqual(len(self.ledger.exposure()), 1)

    def test_insufficient_posted_credit_is_proved_unused_before_exposing_live_adapters(self):
        self.reader.observe_balance.side_effect = [balance(OPEN, ".001")]
        self.funding.begin({}, "fixed-plan")
        with self.assertRaisesRegex(ValueError, "Posted Deepgram balance"):
            self.funding.reserve(SESSION, [(TICKET, BOUND)])
        decision = reconcile(self.root,self.ledger,self.out,self.reader)
        self.assertEqual(decision["status"], "unused")
        self.assertEqual(reservation(self.ledger)[1:5], ("settled",0,0,0))
        self.reader.observe_usage.assert_not_called()

    def test_pending_delta_is_held_in_full_and_later_actual_debit_settles_once(self):
        self.reader.observe_balance.side_effect = [self.opening, balance(CLOSE, "9.99999990"), self.closing]
        self.admit()
        self.finish()
        retained = reconcile(self.root,self.ledger,self.out,self.reader)
        self.assertEqual(retained["speech"]["reason"], "posted_debit_too_small_or_pending")
        self.assertEqual(retained["posted_project_delta_nusd"], 100)
        self.assertEqual(reservation(self.ledger)[1:5], ("reserved",BOUND.llm,BOUND.deepgram,0))
        self.assertEqual(reconcile(self.root,self.ledger,self.out,self.reader)["deepgram_nusd"], 6_307_110)
        self.assertEqual(len(list(self.out.glob("*-closing.json"))), 2)

    def test_unrelated_socket_remains_unattributed_on_later_recheck(self):
        self.admit()
        self.finish()
        self.reader.observe_balance.side_effect = None
        self.reader.observe_balance.return_value = self.closing
        bad = official()
        bad["request_meters"][0]["fingerprint"] = "f"*64
        self.reader.observe_usage.return_value = bad
        self.assertEqual(reconcile(self.root,self.ledger,self.out,self.reader)["speech"]["reason"], "unattributed_project_activity")
        self.reader.observe_usage.return_value = official()
        self.assertEqual(reconcile(self.root,self.ledger,self.out,self.reader)["reason"], "attribution_conflict")
        self.assertEqual(self.reader.observe_balance.call_count, 2)
        self.assertEqual(reservation(self.ledger)[1:5], ("reserved",BOUND.llm,BOUND.deepgram,0))

    def test_missing_model_receipt_and_missing_usage_preserve_full_hold(self):
        self.admit()
        self.finish()
        self.reader.observe_balance.side_effect = None
        self.reader.observe_balance.return_value = self.closing
        trace = [json.loads(line) for line in (self.out/"trace.jsonl").read_bytes().splitlines()]
        trace[0]["events"][0]["request_id"] = None
        atomic_lines(self.out/"trace.jsonl", trace)
        self.assertIsNone(reconcile(self.root,self.ledger,self.out,self.reader)["openai_receipt_nusd"])
        self.reader.observe_usage.side_effect = billing.BillingError("unavailable")
        self.assertEqual(reconcile(self.root,self.ledger,self.out,self.reader)["reason"], "management_or_meter_unavailable")
        self.assertEqual(reservation(self.ledger)[1:5], ("reserved",BOUND.llm,BOUND.deepgram,0))

    def test_outside_bound_reports_the_whole_observed_debit_without_settling_it(self):
        s = speech_charge(self.opening, balance(CLOSE, "9.85"), official(), submissions(), END)
        self.assertEqual((s["status"],s["posted_project_delta_nusd"]), ("retained",150_000_000))
        self.assertGreater(s["posted_project_delta_nusd"], BOUND.deepgram)

    def test_later_balance_increase_cannot_erase_an_earlier_larger_posted_debit(self):
        self.reader.observe_balance.side_effect = [self.opening, balance(CLOSE, "9.90"), self.closing]
        self.reader.observe_usage.side_effect = [billing.BillingError("unavailable"), official()]
        self.admit()
        self.finish()
        self.assertEqual(reconcile(self.root,self.ledger,self.out,self.reader)["largest_observed_project_debit_nusd"], 100_000_000)
        result = reconcile(self.root,self.ledger,self.out,self.reader)
        self.assertEqual(result["reason"], "attribution_conflict")
        self.assertEqual(result["largest_observed_project_debit_nusd"], 100_000_000)
        self.assertEqual(reservation(self.ledger)[1:5], ("reserved",BOUND.llm,BOUND.deepgram,0))

    def test_missing_samples_mismatched_endpoint_or_evidence_range_cannot_release_liability(self):
        for mutation in ("missing_id", "samples", "characters", "duration", "different_project", "meter_pending", "end_time"):
            with self.subTest(mutation=mutation):
                u, m = official(), submissions()
                if mutation == "missing_id": m["request_meters"]["stt"][0]["fingerprint"] = None
                if mutation == "samples": m["request_meters"]["stt"][0]["samples"] = 0
                if mutation == "characters": m["request_meters"]["tts"][0]["characters"] += 1
                if mutation == "duration": next(r for r in u["request_meters"] if r["endpoint"] == "listen")["processed_seconds"] = "42"
                if mutation == "different_project": u["project_fingerprint"] = "unrelated"
                if mutation == "meter_pending": u["status"] = "pending"
                if mutation == "end_time": u["end_utc"] = END
                self.assertEqual(speech_charge(self.opening,self.closing,u,m,END)["status"], "retained")

    def test_zero_calls_needs_complete_model_meter_and_final_trace(self):
        trace, meter = model_record()
        self.assertEqual(model_cost(trace, meter), 15600)
        trace[0]["events"] = []
        self.assertIsNone(model_cost(trace, meter))
        meter.update(llm_nusd=0, model_usage={"input_tokens":0,"output_tokens":0,"complete":True})
        trace[1].update(meter)
        self.assertEqual(model_cost(trace,meter),0)
        self.assertIsNone(model_cost([],meter))


if __name__ == "__main__":
    unittest.main()
