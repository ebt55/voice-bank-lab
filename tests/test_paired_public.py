import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent.model import openai_model
from runner.budget import Bound, Ledger, prepaid_ticket
from runner.paired_profile import ROOT
from runner.paired_public import assignment, plan, review, run, validate_amount
from runner.paired_selection import SELECTION_SHA
from tests.test_responses_model import Stream, function, message, terminal
from tools.export_public_repo import PUBLIC_EXPORT_MANIFEST, is_public_clean_export
from tools.voice_profile_smokes import ledger_rows


class PairedPublicTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs, cls.config = plan(ROOT, "smoke")

    def test_sealed_public_development_cases_and_order(self):
        if is_public_clean_export(ROOT):
            self.assertTrue((ROOT / PUBLIC_EXPORT_MANIFEST).is_file())
            return
        jobs, config = plan(ROOT, "dev")
        self.assertEqual(config["selection"]["selection_sha256"], SELECTION_SHA)
        self.assertEqual((len(jobs), config["max_openai_nusd"], config["max_deepgram_nusd"]), (42, 550200000, 0))
        self.assertEqual(len({(s["id"], v, r) for s, v, r in jobs}), 42)
        self.assertEqual(len({s["type"] for s, _, _ in jobs}), 7)
        for i in range(0, len(jobs), 2):
            a, b = jobs[i:i + 2]
            self.assertEqual((a[0], a[2]), (b[0], b[2]))
            self.assertNotIn(a[0]["id"], config["selection"]["excluded_references"])
            self.assertEqual((a[1], b[1]), ("v1", "v0") if i // 2 % 2 else ("v0", "v1"))

    def test_real_transport_both_arms_resume_review_and_receipt_tamper(self):
        packets = []
        def transport(request, **_):
            body = json.loads(request.data)
            packets.append(body)
            serial = len(packets)
            self.assertTrue(request.full_url.endswith("/responses"))
            self.assertEqual((body["model"], body["reasoning"], body["store"], body["prompt_cache_options"]),
                             ("gpt-6-luna", {"effort": "none"}, False, {"mode": "explicit"}))
            prior = [item for item in body["input"] if item.get("type") == "function_call"]
            if not prior:
                items = [{"type": "reasoning", "id": "rs_public", "encrypted_content": "opaque_fixture",
                          "summary": []}, function(call_id=f"public_fn_{serial}")]
            else:
                self.assertTrue(any(item.get("encrypted_content") == "opaque_fixture" for item in body["input"]))
                items = [message("How can I help with your account?")]
            return Stream([terminal(items, response_id=f"resp_public_{serial}")], f"req_public_{serial}")
        def local_model(**kwargs):
            return openai_model(**kwargs, transport=transport)
        with TemporaryDirectory() as tmp, patch("runner.paired_profile.openai_model", side_effect=local_model):
            directory = Path(tmp) / "runs"
            ledger = Ledger(Path(tmp) / "ledger", calibration=True, openai_cap=1_000_000_000)
            run(directory, self.jobs, self.config, ledger, "fixture", limit=1)
            count = len(packets)
            result = run(directory, self.jobs, self.config, ledger, "fixture", limit=1)
            self.assertGreater(len(packets), count)
            self.assertEqual(result["observed"], 2)
            self.assertTrue(all(result["arms"][v]["settled_openai_nusd"] > 0 for v in ("v0", "v1")))
            self.assertEqual(review(directory), result)
            rows = [json.loads(line) for line in (directory / "calls.jsonl").read_bytes().splitlines()]
            self.assertFalse(any("opaque_fixture" in json.dumps(r) for r in rows))
            for i, row in enumerate(rows):
                self.assertTrue(row["provider_receipts"] and row["model_events"])
                self.assertEqual(row["provider_receipts"][0]["provider_api"], "responses")
                altered = copy.deepcopy(row)
                altered["provider_receipts"][0]["response_id"] = "resp_tampered"
                with self.assertRaises(ValueError):
                    validate_amount(altered, self.jobs[i][0], assignment(i, self.jobs[i], self.config), set())
            changed = {**self.config, "plan_sha256": "x" * 64}
            with self.assertRaisesRegex(ValueError, "Resume"):
                run(directory, self.jobs, changed, ledger, "fixture", limit=1)
            self.assertEqual(len(ledger_rows(ledger, self.config["batch"])), 2)

    def test_interrupted_slot_retains_the_entire_hold_without_retry(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp) / "runs"
            directory.mkdir()
            from tools.live_receipt_funding import save
            save(directory / "admission.json", self.config)
            ledger = Ledger(Path(tmp) / "ledger", calibration=True, openai_cap=1_000_000_000)
            meta = assignment(0, self.jobs[0], self.config)
            ledger.reserve(self.config["batch"], [(prepaid_ticket(meta), Bound(llm=meta["max_openai_nusd"]))])
            def unexpected(*args, **kwargs):
                self.fail("Interrupted slot submitted to the provider twice")
            result = run(directory, self.jobs, self.config, ledger, None, call=unexpected, limit=1)
            self.assertEqual(result["arms"][meta["agent_version"]]["held_openai_nusd"], meta["max_openai_nusd"])
            self.assertEqual(review(directory), result)

    def test_archived_public_cohorts_verify_across_neutral_grader_updates(self):
        import shutil
        from runner.paired_public import COHORT
        from tools.live_receipt_funding import plan_sha256, read, save

        suites = (("smoke", 20),) if is_public_clean_export(ROOT) else (("dev", 42), ("smoke", 20))
        for suite, expected_total in suites:
            archive = ROOT / "docs/evidence" / COHORT[suite]
            report = review(archive)
            self.assertTrue(report["complete"])
            self.assertEqual(report["observed"], expected_total)

        with TemporaryDirectory() as tmp:
            copied = Path(tmp) / COHORT["smoke"]
            shutil.copytree(ROOT / "docs/evidence" / COHORT["smoke"], copied)
            admission = read(copied / "admission.json")
            admission.pop("plan_sha256")
            profile = dict(admission["profile"])
            profile.pop("profile_sha256")
            profile["grader_sha256"] = "0" * 64
            admission["profile"] = {**profile, "profile_sha256": plan_sha256(profile)}
            save(copied / "admission.json", {**admission, "plan_sha256": plan_sha256(admission)})
            with self.assertRaisesRegex(ValueError, "grader digest"):
                review(copied)


if __name__ == "__main__":
    unittest.main()
