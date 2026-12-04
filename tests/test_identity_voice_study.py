"""Pair the 24 independent prepaid repair assignments with the exact published callers."""

from copy import deepcopy
from dataclasses import asdict
import shutil
import unittest

from runner.budget import Bound, Ledger, USD
from tests import test_voice_study as fixtures, test_voice_study_accounting as partial, test_voice_study_empty_socket as empty
from tests.test_live_receipt_probe import SESSION, TICKET
from tools import identity_voice_study as repaired, live_receipt_funding as funding, voice_study as study
from tools import voice_study_accounting_v2 as accounting
from tools.voice_study_slots import BY_BATCH, IDENTITY_STUDY, SLOTS, assignment, digest, phase_directory


class IdentityPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.before = funding.read(study.ROOT / repaired.ARCHIVE / "plan.json")
        current = {**cls.before["runtime"], "source_commit": "f" * 40, "source_sha256": {},
                   "agent_and_bank_sha256": "b" * 64, "fixed_caller_and_receiver_sha256": repaired.CALLER_AND_RECEIVER,
                   "bank_fixture_sha256": repaired.BANK_FIXTURE}
        cls.plan, cls.wavs = repaired.matched_plan(study.ROOT, current)

    def test_pairs_preserve_every_case_audio_state_and_receipted_original(self):
        old, new = SLOTS["panel"], SLOTS[IDENTITY_STUDY]
        self.assertEqual((len(old), len(new)), (24, 24))
        self.assertEqual(len(self.wavs), 55)
        ids = set()
        for prior, slot in zip(old, new, strict=True):
            self.assertEqual({**asdict(prior), "study": slot.study, "batch": slot.batch}, asdict(slot))
            config, earlier = assignment(self.plan, slot), assignment(self.before, prior)
            ref = config["matched_baseline"]
            self.assertEqual((ref["batch"], ref["plan_sha256"], ref["source_commit"], ref["study_plan_sha256"]),
                             (prior.batch, digest(earlier), repaired.PRIOR_COMMIT, digest(self.before)))
            ids.add(ref["ticket"])
            for label in ("calling_from", "signal_condition", "network_condition", "expected_operation", "expected_args",
                          "expected_state", "caller_definition", "caller_inputs", "caps", "model_id", "provider_api"):
                self.assertEqual(config[label], earlier[label])
            for meta in config["caller_inputs"]:
                src = study.ROOT / repaired.ARCHIVE / prior.batch / "caller" / (meta["source_id"] + ".wav")
                self.assertEqual(self.wavs[meta["source_sha256"]], src.read_bytes())
        self.assertEqual(len(ids), 24)
        self.assertFalse(set(s.batch for s in new) & set(s.batch for s in (*old, *SLOTS["guard"])))

    def test_substituting_one_match_or_caller_is_rejected_before_a_provider(self):
        first = SLOTS[IDENTITY_STUDY][0]
        shuffled = deepcopy(self.plan)
        shuffled["matched_baselines"][first.batch] = shuffled["matched_baselines"][SLOTS[IDENTITY_STUDY][8].batch]
        with self.assertRaisesRegex(ValueError, "bind its original slot"):
            assignment(shuffled, first)
        changed = deepcopy(self.plan)
        changed["cases"]["card"]["caller_inputs"][0]["source_sha256"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "bind its original slot"):
            assignment(changed, first)
        same = deepcopy(self.plan)
        same["runtime"]["agent_and_bank_sha256"] = repaired.PRIOR_AGENT_AND_BANK
        with self.assertRaisesRegex(ValueError, "revised agent or bank"):
            repaired.require_revised_agent(same)

    def test_new_fixed_ticket_fits_one_call_after_original_settlement_and_cannot_be_reissued(self):
        f = fixtures.FixedVoiceStudies()
        f.setUp()
        self.addCleanup(f.doCleanups)
        plan = deepcopy(self.plan)
        slot = SLOTS[IDENTITY_STUDY][0]
        plan["runtime"].update(f.version)
        funding.save(phase_directory(f.root, IDENTITY_STUDY) / "plan.json", plan)
        config = assignment(plan, slot)
        browser = funding.BrowserFunding(f.root, f.ledger, f.local / slot.batch, f.reader, batch=slot.batch)
        signature = digest(config)
        prior = config["matched_baseline"]
        with self.assertRaisesRegex(ValueError, "matched original public ticket"):
            browser.begin(config, signature)
        f.ledger.reserve(prior["batch"], [(prior["ticket"], study.CALL_BOUND)])
        f.ledger.settle(prior["ticket"], Bound(prior["openai_nusd"], prior["deepgram_nusd"]))
        original = funding.reservation(f.ledger, batch=prior["batch"])
        # One whole call fits, whereas prepaying 24 calls would exceed the calibration scope.
        per_source = (study.CALIBRATION_CAP - 400_000_000) // 2
        f.ledger.reserve("unrelated-older-calibration", [("old-liability", Bound(per_source, per_source))])
        self.assertLess(f.ledger.balances()["calibration"], 24 * (study.CALL_BOUND.llm + study.CALL_BOUND.deepgram))
        browser.begin(config, signature)
        caller = browser.out / "caller"
        caller.mkdir()
        for meta in config["caller_inputs"]:
            (caller / (meta["source_id"] + ".wav")).write_bytes(self.wavs[meta["source_sha256"]])
        browser.reserve(SESSION, [(TICKET, study.CALL_BOUND)])
        self.assertEqual(funding.reservation(f.ledger, batch=slot.batch)[1:5], ("reserved", 13_100_000, 92_500_000, 0))
        f.receipt(browser)
        bill = funding.reconcile(f.root, f.ledger, browser.out, f.reader, batch=slot.batch)
        self.assertEqual((bill["status"], bill["openai_nusd"], bill["deepgram_nusd"]), ("settled", 27_600, 6_307_110))
        funding.save(browser.out / "result.json", {"passed": False})
        with accounting.combined_adapter():
            self.assertTrue(study.completed(f.root, f.ledger, slot))
        with self.assertRaisesRegex(ValueError, "already been used"):
            browser.begin(config, signature)
        self.assertEqual(funding.reservation(f.ledger, batch=prior["batch"]), original)

    def test_a_later_slot_cannot_reuse_a_prior_cohort_provider_request(self):
        f = fixtures.FixedVoiceStudies()
        f.setUp()
        self.addCleanup(f.doCleanups)
        earlier, slot = SLOTS["panel"][0], SLOTS[IDENTITY_STUDY][0]
        fixture = study.ROOT / repaired.ARCHIVE / earlier.batch
        ids, tickets = repaired.prior_provider_identifiers(study.ROOT)
        self.assertEqual(len(tickets), 36)
        self.assertTrue(study.provider_ids(fixture) <= ids)
        folder = f.local / slot.batch
        folder.mkdir(parents=True)
        (folder / "trace.jsonl").write_bytes((fixture / "trace.jsonl").read_bytes())
        funding.save(folder / "ticket.json", {"ticket": TICKET})
        self.assertTrue(study.reused_provider_identity(folder, slot.batch))

    def test_both_frozen_supplements_reconstruct_under_an_independent_repair_ticket(self):
        slot = SLOTS[IDENTITY_STUDY][0]
        config = assignment(self.plan, slot)
        for evidence_class, expected in ((partial.DisconnectedPosting, 6_304_440), (empty.EmptySocketPosting, 241_660)):
            with self.subTest(evidence_class=evidence_class.__name__):
                scenario = evidence_class()
                scenario.setUp()
                self.addCleanup(scenario.doCleanups)
                root = scenario.f.root / "repair"
                folder = root / "results/local" / slot.batch
                shutil.copytree(scenario.folder, folder)
                funding.save(phase_directory(root, IDENTITY_STUDY) / "plan.json", self.plan)
                funding.save(folder / "admission.json", {**config, "plan_sha256": digest(config)})
                funding.save(folder / "ticket.json", {**funding.read(folder / "ticket.json"), "batch": slot.batch})
                funding.save(folder / "settlement.json", {**funding.read(folder / "settlement.json"), "plan_sha256": digest(config)})
                if evidence_class is empty.EmptySocketPosting:
                    browser = funding.read(folder / "browser.json")
                    browser["inputs"][0].update({k: config["caller_inputs"][0][k] for k in ("source_id", "source_sha256")})
                    funding.save(folder / "browser.json", browser)
                ledger = Ledger(root / "results", calibration=True, dg_source_cap=10 * USD, openai_cap=10 * USD)
                ledger.reserve(slot.batch, [(TICKET, study.CALL_BOUND)])
                with accounting.combined_adapter():
                    bill = study.finish_billing(root, ledger, folder, slot, 0)
                    self.assertEqual((bill["status"], bill["deepgram_nusd"]), ("settled", expected))
                    self.assertTrue(study.completed(root, ledger, slot))
                self.assertEqual(accounting.effective_bill(folder, slot.batch), bill)
                self.assertEqual(funding.read(folder / "settlement.json")["status"], "retained")


if __name__ == "__main__":
    unittest.main()
