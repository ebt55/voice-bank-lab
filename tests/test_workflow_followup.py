"""Enroll a distinct fixed cohort from scratch predecessor admissions, WAVs and receipts."""

from copy import deepcopy
from contextlib import asynccontextmanager
from dataclasses import asdict
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from runner.budget import Bound, Ledger, USD
from tools import live_receipt_funding as funding, voice_study as study, voice_study_report as report
from tools import workflow_panel_caller, workflow_voice_study as workflow
from tools.voice_study_slots import BY_BATCH, IDENTITY_STUDY, SLOTS, WORKFLOW_FOLLOWUP, WORKFLOW_STUDY, assignment, digest, phase_directory


def month_clip(case_id):
    manifest = workflow_panel_caller.case_manifest(case_id)
    text = manifest["caller_definition"]["birth_month"]
    audio = (manifest["subject"] + text).encode()
    return {"birth_month": (audio, {"source_id": "birth_month", "text": text, "source_sha256": sha256(audio).hexdigest()})}


class FollowupEnrollment(TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        cls.archive = cls.root / workflow.FOLLOWUP_ARCHIVE
        old_runtime = {**workflow.previous_plan(study.ROOT)["runtime"], "source_commit": workflow.FOLLOWUP_PRIOR_COMMIT,
                       "agent_and_bank_sha256": workflow.FOLLOWUP_PRIOR_AGENT,
                       "source_sha256": {k: sha256((k + "\n").encode()).hexdigest() for k in workflow.FOLLOWUP_FIXED_SOURCES}}
        with patch.object(workflow_panel_caller, "additional_inputs", side_effect=month_clip):
            cls.prior, cls.wavs = workflow.matched_plan(study.ROOT, old_runtime)
        funding.save(cls.archive / "plan.json", cls.prior)
        cls.runtime = {**old_runtime, "source_commit": "a" * 40, "agent_and_bank_sha256": "b" * 64}
        for slot in SLOTS[WORKFLOW_STUDY]:
            folder = cls.archive / slot.batch
            config = assignment(cls.prior, slot)
            funding.save(folder / "admission.json", {**config, "plan_sha256": digest(config)})
            (folder / "caller").mkdir()
            for item in config["caller_inputs"]:
                (folder / "caller" / (item["source_id"] + ".wav")).write_bytes(cls.wavs[item["source_sha256"]])
            ticket = {"batch": slot.batch, "ticket": f"voice-{slot.ordinal:032x}"}
            funding.save(folder / "ticket.json", ticket)
            funding.save(folder / "settlement.json", {**ticket, "status": "settled", "openai_nusd": 100, "deepgram_nusd": 300})
        # The predecessor acquisition is still independent of this test. Only the two
        # immutable product digests differ in this generated fixture.
        pins = patch.multiple(workflow, FOLLOWUP_PRIOR_PLAN=digest(cls.prior), FOLLOWUP_PRIOR_CASES=digest(cls.prior["cases"]))
        pins.start()
        cls.addClassCleanup(pins.stop)
        with patch.object(workflow_panel_caller, "additional_inputs", side_effect=AssertionError("Unexpected synthesis")):
            cls.plan, cls.reused = workflow.followup_plan(cls.root, cls.runtime)

    def test_all_eight_conditions_keep_the_same_caller_audio_for_each_of_three_fresh_draws(self):
        slots = SLOTS[WORKFLOW_FOLLOWUP]
        self.assertEqual(len(slots), 24)
        self.assertEqual(len({s.case_id for s in slots}), 8)
        self.assertEqual({s.repeat for s in slots}, {1, 2, 3})
        self.assertEqual((self.plan["cases"], self.plan["protocol"]), (self.prior["cases"], self.prior["protocol"]))
        self.assertEqual(self.reused, self.wavs)
        self.assertEqual(len(self.reused), 61)
        tickets = set()
        for old, new in zip(SLOTS[WORKFLOW_STUDY], slots, strict=True):
            self.assertEqual(asdict(new), {**asdict(old), "study": WORKFLOW_FOLLOWUP, "batch": new.batch})
            self.assertNotEqual(new.batch, old.batch)
            self.assertEqual(BY_BATCH[new.batch], new)
            base = assignment(self.plan, new)["matched_baseline"]
            signed = funding.checked_admission(self.archive / old.batch, old.batch)
            self.assertEqual((base["batch"], base["plan_sha256"], base["study_plan_sha256"]),
                             (old.batch, signed["plan_sha256"], digest(self.prior)))
            tickets.add(base["ticket"])
        self.assertEqual(len(tickets), 24)
        self.assertEqual(report.FOLDERS[WORKFLOW_FOLLOWUP], "workflow-followup-voice-panel")
        summary = report.summarize(self.root / "unstarted", WORKFLOW_FOLLOWUP)
        self.assertEqual((summary["assigned"], summary["settled"], summary["passed"]), (24, 0, 0))

    def test_wrong_waveform_in_a_late_repeat_and_modified_pins_are_rejected(self):
        last = SLOTS[WORKFLOW_STUDY][-1]
        path = self.archive / last.batch / "caller" / "opening.wav"
        wav = path.read_bytes()
        try:
            path.write_bytes(b"different recording")
            with self.assertRaisesRegex(ValueError, "caller WAV"):
                workflow.followup_plan(self.root, self.runtime)
        finally:
            path.write_bytes(wav)
        with patch.object(workflow, "FOLLOWUP_PRIOR_PLAN", "0" * 64), self.assertRaisesRegex(ValueError, "signed first workflow"):
            workflow.followup_plan(self.root, self.runtime)
        name = "agent/voice/core.py"
        text_source = self.root / name
        text_source.parent.mkdir(parents=True, exist_ok=True)
        text_source.write_bytes((name + "\r\n").encode())
        crlf = deepcopy(self.runtime)
        crlf["source_sha256"][name] = study.file_hash(text_source)
        workflow.check_followup_runtime(self.root, self.prior["runtime"], crlf)
        for change in ("source_sha256", "compiled_voice_assets_sha256", "next_build"):
            runtime = deepcopy(self.runtime)
            if change == "source_sha256":
                runtime[change]["tools/workflow_panel_caller.py"] = "0" * 64
            else:
                runtime[change] = "changed"
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "matched caller"):
                workflow.followup_plan(self.root, runtime)
        with self.assertRaisesRegex(ValueError, "repaired agent"):
            workflow.require_revised_agent({**self.plan, "runtime": self.prior["runtime"]}, self.root)
        swapped = deepcopy(self.plan)
        a, b = SLOTS[WORKFLOW_FOLLOWUP][:2]
        swapped["matched_baselines"][a.batch] = swapped["matched_baselines"][b.batch]
        with self.assertRaisesRegex(ValueError, "previous workflow slot"):
            assignment(swapped, a)

    def test_matching_settled_previous_ticket_precedes_fresh_call_and_slots_stay_serial(self):
        with TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory), calibration=True, dg_source_cap=10 * USD, openai_cap=10 * USD)
            funding.save(phase_directory(self.root, WORKFLOW_FOLLOWUP) / "plan.json", self.plan)
            first, second = SLOTS[WORKFLOW_FOLLOWUP][:2]
            with self.assertRaisesRegex(ValueError, "settled charge"):
                study.check_predecessors(self.root, ledger, first)
            for slot in (first, second):
                old = assignment(self.plan, slot)["matched_baseline"]
                ledger.reserve(old["batch"], [(old["ticket"], study.CALL_BOUND)])
                ledger.settle(old["ticket"], Bound(100, 300))
            study.check_predecessors(self.root, ledger, first)
            with self.assertRaisesRegex(ValueError, "Finish and reconcile"):
                study.check_predecessors(self.root, ledger, second)

    def test_followup_receipts_are_checked_against_the_prior_workflow_only_in_chronological_order(self):
        old, new = SLOTS[WORKFLOW_STUDY][0], SLOTS[WORKFLOW_FOLLOWUP][0]
        for index, slot in enumerate(SLOTS[IDENTITY_STUDY]):
            funding.save(self.root / workflow.ARCHIVE / slot.batch / "ticket.json", {"ticket": f"identity-{index}"})
        previous = self.archive / old.batch
        receipt = {"kind": "model_receipts", "events": [{"request_id": "paired-request"}]}
        funding.save(previous / "trace.jsonl", receipt)
        folder = self.root / "results/local" / new.batch
        funding.save(folder / "trace.jsonl", receipt)
        funding.save(folder / "ticket.json", {"ticket": "fresh-ticket"})
        with (patch.object(study, "ROOT", self.root),
              patch.object(workflow.identity, "prior_provider_identifiers", side_effect=lambda root: (set(), set()))):
            self.assertTrue(study.reused_provider_identity(folder, new.batch))
            self.assertFalse(study.reused_provider_identity(previous, old.batch))

    @skipUnless(find_spec("pipecat") and find_spec("playwright"), "requires the native voice dependencies")
    def test_the_browser_uses_the_same_caller_and_packet_media_measurement_in_both_workflow_cohorts(self):
        from web import check_branching_voice_panel as browser
        calls, media = [], []

        async def run(folder, funding, config, clips, model_key, speech_key, frontend, *, driver, database_path):
            await driver(None, None)

        async def drive(page, session, folder, case_id, *, caller_type):
            calls.append((case_id, caller_type))

        @asynccontextmanager
        async def capture(session, path, *, measure_media):
            media.append(measure_media)
            yield

        with (patch.object(browser, "run_call", run), patch.object(browser, "drive_panel", drive),
              patch("tools.voice_panel_network.capture_uplink", capture)):
            for cohort in (WORKFLOW_STUDY, WORKFLOW_FOLLOWUP):
                for case_id in ("contact", "card-packet"):
                    config = {**self.prior["cases"][case_id], **self.prior["protocol"], "study": cohort, "case_id": case_id}
                    coroutine = browser.run_panel_call(self.root, None, config, {}, None, None)
                    with self.assertRaises(StopIteration):
                        coroutine.send(None)
        self.assertEqual(calls, [(case, workflow_panel_caller.PanelCaller) for case in ("contact", "card-packet")] * 2)
        self.assertEqual(media, [True, True])
