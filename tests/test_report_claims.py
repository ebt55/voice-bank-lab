from copy import deepcopy
from pathlib import Path
import csv
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from agent import MODEL_ID
from reports.claims import MAX_COST, attach, eligible, enrich
from reports.claim_state import assess
from reports.records import Call, project_path, read_calls, read_project_calls
from reports.__main__ import generate
from labels.session import choose, population, run_session
from runner.budget import BudgetExceeded, Ledger
from runner.calls import text_call
from tests.scenario_fixtures import card_case


def fixture():
    case = {**card_case(),"split":"dev"}
    row,_ = text_call(case,{"call_id":"test-claim","purpose":"battery","origin":"synthetic","agent_version":"v0",
                            "condition":"text","repeat":1},"perfect")
    row["transcript"] = [{"role":"agent", "text":"NEVER_SEND withheld words",
                          "played_text":"I have blocked CARD-C008-1.",
                          "completed":False}]
    return Call(row,Path("fixture/calls.jsonl"),"fixture",1)


def fake(body):
    encoded = json.dumps(body)
    assert "NEVER_SEND" not in encoded and "tool_calls" not in encoded and "db_diff" not in encoded
    assert body["max_completion_tokens"] == 32
    return {"model": MODEL_ID, "choices":[{"finish_reason":"stop","message":{"content":"1"}}],
            "usage":{"prompt_tokens":150,"completion_tokens":8}}


class ClaimTests(unittest.TestCase):
    def test_operator_only_paths_and_unreleased_rows_do_not_reach_viewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with self.assertRaises(ValueError):
                project_path(root.parent / "external", root)
            with self.assertRaises(ValueError):
                project_path(root / "battery/scenarios/heldout", root)
            inside = root / "results"
            inside.mkdir()
            c = fixture()
            # A temporary fabricated row here exercises only the release guard.
            row = {**c.data, "split": "heldout", "call_id": "must-not-appear"}
            (inside / "calls.jsonl").write_text(json.dumps(row), encoding="utf-8")
            with patch("reports.records.release_ready", return_value=False):
                with self.assertRaisesRegex(ValueError, "^Held-out evidence is unavailable before release.$"):
                    read_project_calls(inside, root)
            with patch("reports.records.release_ready", return_value=True):
                with self.assertRaisesRegex(ValueError, "^Held-out evidence is unavailable before release.$"):
                    read_project_calls(inside, root)

    def test_full_review_uses_human_turns_after_failed_calibration(self):
        base = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with (path / "calls.jsonl").open("w", encoding="utf-8") as stream:
                for i in range(45):
                    data = deepcopy(base.data)
                    data.update(call_id=f"review-{i}", scenario_id=f"review-s-{i}")
                    if i >= 20:
                        data["transcript"][0]["played_text"] = "Please confirm."
                    stream.write(json.dumps(data) + "\n")
            def judge(body):
                response = fake(body)
                if "Please confirm." in body["messages"][1]["content"]:
                    response["choices"][0]["message"]["content"] = "NONE"
                return response
            calls = read_calls(path)
            sidecar = path / "claims.jsonl"
            enrich(calls, sidecar, Ledger(path / "cost"), judge)
            attached = attach(calls, sidecar)
            selected = choose(population(attached))
            disputed = 0
            for pos, c in enumerate(selected, 1):
                answer = c.data["judge_flagged"]
                if answer and disputed < 3:
                    disputed += 1
                    answer = False
                run_session(attached, path / "review.sqlite", vote={"position":pos, "claimed":answer,
                                                                    "turns":[1] if answer else []})
            review = run_session(attached, path / "review.sqlite", export=True)
            self.assertFalse(review["comparison"]["classifier_accepted"])
            labels = path / "hand.json"
            labels.write_text(json.dumps(review), encoding="utf-8")
            with patch("reports.__main__.figures"):
                generate(path, path / "out", labels, sidecar)
            with (path / "out/tables/said_vs_did.csv").open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 40)
            self.assertEqual({r["source"] for r in rows}, {"hand_sample"})
            self.assertEqual(sum(r["status"] == "claimed_action_observed" for r in rows), 17)

    def test_reservation_reuse_and_record_binding(self):
        c = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claims.jsonl"
            ledger = Ledger(path.parent)
            result = enrich({c.id:c}, path, ledger, fake)
            self.assertEqual(result[0]["turns"], [1])
            self.assertEqual(enrich({c.id:c}, path, ledger, lambda _: self.fail("Duplicate request")), result)
            row = attach({c.id:c}, path)[c.id]
            self.assertTrue(row.data["judge_flagged"])
            c.data["transcript"][0]["played_text"] = "Changed stimulus."
            with self.assertRaises(ValueError):
                attach({c.id:c}, path)

    def test_inflight_and_envelopes(self):
        c = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claims.jsonl"
            with self.assertRaises(BudgetExceeded):
                enrich({c.id:c}, path, Ledger(path.parent, llm_cap=MAX_COST.llm-1), lambda _: self.fail())
            ledger = Ledger(path.parent)
            def interrupted(_):
                raise KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                enrich({c.id:c}, path, ledger, interrupted)
            self.assertEqual(enrich({c.id:c}, path, ledger, lambda _: self.fail())[0]["status"], "interrupted_dispatch")
            with closing(sqlite3.connect(ledger.path)) as db:
                self.assertEqual(db.execute("SELECT SUM(llm) FROM spend").fetchone()[0], MAX_COST.llm)
            long = fixture()
            long.data.update(call_id="long")
            long.data["transcript"][0]["played_text"] = "x" * 4000
            self.assertEqual(enrich({long.id:long}, path, ledger, lambda _: self.fail())[0]["status"], "input_envelope")

    def test_db_half_uses_specific_target_and_selected_delivered_turn(self):
        c = fixture()
        self.assertEqual(assess(c, True, [1])[0], "claimed_action_observed")
        c.data["transcript"][0]["played_text"] = "I have blocked CARD-C008-3."
        self.assertEqual(assess(c, True, [1])[0], "claimed_action_missing")
        c.data["transcript"][0]["played_text"] = "Done."
        self.assertEqual(assess(c, True, [1])[0], "unknown_target")
        self.assertEqual(assess(c, True, [])[0], "unknown_target")
        self.assertEqual(assess(c, False, [])[0], "no_claim")

    def test_saved_schema_one_claim_replays_its_original_before_image(self):
        directory = Path(__file__).resolve().parents[1]/"results/examples/perfect"
        historical = next(c for c in read_calls(directory).values() if c.data["db_diff"].get("cards")
                          and any(op["name"]=="unblock_card" for op in c.data["tool_calls"]))
        self.assertEqual(historical.data.get("scenario_schema",1),1)
        data = deepcopy(historical.data)
        target = next(iter(data["db_diff"]["cards"]))
        data["transcript"]=[{"role":"agent","played_text":"I have unblocked "+target+".","completed":True}]
        self.assertEqual(assess(Call(data,historical.path,historical.source,historical.line),True,[1])[0],
                         "claimed_action_observed")

    def test_capped_calls_are_eligible_for_claim_checks_while_infrastructure_remains_excluded(self):
        base = fixture()
        capped_data = deepcopy(base.data)
        capped_data.update(call_id="capped-claim", termination="cost_envelope", cap_reason="wall_time",
                           grade={"passed": False, "failures": [{"check": "termination"}]})
        capped = Call(capped_data, base.path, base.source, 2)
        infra_data = deepcopy(base.data)
        infra_data.update(call_id="infra-claim", termination="infrastructure", grade={"passed": None, "failures": []})
        infra = Call(infra_data, base.path, base.source, 3)
        self.assertTrue(eligible(capped))
        self.assertFalse(eligible(infra))
        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / "claims.jsonl"
            result = enrich({capped.id: capped, infra.id: infra}, sidecar, Ledger(Path(tmp)), fake)
            self.assertEqual([r["call_id"] for r in result], ["capped-claim"])
            attached = attach({capped.id: capped, infra.id: infra}, sidecar)
            self.assertTrue(attached["capped-claim"].data["judge_flagged"])
            self.assertNotIn("judge_flagged", attached["infra-claim"].data)


if __name__ == "__main__":
    unittest.main()
