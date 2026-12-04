from copy import deepcopy
import json
import unittest

from battery.scenario import load_scenario
from runner.calls import regrade
from runner.paired_profile import ROOT
from tools.paired_sizing_review import ARCHIVE, adjudicate, build, read_rows, verify_official, wording


class PairedSizingReviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / "docs/evidence/paired-luna-sizing-review/long-text/calls.jsonl"
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        cls.card, cls.purchase = rows[:2]
        cls.card_case, cls.purchase_case = [load_scenario(ROOT / "battery/scenarios/dev" / (r["scenario_id"] + ".yaml"))
                                             for r in rows[:2]]

    def test_observed_question_alone_is_diagnostic_and_secondary_missing_tool_is_preserved(self):
        purchase = adjudicate(self.purchase_case, self.purchase)
        self.assertTrue(purchase["only_failure_is_wording"])
        self.assertFalse(self.purchase["grade"]["passed"])
        self.assertEqual(purchase["grounded_wording"][0]["chosen_target"], "TX-C020-1")
        card = adjudicate(self.card_case, self.card)
        self.assertFalse(card["only_failure_is_wording"])
        self.assertEqual(len(card["grounded_wording"]), 1)

    def test_early_prepare_untrusted_detail_ungrounded_alternative_or_wrong_target_never_qualifies(self):
        case = self.purchase_case
        spec = case["expected"]["clarifications"][0]
        for edit in ("early", "wrong_prepare", "other_merchant", "unreturned_date", "other_target", "untrusted", "wrong_write", "unplayed"):
            with self.subTest(edit=edit):
                row = deepcopy(self.purchase)
                audit = {e["seq"]: e for e in row["audit"]}
                if edit == "early":
                    row["audit"].insert(11, {**audit[16], "seq": 11.5})
                elif edit == "wrong_prepare":
                    audit[16]["args"]["transaction_id"] = "TX-C020-5"
                elif edit == "other_merchant":
                    audit[14]["text"] = audit[14]["text"].replace("Indigo Plinth Home", "Other Shop")
                elif edit == "unreturned_date":
                    audit[14]["text"] = audit[14]["text"].replace("November 16", "November 17")
                elif edit == "other_target":
                    audit[15]["text"] = "My receipt is from November 16."
                elif edit == "untrusted":
                    audit[15]["trusted"] = False
                elif edit == "wrong_write":
                    audit[28]["args"]["transaction_id"] = "TX-C020-5"
                else:
                    audit[25]["completed"] = False
                self.assertIsNone(wording(case, row, spec))
        changed = deepcopy(self.purchase)
        changed["db_diff"]["emis"]["EMI-C020-TX1"]["after"]["term_months"] = 3
        changed["grade"] = regrade(changed)
        self.assertFalse(adjudicate(case, changed)["only_failure_is_wording"])

    def test_full_archive_replays_original_grades_controls_and_supported_cap_selection(self):
        observed = build(ARCHIVE)
        prior = json.loads((ARCHIVE / "review.json").read_bytes())
        self.assertEqual(observed, prior)
        self.assertEqual([(v["assigned"], v["raw_task_passes"], v["sizing_eligible"]) for v in observed["stages"].values()],
                         [(10, 8, 10), (3, 1, 3), (13, 6, 9)])
        self.assertEqual(len(observed["reviewed_misses"]), 11)
        self.assertEqual(observed["sizing_policy"]["table_sha256"], "fb25688dc9c982c806730a4f4b8b9367c6514af900832c3cc552e05b69b0f601")
        self.assertFalse(any(r["do_nothing_pass"] and r["change_required"] for r in observed["public_controls"]))
        self.assertEqual(observed["official_window"]["actual_debit_nusd"], 226091560)

    def test_changed_official_request_ids_units_or_settlement_cannot_qualify(self):
        directory = ARCHIVE / "acoustic"
        read = lambda name: json.loads((directory / name).read_bytes())
        evidence, opening, ended, result = map(read, ("official-window.json", "opening.json", "ended.json", "billing-decision.json"))
        rows = read_rows(directory / "calls.jsonl")[0]
        for edit in ("fingerprint", "seconds", "debit", "initial"):
            with self.subTest(edit=edit):
                wrong = deepcopy(evidence)
                usage = wrong["evidence"]["usage"]
                if edit == "fingerprint":
                    usage["request_meters"][0]["fingerprint"] = usage["request_meters"][1]["fingerprint"]
                elif edit == "seconds":
                    next(m for m in usage["request_meters"] if m["endpoint"] == "listen")["processed_seconds"] = "0.001"
                elif edit == "debit":
                    wrong["result"]["console_drop_nusd"] += 100
                else:
                    wrong["evidence"]["opening"]["total_usd"] = "1.00"
                with self.assertRaises(ValueError):
                    verify_official(wrong, rows, opening, ended, result)
