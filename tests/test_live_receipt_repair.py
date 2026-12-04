"""Exercise the fixed successor assignment and replay the public original without providers or credentials."""

from contextlib import ExitStack
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from runner.budget import Bound, Ledger, USD
from tools import live_receipt_funding as fund


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/evidence/live-speech-receipt"
SECOND_TICKET = "voice-" + "f" * 32
SECOND_SESSION = "interactive-voice-" + "e" * 32


def signature(config):
    return sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def directory_hashes(path):
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in path.iterdir() if p.is_file()}


def install_qualified_sources(root, names, signed_sources):
    """Populate a scratch checkout with the admitted Git blobs, including in an offline shallow clone."""
    fixture = ROOT / "tests/fixtures/voice-receipt-sources-a798fc0.zip"
    with ZipFile(fixture) as archive:
        if archive.comment != b"a798fc052161d451e7c7b260cbd5025b17a12677":
            raise ValueError("Wrong historical receipt-source archive revision")
        for name in names:
            source = archive.read(name)
            if sha256(source).hexdigest() != signed_sources[name]:
                raise ValueError(f"Archived source differs from its signed admission: {name}")
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source)


class SuccessorAdmission(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        local = self.root / "results/local"
        self.original = local / fund.BATCH
        self.repair = local / fund.REPAIR_BATCH
        shutil.copytree(ARCHIVE, self.original)
        self.ledger = Ledger(self.root / "results", calibration=True, dg_source_cap=10*USD, openai_cap=10*USD)
        self.reader = Mock()
        self.reader.observe_balance.return_value = fund.read(ARCHIVE / "opening.json")
        self.funding = fund.BrowserFunding(self.root, self.ledger, self.repair, self.reader, batch=fund.REPAIR_BATCH)
        self.config = fund.checked_admission(ROOT / "docs/evidence/live-speech-receipt-after", fund.REPAIR_BATCH)
        self.config.pop("plan_sha256")
        install_qualified_sources(self.root, fund.REPAIRED_SOURCE_SHA256, self.config["source_sha256"])
        self.predecessor = fund.repair_predecessor(self.original, self.config["source_sha256"])
        self.assertEqual(self.config["predecessor"], self.predecessor)
        self.bill = fund.read(self.original / "settlement.json")

    def settle_original(self):
        self.ledger.reserve(fund.BATCH, [(self.bill["ticket"], fund.BOUND)])
        self.ledger.settle(self.bill["ticket"], Bound(llm=self.bill["openai_nusd"], deepgram=self.bill["deepgram_nusd"]))

    def test_missing_pending_or_another_original_charge_never_opens_a_repair_admission(self):
        def denied():
            with self.assertRaisesRegex(ValueError, "original combined charge"):
                self.funding.begin(self.config, signature(self.config))
            self.assertFalse((self.repair / "admission.json").exists())
            self.assertIsNone(fund.reservation(self.ledger, batch=fund.REPAIR_BATCH))
        denied()
        self.ledger.reserve(fund.BATCH, [(self.bill["ticket"], fund.BOUND)])
        denied()
        self.ledger.settle(self.bill["ticket"], Bound(llm=self.bill["openai_nusd"], deepgram=self.bill["deepgram_nusd"] - 1))
        denied()

    def test_only_changed_production_source_and_the_documented_failure_qualify(self):
        source = fund.read(self.original / "admission.json")["source_sha256"]
        source["web/check_live_receipt.py"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "source binding must match"):
            fund.repair_predecessor(self.original, source)
        self.settle_original()
        unchanged = directory_hashes(self.original)
        (self.root / next(iter(fund.REPAIRED_SOURCE_SHA256))).write_text("changed_after_dry_plan = True\n")
        with self.assertRaisesRegex(ValueError, "installed source differs"):
            self.funding.begin(self.config, signature(self.config))
        self.assertEqual(directory_hashes(self.original), unchanged)
        result = fund.read(self.original / "result.json")
        fund.save(self.original / "result.json", {**result, "passed": True})
        with self.assertRaisesRegex(ValueError, "documented original"):
            fund.repair_predecessor(self.original, self.config["source_sha256"])

    def test_new_budget_is_single_use_and_reconcile_updates_only_its_own_ticket(self):
        self.settle_original()
        unchanged = directory_hashes(self.original)
        self.funding.begin(self.config, signature(self.config))
        self.funding.reserve(SECOND_SESSION, [(SECOND_TICKET, fund.BOUND)])
        self.assertEqual(fund.reservation(self.ledger, batch=fund.REPAIR_BATCH)[1:5], ("reserved", fund.BOUND.llm, fund.BOUND.deepgram, 0))
        self.assertEqual(fund.reservation(self.ledger)[0], self.bill["ticket"])
        with self.assertRaises(ValueError):
            self.funding.reserve(SECOND_SESSION, [("voice-" + "c" * 32, fund.BOUND)])
        with self.assertRaisesRegex(ValueError, "disagree"):
            fund.reconcile(self.root, self.ledger, self.repair, self.reader)
        fund.save(self.repair / "unused.json", {"ticket": SECOND_TICKET, "reason": "offline_unit_test"})
        closed = fund.reconcile(self.root, self.ledger, self.repair, self.reader, batch=fund.REPAIR_BATCH)
        self.assertEqual((closed["status"], closed["openai_nusd"], closed["deepgram_nusd"]), ("unused", 0, 0))
        self.assertEqual(fund.reservation(self.ledger)[1:5], ("settled", self.bill["openai_nusd"], self.bill["deepgram_nusd"], 0))
        with self.assertRaisesRegex(ValueError, "already been used"):
            fund.BrowserFunding(self.root, self.ledger, self.repair, self.reader, batch=fund.REPAIR_BATCH).begin(self.config, signature(self.config))
        self.assertEqual(directory_hashes(self.original), unchanged)
        self.reader.observe_balance.assert_called_once()
        self.reader.observe_usage.assert_not_called()

    def test_wrong_plan_unknown_name_and_extra_attempt_do_not_admit(self):
        self.settle_original()
        for config, digest in ((self.config, "incorrect"), ({**self.config, "call_retries": 1}, None)):
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, "one-call budget and plan"):
                self.funding.begin(config, digest or signature(config))
        with self.assertRaisesRegex(ValueError, "Unknown all-live assignment"):
            fund.reservation(self.ledger, batch="other")
        self.assertFalse((self.repair / "admission.json").exists())

    def test_settlement_reconstruction_detects_falsified_model_and_posted_speech_amounts(self):
        for key in ("openai_nusd", "deepgram_nusd"):
            bad = {**self.bill, key: self.bill[key] + 1}
            fund.save(self.original / "settlement.json", bad)
            fund.save(self.original / "decision.json", bad)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "settled amounts disagree"):
                fund.verify_archive_settlement(self.original, fund.BATCH)
        fund.save(self.original / "settlement.json", self.bill)
        fund.save(self.original / "decision.json", self.bill)
        closing = fund.read(self.original / "001-closing.json")
        fund.save(self.original / "001-closing.json", {**closing, "total_usd": "0.01"})
        with self.assertRaisesRegex(ValueError, "settled amounts disagree"):
            fund.verify_archive_settlement(self.original, fund.BATCH)


@unittest.skipUnless(find_spec("pipecat") and find_spec("playwright"), "needs the installed voice environment")
class ImmutableCommand(unittest.TestCase):
    def test_original_failure_reconstructs_successfully_without_a_write_management_ledger_or_call(self):
        from web import check_live_receipt as probe
        before = directory_hashes(ARCHIVE)
        with ExitStack() as stack:
            for name in ("plan", "canonical_ledger", "run_call", "key_from_local", "caller_sources", "_speech_key", "save", "run_lock"):
                stack.enter_context(patch.object(probe, name, side_effect=AssertionError(name)))
            for name in ("observe_balance", "observe_usage"):
                stack.enter_context(patch.object(fund.billing, name, side_effect=AssertionError(name)))
            capture = stack.enter_context(patch("builtins.print"))
            self.assertEqual(probe.main(["--check", str(ARCHIVE)]), 0)
            result = json.loads(capture.call_args.args[0])
            self.assertEqual((result["reconstructed"], result["passed"], result["writes"]), (True, False, 0))
            self.assertEqual((result["billing"]["openai_nusd"], result["billing"]["deepgram_nusd"]), (873850, 15590540))
        self.assertEqual(directory_hashes(ARCHIVE), before)

    def test_cli_reconciliation_selects_the_fixed_successor_without_dry_plan_or_provider_dispatch(self):
        from web import check_live_receipt as probe
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            base = Path(tmp) / fund.BATCH
            successor = base.with_name(fund.REPAIR_BATCH)
            fund.save(successor / "admission.json", {"batch": fund.REPAIR_BATCH})
            ledger = Mock()
            stack.enter_context(patch.object(probe, "JOURNAL", base))
            stack.enter_context(patch.object(probe, "canonical_ledger", return_value=ledger))
            verified = stack.enter_context(patch.object(probe, "reconcile", return_value={"status": "retained"}))
            for name in ("plan", "run_call", "caller_sources", "_speech_key", "key_from_local"):
                stack.enter_context(patch.object(probe, name, side_effect=AssertionError(name)))
            stack.enter_context(patch("builtins.print"))
            self.assertEqual(probe.main(["--reconcile", "--after-source-repair"]), 0)
            verified.assert_called_once_with(probe.ROOT, ledger, successor, batch=fund.REPAIR_BATCH)
            self.assertFalse(base.exists())


@unittest.skipUnless(find_spec("soundfile"), "requires the archived lossless input reader")
class PeerDisconnectPosting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = ROOT / "docs/evidence/live-speech-receipt-after"
        cls.opening, cls.closing, cls.usage, cls.meter, cls.end, cls.ticket = [fund.read(cls.folder / p) for p in
            ("opening.json", "001-closing.json", "001-usage.json", "meter.json", "ended.json", "ticket.json")]
        cls.trace = [json.loads(line) for line in (cls.folder / "trace.jsonl").read_bytes().splitlines()]

    def charge(self, closing=None, usage=None, samples=None):
        return fund.speech_charge(self.opening, closing or self.closing, usage or self.usage,
                                  self.meter["speech_billing"], self.end["utc"], peer_samples=samples)

    def positive_example(self):
        amount = str(Decimal(self.opening["total_usd"]) - Decimal(self.usage["provider_cost_usd"]))
        return {**self.closing, "total_usd": amount, "api_total_usd": amount, "balances_usd": [amount],
                "grants": [{"units": "usd", "amount": amount}]}

    def test_actual_first_snapshot_has_exact_official_units_but_no_posted_debit(self):
        samples = fund.peer_disconnect_samples(self.folder, self.trace, self.meter, self.ticket["ticket"])
        self.assertEqual(samples, 1570544)
        result = self.charge(samples=samples)
        self.assertEqual((result["status"], result["reason"], result["posted_project_delta_nusd"]), ("retained", "posted_debit_too_small_or_pending", 0))
        self.assertEqual((result["official_processed_seconds"], result["official_tts_characters"]), ("98.159", 612))
        self.assertFalse(result["local_speech_meter_complete"])
        self.assertEqual(self.charge()["reason"], "incomplete_local_speech_meter")

    def test_only_a_matched_posted_debit_can_settle_in_memory_and_leaves_the_receiver_result_untouched(self):
        samples = fund.peer_disconnect_samples(self.folder, self.trace, self.meter, self.ticket["ticket"])
        # This is an offline control. The initial measured project balance did not drop.
        result = self.charge(closing=self.positive_example(), samples=samples)
        self.assertEqual((result["status"], result["debit_nusd"]), ("matched", 27990000))
        grade = fund.read(self.folder / "result.json")
        self.assertFalse(grade["passed"])
        # The fixed scorer stopped at the terminal RTP snapshot. Later receipt grading
        # is null in that record; the independent raw receiver events contain no receipt ACK.
        self.assertEqual((grade["writes"], grade["verified_receipts"]), (1, None))
        self.assertFalse(any(r["kind"] == "playout_ack" and r.get("turn_id") == 2 for r in self.trace))
        smaller = deepcopy(self.usage)
        smaller["actual_processed_seconds"] = smaller["stt_connection_seconds"][0] = "98.158"
        next(m for m in smaller["request_meters"] if m["endpoint"] == "listen")["processed_seconds"] = "98.158"
        self.assertEqual(self.charge(closing=self.positive_example(), usage=smaller, samples=samples)["reason"], "peer_disconnect_processed_samples_differ")
        unrelated = deepcopy(self.usage)
        unrelated["request_meters"][0]["fingerprint"] = "9" * 64
        self.assertEqual(self.charge(closing=self.positive_example(), usage=unrelated, samples=samples)["reason"], "unattributed_project_activity")
        extra = deepcopy(self.usage)
        extra["request_meters"][0]["characters"] = 613
        self.assertEqual(self.charge(closing=self.positive_example(), usage=extra, samples=samples)["reason"], "official_meter_or_cost_mismatch")

    def test_unlinked_reservation_provider_error_uncertain_stream_or_truncated_archive_preserves_the_hold(self):
        self.assertIsNone(fund.peer_disconnect_samples(self.folder, self.trace, self.meter, SECOND_TICKET))
        for kind, patch_value in (("stopped", {"reason": "speech_provider_error"}), ("tts_stream", {"stops": 0}),
                                  ("exploratory_billing", {"wall_seconds": 0})):
            trace = deepcopy(self.trace)
            next(r for r in trace if r["kind"] == kind).update(patch_value)
            self.assertIsNone(fund.peer_disconnect_samples(self.folder, trace, self.meter, self.ticket["ticket"]))
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "uplink.flac").write_bytes((self.folder / "uplink.flac").read_bytes()[:256])
            self.assertIsNone(fund.peer_disconnect_samples(Path(tmp), self.trace, self.meter, self.ticket["ticket"]))


if __name__ == "__main__":
    unittest.main()
