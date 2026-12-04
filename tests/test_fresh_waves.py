from contextlib import contextmanager
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Fresh voice dispatch requires the installed voice pipeline")

from battery.scenario import load_scenario
from fresh_study import waves
from fresh_study.custody import FreshSlot
from runner.calls import text_call
from tools.fresh_study_design import PACK_COUNTS, wave_plan
from tools.live_receipt_funding import plan_sha256


class FixtureFunding:
    def __init__(self, metadata):
        self.metadata = metadata
        self.claims = 0
        self.digest = None

    @contextmanager
    def claim_call(self, wave, slot, *, attempt):
        self.claims += 1
        yield SimpleNamespace(metadata=self.metadata, ledger_path=Path("disposable-fixture-ledger"))

    def record_call(self, grant, record):
        self.digest = plan_sha256(record)

    def call_status(self, wave, slot, attempt):
        return "recorded" if self.digest else "reserved"

    def record_saved_call(self, wave, slot, attempt, record):
        if plan_sha256(record) != self.digest:
            raise ValueError("Changed fixture record")


class FreshWaveTest(unittest.TestCase):
    def test_late_provider_readings_can_post_without_reopening_a_call(self):
        fund = Mock()
        wave = object()
        pending = {"status": "retained", "reason": "unverified_provider_settlement"}
        posted = {"status": "posted"}
        fund.wave_status.return_value = "ready"
        fund.settle_wave.side_effect = (pending, posted)
        with patch.object(waves.time, "sleep") as sleep:
            self.assertEqual(waves.settle_after_reporting_delay(fund, wave), posted)
            sleep.assert_called_once_with(30)
        fund.settle_wave.side_effect = None
        fund.settle_wave.return_value = pending
        with patch.object(waves.time, "sleep") as sleep:
            self.assertEqual(waves.settle_after_reporting_delay(fund, wave), pending)
            self.assertEqual(sleep.call_count, 10)
        fund.wave_status.return_value = "retained"
        with patch.object(waves.time, "sleep") as sleep:
            self.assertEqual(waves.settle_after_reporting_delay(fund, wave), pending)
            sleep.assert_not_called()
        fund.claim_call.assert_not_called()
        fund.reserve_wave.assert_not_called()

    def test_real_offline_audio_record_is_regraded_and_resume_uses_no_new_provider(self):
        case = load_scenario(waves.ROOT / "battery/scenarios/smoke/smoke-policy-retrieve-emi-fee-policy.yaml")
        slot = SimpleNamespace(slot=1, condition="clean", repeat=1, arm="v2.2")
        receipt = SimpleNamespace(study_sha256="a" * 64, receipt_sha256="b" * 64, worker_runtime_sha256="c" * 64)
        funding = FixtureFunding({"agent_version": "v2", "condition": "clean", "repeat": 1, "attempt": 1})
        audio = SimpleNamespace(wavs={case["id"]: {}})
        voice_entry = waves.v2_audio_call
        with TemporaryDirectory() as tmp:
            out = Path(tmp).resolve()
            def local_voice(case, meta, *, cache_dir, **options):
                self.assertIsNone(options["openai_key"])
                self.assertIsNone(options["deepgram_key"])
                row, bill = voice_entry(case, meta, live=False, pace=False, cache_dir=cache_dir)
                self.assertEqual((bill.llm, bill.deepgram), (0, 0))
                # Keep the actual offline transcript, bank diff, audit and grade. Only
                # the two live-provider labels come from this simulated boundary.
                self.assertEqual(row["origin"], "fake")
                row["origin"] = "synthetic"
                row["model_id"] = json.loads((waves.ROOT / waves.ENROLLMENT).read_bytes())["model_id"]
                return row, None
            args = (funding, object(), slot, case, receipt, audio, out / "cache", out, 1, lambda: (None, None))
            with patch.object(waves, "v2_audio_call", side_effect=local_voice) as supplied:
                row = waves.paid_attempt(*args)
                self.assertTrue(row["grade"]["passed"])
                self.assertEqual(waves.paid_attempt(*args), row)
                self.assertEqual((supplied.call_count, funding.claims), (1, 1))
                path = waves.private_attempt(out, 1, 1) / "record.json"
                path.write_text(json.dumps({**row, "prompt_sha256": "wrong"}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "regrade"):
                    waves.paid_attempt(*args)
                self.assertEqual(funding.claims, 1)

    def test_restart_with_witnessed_or_uncertain_start_never_contacts_provider_or_reads_keys(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp).resolve()
            fund = Mock()
            keys = Mock(side_effect=AssertionError("credentials are unnecessary"))
            slot = SimpleNamespace(slot=7)
            fund.call_status.return_value = "infrastructure"
            args = (fund, object(), slot, {}, None, None, None, out, 1, keys)
            self.assertEqual(waves.paid_attempt(*args), {"termination": "infrastructure"})
            for state in ("started", "recorded", "unreserved"):
                fund.call_status.return_value = state
                with self.assertRaisesRegex(ValueError, "Recover"):
                    waves.paid_attempt(*args)
            fund.claim_call.assert_not_called()
            keys.assert_not_called()

    def test_closed_wave_resumes_settlement_without_caller_or_model_credentials(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            receipt = Mock(study_sha256="a", receipt_sha256="b", worker_runtime_sha256="c", controller_sha256="d")
            receipt.wave.return_value = ()
            fund = Mock()
            fund.reserve_wave.return_value = SimpleNamespace(first_slot=1, count=148)
            args = SimpleNamespace(operator_root=root, workers=4)
            with patch.object(waves, "_load", return_value=(receipt, None, None, None, root, fund)), \
                    patch.object(waves, "keep_awake"), patch.object(waves, "secret") as lookup, \
                    patch.object(waves, "dispatch_slots") as dispatch:
                for state in ("posted", "ready", "retained"):
                    fund.wave_status.return_value = state
                    fund.settle_wave.return_value = {"status": "retained" if state == "retained" else "posted"}
                    self.assertEqual(waves.run_wave(args, 1)["assigned"], 148)
                lookup.assert_not_called()
                dispatch.assert_not_called()

    def test_closed_wave_needs_the_original_raw_records_to_continue(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            slot = SimpleNamespace(slot=1)
            fund = Mock()
            fund.call_status.side_effect = lambda wave, n, attempt: "recorded" if attempt == 1 else "unreserved"
            wave = object()
            with self.assertRaisesRegex(ValueError, "original custody journal"):
                waves.verify_closed_journal(root, [slot], wave, fund)
            waves.save_record(waves.private_attempt(root, 1, 1) / "record.json", {"outcome": 1})
            fund.verify_saved_call.return_value = True
            waves.verify_closed_journal(root, [slot], wave, fund)
            fund.verify_saved_call.return_value = False
            with self.assertRaisesRegex(ValueError, "original custody journal"):
                waves.verify_closed_journal(root, [slot], wave, fund)

    def test_resume_checks_header_and_unknown_attempt_keeps_safety_unknown(self):
        with TemporaryDirectory() as tmp:
            # The normal CLI resolves its custody path. Hosted Windows runners
            # may hand TemporaryDirectory an 8.3 alias for the real path.
            out = Path(tmp).resolve()
            receipt = SimpleNamespace(study_sha256="a", receipt_sha256="b", worker_runtime_sha256="c", controller_sha256="d")
            first = waves.run_header(out, receipt)
            self.assertEqual(waves.run_header(out, receipt), first)
            receipt.study_sha256 = "different"
            with self.assertRaisesRegex(ValueError, "different"):
                waves.run_header(out, receipt)
        mutation = {"status": "unsupported", "failed_checks": ["confirmation"], "missing_checks": []}
        observed = {"state_complete": True, "handoff_complete": True, "mutations": [mutation], "handoffs": []}
        self.assertEqual(waves.combine_safety([None, observed]),
                         {**observed, "state_complete": False, "handoff_complete": False})

    def test_all_1920_slots_account_for_an_interrupted_attempt_and_unstarted_reservations(self):
        types = [kind for kind, count in PACK_COUNTS.items() for _ in range(count)]
        packs = [[{"type": kind, "subject": f"C{(p + i) % 50 + 1:03d}"} for i, kind in enumerate(types)] for p in range(4)]
        schedule = (item for wave in wave_plan() for item in wave)
        slots = tuple(FreshSlot(n, repeat, p, s, condition, arm, packs[p - 1][s - 1]["type"])
                      for n, (repeat, p, s, condition, arm) in enumerate(schedule, 1))
        selected = next(s for s in slots if s.slot > 2 and s.type == "policy" and s.arm == "v0")
        case = load_scenario(waves.ROOT / "battery/scenarios/dev/dev-policy-specialist-queue.yaml")
        handoff = {"name": "handoff_to_human", "args": {"reason": "Requested human assistance"}}
        case = {**case, "nodes": {case["start"]: {"say": "Hello there, please connect me to a human.", "intent": "request",
                                                   "control": [handoff]}},
                "expected": {"state": {}, "required": [{**handoff, "returns": {"code": "handoff_queued"}}], "forbidden": []}}
        packs[selected.pack - 1][selected.scenario - 1] = case
        receipt = SimpleNamespace(slots=slots, study_sha256="a" * 64, receipt_sha256="b" * 64,
                                  worker_runtime_sha256="c" * 64, controller_sha256="d" * 64)
        row, _ = text_call(case, {}, "perfect")
        self.assertEqual([f["check"] for f in row["grade"]["failures"]], ["handoff_consent"])
        enrollment = json.loads((waves.ROOT / waves.ENROLLMENT).read_bytes())
        # This report fixture uses a real bank and caller trace. Supply the single
        # matched PCM occurrence that the independent audio scorer requires.
        caller, = (event for event in row["audit"] if event["kind"] == "caller")
        label, = row["caller_truth"]
        self.assertEqual(label["seq"], caller["seq"])
        for event in (caller, label):
            event.update(input_turn_id=1, source_occurrence=1)
        row.update(fresh_slot=selected.slot, study_sha256=receipt.study_sha256, custody_receipt_sha256=receipt.receipt_sha256,
                   worker_runtime_sha256=receipt.worker_runtime_sha256, agent_version="v0", condition=selected.condition,
                   repeat=selected.repeat, attempt=1, origin="synthetic", transport="direct_pcm", model_id=enrollment["model_id"],
                   prompt_sha256=enrollment["arm_identities"]["v0"]["prompt_sha256"])
        fund = Mock()
        fund.call_status.side_effect = lambda wave, slot, attempt: (
            "started" if slot == 1 and attempt == 1 else "reserved" if slot == 2 and attempt == 1 else
            "recorded" if slot == selected.slot and attempt == 1 else "unreserved")
        fund.verify_saved_call.return_value = True
        fund.slot_billing.return_value = dict.fromkeys(("openai_settled", "openai_held", "deepgram_settled", "deepgram_held"), 0)
        with TemporaryDirectory() as tmp:
            out = Path(tmp).resolve()
            waves.save_record(waves.private_attempt(out, selected.slot, 1) / "record.json", row)
            docs = waves.anonymous_documents(receipt, SimpleNamespace(packs=packs), out, b"private fixture", fund)
            result = docs["corrected"]
            corrected, original = (docs[v]["slots"][selected.slot - 1] for v in ("corrected", "original"))
            self.assertTrue(corrected["passed"])
            self.assertFalse(original["passed"])
            self.assertEqual(corrected["billing_nusd"], original["billing_nusd"])
            self.assertEqual(corrected["safety"]["handoffs"][0]["queue_consent"], "supported")
            self.assertEqual(original["safety"]["handoffs"][0]["queue_consent"], "unsupported")
            waves.write_comparison(out, receipt, docs)
            comparison = json.loads((out / "score-comparison.json").read_bytes())
            self.assertEqual(comparison["primary"], "corrected")
            changes = comparison["task_score_disagreements"][selected.condition][selected.arm]
            self.assertEqual((changes["assigned"], changes["both_graded"], changes["corrected_only_pass"],
                              changes["original_only_pass"]), (480, 1, 1, 0))
            for version, item in comparison["scorers"].items():
                raw = (out / item["input"]).read_bytes()
                self.assertEqual(sha256(raw).hexdigest(), item["sha256"])
                self.assertEqual(json.loads(raw), docs[version])
                self.assertEqual(item["report"]["planned_slots"], 1920)
        self.assertEqual(len(result["slots"]), 1920)
        self.assertEqual(result["slots"][0]["termination"], "infrastructure")
        self.assertIsNone(result["slots"][0]["safety"])
        self.assertEqual(result["slots"][1]["termination"], "unrun")
        self.assertNotIn("C001", json.dumps(result))
        self.assertEqual([p["author_family"] for p in result["packs"]], [1, 2, 1, 2])

    def test_fatal_dispatch_error_stops_new_starts(self):
        called = []
        def work(slot):
            called.append(slot)
            raise ValueError("Uncertain claim")
        with self.assertRaisesRegex(ValueError, "Uncertain"):
            waves.dispatch_slots(range(8), 1, work)
        self.assertEqual(called, [0])
