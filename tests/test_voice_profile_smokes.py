"""Funded-profile smoke comparison with the real text runner and an in-memory provider."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent.model import ModelReply, TokenUsage
from runner.budget import Bound, Ledger, USD, prepaid_ticket
from tools import voice_profile_smokes as smokes


class LocalProvider:
    requests = 0

    def __init__(self, *, api_key, model_id, reasoning_effort):
        self.model_id = model_id
        self.reasoning_effort = reasoning_effort

    def complete(self, messages, tools, *, on_first_delta, **kwargs):
        type(self).requests += 1
        on_first_delta()
        return ModelReply(text="Which one?", model_id=self.model_id, request_id=f"local-{self.requests}", usage=TokenUsage(10, 8))


class VoiceProfileSmokesTests(unittest.TestCase):
    def test_current_cohort_has_one_responses_arm_and_rejects_mislabelled_receipts(self):
        jobs, config = smokes.plan("luna-none", responses=True)
        config["plan_sha256"] = smokes.plan_sha256(config)
        self.assertEqual((len(jobs), len(set(case["id"] for case, _ in jobs)), config["max_openai_nusd"]),
                         (10, 10, 131_000_000))
        self.assertEqual(set(config["profiles"]), {"luna-none"})
        followup, later = smokes.plan("luna-none", responses=True, repair=True)
        self.assertEqual(jobs, followup)
        self.assertEqual(later["max_openai_nusd"], config["max_openai_nusd"])
        later["plan_sha256"] = smokes.plan_sha256(later)
        self.assertNotEqual(prepaid_ticket(smokes.assignment(0, followup[0], later)),
                            prepaid_ticket(smokes.assignment(0, jobs[0], config)))

        class LocalResponses(LocalProvider):
            provider_api = "responses"

            def complete(self, *args, **kwargs):
                from dataclasses import replace
                reply = super().complete(*args, **kwargs)
                return replace(reply, provider_api=self.provider_api, response_id=f"resp_{self.requests}",
                               cached_input_tokens=0, cache_write_tokens=0)

        with TemporaryDirectory() as temp, patch("runner.calls.openai_model") as factory, redirect_stdout(StringIO()):
            factory.side_effect = lambda provider_api, **kw: LocalResponses(**kw) if provider_api == "responses" else None
            ledger = Ledger(Path(temp) / "results", calibration=True, openai_cap=USD)
            folder = Path(temp) / "text"
            result = smokes.run(folder, jobs, config, ledger, "local")
            self.assertEqual(result, smokes.check_archive(folder))
            self.assertEqual(result["openai_held_nusd"], 0)
            self.assertEqual(len(smokes.ledger_rows(ledger, smokes.LUNA_BATCH)), 10)
            row = smokes.observations(folder / "calls.jsonl")[0]
            meta = smokes.assignment(0, jobs[0], config)
            for field, bad in (("provider_api", "chat_completions"), ("response_id", None), ("cache_write_tokens", 3)):
                with self.subTest(field=field):
                    event = row["model_events"][0]
                    original = event[field]
                    event[field] = bad
                    self.assertIsNone(smokes.paid_receipt(row, jobs[0][0], meta, set()))
                    event[field] = original

    def test_fixed_scripts_and_budget_alternate_the_first_profile(self):
        for candidate, maximum in (("nano-minimal", 152_000_000), ("comparison-none", 355_500_000), ("luna-none", 207_000_000)):
            jobs, config = smokes.plan(candidate)
            self.assertEqual((len(jobs), config["max_openai_nusd"], config["max_deepgram_nusd"]), (20, maximum, 0))
            for i in range(0, 20, 2):
                expected = (smokes.CONTROL, candidate) if i % 4 == 0 else (candidate, smokes.CONTROL)
                first, second = jobs[i:i+2]
                self.assertEqual(first[0], second[0])
                self.assertEqual((first[1], second[1]), expected)

    def test_resumption_keeps_each_prepaid_profile_single_use_and_rebuilds_the_report(self):
        jobs, config = smokes.plan("nano-minimal")
        config["plan_sha256"] = smokes.plan_sha256(config)
        first = smokes.assignment(0, jobs[0], config)
        with TemporaryDirectory() as temp, patch("runner.calls.OpenAIChatModel", LocalProvider), redirect_stdout(StringIO()):
            root = Path(temp)
            ledger = Ledger(root / "results", calibration=True, openai_cap=USD)
            out = root / "report"
            smokes.save(out / "admission.json", config)
            ledger.reserve(smokes.BATCH, [(prepaid_ticket(first), Bound(llm=first["max_openai_nusd"]))])
            LocalProvider.requests = 0
            report = smokes.run(out, jobs, config, ledger, "in-memory-only")
            self.assertGreater(LocalProvider.requests, 0)
            self.assertEqual(smokes.check_archive(out), report)
            record = smokes.observations(out / "calls.jsonl")
            self.assertEqual(record[0]["grade"]["reason"], "interrupted_after_reservation")
            self.assertEqual(report["openai_held_nusd"], 7_600_000)
            self.assertEqual(len(smokes.ledger_rows(ledger)), 20)
            self.assertTrue(all(entries[3:] == (0, 0, 0, 0) for entries in smokes.ledger_rows(ledger).values()))
            for profile, stats in report["arms"].items():
                effort = config["profiles"][profile]["reasoning_effort"]
                events = [e for row in record if row["profile"] == profile for e in row["model_events"]]
                self.assertTrue(events and all(e["reasoning_effort"] == effort for e in events))
                self.assertEqual(stats["openai_settled_nusd"], len(events) * 3_700)
            attempts = LocalProvider.requests
            self.assertEqual(smokes.run(out, jobs, config, ledger, "in-memory-only"), report)
            self.assertEqual(LocalProvider.requests, attempts)
            other_jobs, other = smokes.plan("luna-none")
            other["plan_sha256"] = smokes.plan_sha256(other)
            with self.assertRaisesRegex(ValueError, "different signed plan"):
                smokes.run(out, other_jobs, other, ledger, "in-memory-only")

    def test_wrong_model_effort_remains_an_unsettled_receipt(self):
        jobs, config = smokes.plan("luna-none")
        config["plan_sha256"] = smokes.plan_sha256(config)
        case = jobs[1][0]
        meta = smokes.assignment(1, jobs[1], config)
        with TemporaryDirectory() as temp, patch("runner.calls.OpenAIChatModel", LocalProvider):
            ledger = Ledger(Path(temp) / "results", calibration=True, openai_cap=USD)
            ledger.reserve(smokes.BATCH, [(prepaid_ticket(meta), Bound(llm=meta["max_openai_nusd"]))])
            row, receipt = smokes.text_call(case, meta, "live", "in-memory-only", ledger=ledger, reasoning_effort=meta["reasoning_effort"])
            row["llm_nusd"] = receipt.llm
            self.assertGreater(smokes.paid_receipt(row, case, meta, set()), 0)
            row["model_events"][0]["reasoning_effort"] = "low"
            self.assertIsNone(smokes.paid_receipt(row, case, meta, set()))
