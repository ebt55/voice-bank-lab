"""Exercise the new one-use assignments using a temporary ledger and fake providers."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from runner.budget import Bound, Ledger, USD, atomic_lines
from tests.test_live_receipt_probe import CLOSE, END, OPEN, SESSION, TICKET, balance, model_record, official
from tools import live_receipt_funding as funding


ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path("docs/evidence/voice-workflow-qa")
ROUND2 = Path("docs/evidence/voice-latency-round2")
LUNA_ARCHIVE = Path("docs/evidence/voice-luna-responses")
LUNA_REPAIR_ARCHIVE = Path("docs/evidence/voice-luna-repair")
COMPARISON_BOUND = Bound(27_950_000, 92_500_000)
LUNA_BOUND = Bound(13_100_000, 92_500_000)


class LatencyFunding(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "runtime.py"
        self.source.write_bytes(b"# Fake checkout\n")
        self.ledger = Ledger(self.root / "results", calibration=True, dg_source_cap=10 * USD, openai_cap=10 * USD)
        self.baseline_rows = {}
        originals = {case: f"public-consent-repair-{case}" for case in funding.LATENCY_CASES}
        self.copy_settled_cohort(BASELINE, originals, funding.BOUND)
        self.reader = Mock()
        self.reader.observe_balance.side_effect = [balance(OPEN, 10), balance(CLOSE, "9.99369289")]
        self.reader.observe_usage.return_value = official()

    def copy_settled_cohort(self, archive, batches, bound):
        for case, batch in batches.items():
            folder = self.root / archive / case
            shutil.copytree(ROOT / archive / case, folder)
            bill = funding.read(folder / "settlement.json")
            self.ledger.reserve(batch, [(bill["ticket"], bound)])
            self.ledger.settle(bill["ticket"], Bound(bill["openai_nusd"], bill["deepgram_nusd"]))
            self.baseline_rows[batch] = funding.reservation(self.ledger, batch=batch)

    def config(self, case="emi-1", profile="comparison-none"):
        config, baseline, _ = funding.latency_baseline(self.root, case)
        config.pop("plan_sha256")
        config.update(funding.latency_profile(profile), baseline=baseline, batch=funding.LATENCY_CASES[case],
                      source_commit="fixed-test-commit", source_sha256={self.source.name: sha256(self.source.read_bytes()).hexdigest()},
                      next_build="test-build", compiled_call_chunks={"page-test.js": "fixture"})
        return config

    def browser(self, config):
        batch = config["batch"]
        return funding.BrowserFunding(self.root, self.ledger, self.root / "results/local" / batch, self.reader, batch=batch)

    def begin(self, browser, config):
        browser.begin(config, funding.plan_sha256(config))
        _, _, clips = funding.latency_baseline(self.root, funding.RERUN_BATCH_CASES[browser.batch],
                                               responses=browser.batch in funding.RESPONSES_BATCHES)
        (browser.out / "caller").mkdir()
        for key, (audio, _) in clips.items():
            (browser.out / "caller" / (key + ".wav")).write_bytes(audio)

    def receipt(self, config):
        trace, meter = model_record()
        model, effort = config["model_id"], config["reasoning_effort"]
        trace[0]["events"][0].update(model_id=model, requested_model_id=model, reasoning_effort=effort)
        ri, ro = config["nUSD_per_token"]
        meter["llm_nusd"] = 216 * ri + 12 * ro
        trace[1].update(deepcopy(meter))
        session = {"kind": "session_started", "session_id": SESSION.removeprefix("interactive-voice-"),
                   "model_id": model, "reasoning_effort": effort}
        if config["batch"] in funding.RESPONSES_BATCHES:
            session["provider_api"] = "responses"
            trace[0]["events"][0].update(provider_api="responses", response_id="resp_offline", cached_input_tokens=0, cache_write_tokens=0)
        return [session, {"kind": "budget_reserved", "ticket": TICKET}, *trace], meter

    def finish(self, browser, trace, meter):
        atomic_lines(browser.out / "trace.jsonl", trace)
        browser.audio_estimate(TICKET, meter)
        funding.save(browser.out / "ended.json", {"utc": END})

    def close(self, browser):
        return funding.reconcile(self.root, self.ledger, browser.out, self.reader, batch=browser.batch)

    def test_snapshot_tariffs_and_mixed_or_incomplete_receipts(self):
        for profile, expected in (("nano-minimal", 15_600), ("comparison-none", 58_200), ("luna-none", 27_600)):
            config = self.config(profile=profile)
            trace, meter = self.receipt(config)
            self.assertEqual(funding.model_cost(trace, meter, config=config), expected)
            for changed in ("requested_model_id", "model_id", "reasoning_effort", "completed", "request_id"):
                with self.subTest(profile=profile, changed=changed):
                    mixed_trace, mixed_meter = deepcopy((trace, meter))
                    receipts = mixed_trace[2]["events"]
                    second = deepcopy(receipts[0])
                    second["request_id"] = "another-request"
                    second[changed] = receipts[0]["request_id"] if changed == "request_id" else "mismatch"
                    receipts.append(second)
                    for count in ("input_tokens", "output_tokens"):
                        mixed_meter["model_usage"][count] *= 2
                    mixed_meter["llm_nusd"] *= 2
                    mixed_trace[3].update(deepcopy(mixed_meter))
                    self.assertIsNone(funding.model_cost(mixed_trace, mixed_meter, config=config))
            trace[0]["reasoning_effort"] = "wrong-effort"
            self.assertIsNone(funding.model_cost(trace, meter, config=config))

    def test_requires_order_and_exact_archived_audio_before_any_provider(self):
        config = self.config(case="emi-2")
        browser = self.browser(config)
        with self.assertRaisesRegex(ValueError, "first assignment"):
            self.begin(browser, config)
        config = self.config()
        browser = self.browser(config)
        with self.assertRaisesRegex(ValueError, "fixed model, reasoning effort, rates or caps"):
            self.begin(browser, {**config, "nUSD_per_token": [50, 400]})
        self.begin(browser, config)
        (browser.out / "caller/yes.wav").write_bytes(b"altered stimulus")
        with self.assertRaisesRegex(ValueError, "WAV differs"):
            browser.reserve(SESSION, [(TICKET, COMPARISON_BOUND)])
        self.assertIsNone(funding.reservation(self.ledger, batch=browser.batch))
        self.reader.observe_balance.assert_not_called()

    def test_unmatched_model_retains_the_whole_correct_tariff_and_prevents_next_call(self):
        config = self.config()
        browser = self.browser(config)
        self.begin(browser, config)
        with self.assertRaisesRegex(ValueError, "caps"):
            browser.reserve(SESSION, [(TICKET, funding.BOUND)])
        browser.reserve(SESSION, [(TICKET, COMPARISON_BOUND)])
        trace, meter = self.receipt(config)
        trace[2]["events"][0]["reasoning_effort"] = "low"
        self.finish(browser, trace, meter)
        held = self.close(browser)
        self.assertEqual((held["status"], held["openai_held_nusd"], held["deepgram_held_nusd"]),
                         ("retained", COMPARISON_BOUND.llm, COMPARISON_BOUND.deepgram))
        self.assertIsNone(held["openai_receipt_nusd"])
        self.assertEqual(funding.verify_archive_settlement(browser.out, browser.batch)["status"], "retained")
        later = self.config(case="emi-2")
        with self.assertRaisesRegex(ValueError, "Settle the earlier workflow"):
            self.begin(self.browser(later), later)

    def test_paid_ticket_reconciles_once_after_crash_and_pins_the_same_profile(self):
        config = self.config()
        browser = self.browser(config)
        self.begin(browser, config)
        browser.reserve(SESSION, [(TICKET, COMPARISON_BOUND)])
        self.finish(browser, *self.receipt(config))
        with patch.object(self.ledger, "settle", side_effect=OSError), self.assertRaises(OSError):
            self.close(browser)
        self.assertEqual(funding.reservation(self.ledger, batch=browser.batch)[1], "reserved")
        decision = self.close(browser)
        self.assertEqual((decision["status"], decision["openai_nusd"], decision["deepgram_nusd"]),
                         ("settled", 58_200, 6_307_110))
        self.assertEqual(funding.verify_archive_settlement(browser.out, browser.batch), decision)
        self.assertEqual(self.close(browser), decision)
        self.reader.observe_usage.assert_called_once()
        self.assertEqual(self.reader.observe_balance.call_count, 2)
        with self.assertRaisesRegex(ValueError, "already been used"):
            self.begin(self.browser(config), config)
        other = self.config(case="emi-2", profile="nano-minimal")
        with self.assertRaisesRegex(ValueError, "different profile"):
            self.begin(self.browser(other), other)
        later = self.config(case="emi-2")
        self.begin(self.browser(later), later)
        self.assertEqual({b: funding.reservation(self.ledger, batch=b) for b in self.baseline_rows}, self.baseline_rows)

    def test_luna_receipts_require_a_single_api_independent_response_ids_and_uncached_usage(self):
        config = self.config(profile="luna-none")
        config.update(funding.luna_responses_profile(), batch=funding.LUNA_RESPONSES_CASES["emi-1"])
        trace, meter = self.receipt(config)
        self.assertEqual(funding.model_cost(trace, meter, config=config), 27_600)
        for key, wrong in (("provider_api", "chat_completions"), ("response_id", None), ("cached_input_tokens", 1),
                           ("cache_write_tokens", 1), ("completed", False), ("model_id", "gpt-5.4-nano-2026-03-17")):
            with self.subTest(key=key):
                changed = deepcopy(trace)
                changed[2]["events"][0][key] = wrong
                self.assertIsNone(funding.model_cost(changed, meter, config=config))
        trace[0]["provider_api"] = "chat_completions"
        self.assertIsNone(funding.model_cost(trace, meter, config=config))
        trace[0]["provider_api"] = "responses"
        for key, value in (("provider_api", "chat_completions"), ("store", True), ("prompt_cache_options", {"mode": "automatic"})):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "fixed model"):
                funding.model_cost(trace, meter, config={**config, key: value})
        trace[2]["events"].append({**trace[2]["events"][0], "request_id": "another-http-id"})
        for count in ("input_tokens", "output_tokens"):
            meter["model_usage"][count] *= 2
        meter["llm_nusd"] *= 2
        trace[3].update(deepcopy(meter))
        self.assertIsNone(funding.model_cost(trace, meter, config=config))

    def test_luna_settles_under_its_own_pin_and_leaves_both_earlier_cohorts_intact(self):
        self.copy_settled_cohort(ROUND2, funding.LATENCY_CASES, COMPARISON_BOUND)
        old_pin = {"predecessor": "already used"}
        funding.save(self.root / funding.LATENCY_PIN, old_pin)
        config = self.config(profile="luna-none")
        original = config["baseline"]
        prior, proof, _ = funding.latency_baseline(self.root, "emi-1", responses=True)
        self.assertEqual(proof["plan_sha256"], prior["plan_sha256"])
        config.update(funding.luna_responses_profile(), batch=funding.LUNA_RESPONSES_CASES["emi-1"], baseline=proof)
        browser = self.browser(config)
        with self.assertRaisesRegex(ValueError, "original caller or call protocol"):
            self.begin(browser, {**config, "baseline": original})
        self.begin(browser, config)
        browser.reserve(SESSION, [(TICKET, LUNA_BOUND)])
        self.finish(browser, *self.receipt(config))
        bill = self.close(browser)
        self.assertEqual((bill["status"], bill["openai_nusd"], bill["deepgram_nusd"]), ("settled", 27_600, 6_307_110))
        self.assertEqual(funding.verify_archive_settlement(browser.out, browser.batch), bill)
        self.assertEqual(funding.read(self.root / funding.LATENCY_PIN), old_pin)
        self.assertEqual(funding.read(self.root / funding.LUNA_RESPONSES_PIN), funding.latency_round_binding(config))
        self.assertEqual({b: funding.reservation(self.ledger, batch=b) for b in self.baseline_rows}, self.baseline_rows)

    def test_luna_repair_requires_the_immediate_archived_failure_and_uses_a_new_ticket(self):
        self.copy_settled_cohort(ROUND2, funding.LATENCY_CASES, COMPARISON_BOUND)
        self.copy_settled_cohort(LUNA_ARCHIVE, funding.LUNA_RESPONSES_CASES, LUNA_BOUND)
        old_pin = {"predecessor": "original Luna cohort"}
        funding.save(self.root / funding.LUNA_RESPONSES_PIN, old_pin)
        config = self.config(profile="luna-none")
        _, proof, _ = funding.latency_baseline(self.root, "emi-1", responses=True)
        predecessor = funding.luna_predecessor(self.root, "emi-1")
        self.assertEqual((predecessor["acquisition_passed"], predecessor["writes"]), (False, 0))
        config.update(funding.luna_responses_profile(), batch=funding.LUNA_REPAIR_CASES["emi-1"], baseline=proof,
                      predecessor=predecessor)
        browser = self.browser(config)
        with self.assertRaisesRegex(ValueError, "bind the immediate"):
            self.begin(browser, {**config, "predecessor": {**predecessor, "result_sha256": "f" * 64}})
        trace_path = self.root / LUNA_ARCHIVE / "emi-1/trace.jsonl"
        preserved_trace = trace_path.read_bytes()
        trace_path.write_bytes(preserved_trace + b"\n")
        with self.assertRaisesRegex(ValueError, "predecessor trace or acquisition evidence changed"):
            self.begin(browser, config)
        trace_path.write_bytes(preserved_trace)
        self.begin(browser, config)
        browser.reserve(SESSION, [(TICKET, LUNA_BOUND)])
        self.finish(browser, *self.receipt(config))
        bill = self.close(browser)
        self.assertEqual((bill["status"], bill["openai_nusd"], bill["deepgram_nusd"]), ("settled", 27_600, 6_307_110))
        self.assertEqual(funding.verify_archive_settlement(browser.out, browser.batch), bill)
        with self.assertRaisesRegex(ValueError, "already been used"):
            self.begin(self.browser(config), config)
        self.assertEqual(funding.read(self.root / funding.LUNA_RESPONSES_PIN), old_pin)
        self.assertEqual(funding.read(self.root / funding.LUNA_REPAIR_PIN), funding.latency_round_binding(config))
        self.assertEqual({b: funding.reservation(self.ledger, batch=b) for b in self.baseline_rows}, self.baseline_rows)

    def test_card_check_binds_the_one_write_repair_and_has_only_one_new_ticket(self):
        case = "cards-otp"
        self.copy_settled_cohort(ROUND2, funding.LATENCY_CASES, COMPARISON_BOUND)
        self.copy_settled_cohort(LUNA_ARCHIVE, {case: funding.LUNA_RESPONSES_CASES[case]}, LUNA_BOUND)
        self.copy_settled_cohort(LUNA_REPAIR_ARCHIVE, {case: funding.LUNA_REPAIR_CASES[case]}, LUNA_BOUND)
        old_pin = {"predecessor": "previous four-call repair"}
        funding.save(self.root / funding.LUNA_REPAIR_PIN, old_pin)
        previous = funding.luna_predecessor(self.root, case, repaired=True)
        self.assertEqual((previous["acquisition_passed"], previous["writes"]), (False, 1))
        self.assertEqual(list(funding.LUNA_CARD_CHECK_CASES), [case])
        config = self.config(case=case, profile="luna-none")
        _, proof, _ = funding.latency_baseline(self.root, case, responses=True)
        config.update(funding.luna_responses_profile(), batch=funding.LUNA_CARD_CHECK, baseline=proof, predecessor=previous)
        browser = self.browser(config)
        with self.assertRaisesRegex(ValueError, "bind the immediate archived repair"):
            self.begin(browser, {**config, "predecessor": funding.luna_predecessor(self.root, case)})
        self.begin(browser, config)
        browser.reserve(SESSION, [(TICKET, LUNA_BOUND)])
        self.finish(browser, *self.receipt(config))
        bill = self.close(browser)
        self.assertEqual(funding.verify_archive_settlement(browser.out, browser.batch), bill)
        self.assertEqual((bill["status"], bill["openai_nusd"], bill["deepgram_nusd"]), ("settled", 27_600, 6_307_110))
        with self.assertRaisesRegex(ValueError, "already been used"):
            self.begin(self.browser(config), config)
        self.assertEqual(funding.read(self.root / funding.LUNA_REPAIR_PIN), old_pin)
        self.assertEqual(funding.read(self.root / funding.LUNA_CARD_PIN), funding.latency_round_binding(config))
        self.assertEqual({b: funding.reservation(self.ledger, batch=b) for b in self.baseline_rows}, self.baseline_rows)
