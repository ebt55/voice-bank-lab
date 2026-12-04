import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from labels.session import choose, population, run_session
from reports.dev_audit import audit
from reports.metrics import summarize
from reports.records import Call, UnreleasedEvidence, audio_path, read_calls, read_project_calls
from reports.viewer import list_row, query


def make_call(index, **overrides):
    # Short fictitious records for aggregation and privacy boundaries only.
    row = dict(schema=1, call_id=f"case-{index}", scenario_id=f"s-{index}",
               split="dev", agent_version="v0", origin="synthetic", purpose="battery",
               condition="clean", repeat=1, group="change", transport="frames", type="single",
               termination="completed", grade={"passed": True, "failures": []},
               judge_flagged=index % 2 == 0, db_diff={}, tool_calls=[],
               transcript=[{"role": "agent", "text": "withheld tail", "played_text": "Please",
                            "completed": False}], latencies=[])
    row.update(overrides)
    return Call(row, Path("calls.jsonl"), "calls.jsonl", index + 1)


class ReportTests(unittest.TestCase):
    def test_local_label_input_can_include_calibration_waveform_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "calls.jsonl"
            call = make_call(3)
            assets = [{"purpose":"prefreeze_caller_cache","key":"fixture"},
                      {"origin":"asset","purpose":"cache","grade":{"passed":True}},
                      {"purpose":"prefreeze_calibration","type":"asset","termination":"infrastructure"}]
            path.write_text("\n".join(json.dumps(r) for r in [*assets,call.data]), encoding="utf-8")
            self.assertEqual(list(read_calls(path)), [call.id])

    def test_pairing_repeats_and_serial_only(self):
        samples = [make_call(0, scenario_id="a"), make_call(1, scenario_id="a", agent_version="v1",
                   grade={"passed": False, "failures": [{"check": "required"}]}),
                   make_call(2, purpose="serial", latencies=[
                       {"tool_turn": True, "client_audio_ms": 200}, {"tool_turn": True, "client_audio_ms": None}]),
                   make_call(3, origin="human", purpose="human"),
                   make_call(4, purpose="control", origin="control",
                             latencies=[{"tool_turn": True, "client_audio_ms": 999999}])]
        result = summarize({c.id: c for c in samples})
        self.assertEqual(result["paired_change"][0]["v1_minus_v0"], -1)
        self.assertEqual(result["paired_change"][0]["unavailable_or_missing"], 2)
        self.assertEqual(result["all_three"][0]["all_three"], 0)
        time = next(x for x in result["latency"] if x["metric"] == "client_audio_ms")
        self.assertEqual((time["p95_ms"], time["missing"]), (200, 1))
        self.assertEqual(len([r for r in result["rates"] if r["origin"] == "human" and
                             r["group"] == "all groups"]), 1)

    def test_caps_and_timeouts_are_graded_failures_in_rates_repeats_and_pairs(self):
        def sample(index, version, repeat, result, termination="completed", **fields):
            return make_call(index, scenario_id="a", repeat=repeat, agent_version=version, termination=termination,
                             grade={"passed": result, "failures": [{"check": "termination"}] if result is False else []},
                             scenario_schema=2, verification_path="registered_mobile", **fields)

        wall = sample(1, "v0", 2, False, "cost_envelope", cap_reason="wall_time")
        timeout = sample(2, "v0", 3, False, "agent_timeout")
        unavailable = sample(5, "v1", 3, None, "infrastructure")
        calls = {c.id: c for c in (sample(0, "v0", 1, True), wall, timeout,
                                   sample(3, "v1", 1, True), sample(4, "v1", 2, True), unavailable)}
        self.assertEqual((wall.task_outcome, timeout.task_outcome, unavailable.task_outcome), (False, False, None))
        view = list_row(wall)
        self.assertEqual((view["status"], view["passed"], view["cap_reason"]), ("Capped", False, "wall_time"))
        self.assertNotIn(wall, population(calls))
        result = summarize(calls)
        v0_rates = next(r for r in result["rates"] if r["agent_version"] == "v0" and r["group"] == "all groups")
        self.assertEqual({k: v0_rates[k] for k in ("observed", "passed", "failed", "capped", "unavailable", "pass_rate")},
                         {"observed": 3, "passed": 1, "failed": 2, "capped": 1, "unavailable": 0, "pass_rate": 0.333333})
        stages = next(r for r in result["verification_stages"] if r["agent_version"] == "v0")
        self.assertEqual((stages["graded"], stages["passed"], stages["capped"], stages["other_task_failures"]), (3, 1, 1, 1))
        v0_repeats = next(r for r in result["scenario_repeats"] if r["agent_version"] == "v0")
        v1_repeats = next(r for r in result["scenario_repeats"] if r["agent_version"] == "v1")
        self.assertEqual((v0_repeats["completed"], v0_repeats["planned"], v1_repeats["completed"]), (3, 3, 2))
        complete = next(r for r in result["all_three"] if r["agent_version"] == "v0")
        self.assertEqual((complete["complete_scenarios"], complete["all_three"]), (1, 0))
        pair = next(r for r in result["paired_change"] if r["group"] == "all groups")
        self.assertEqual((pair["paired"], pair["unavailable_or_missing"], pair["v1_minus_v0"]), (2, 1, 0.5))
        self.assertEqual(result["cap_endings"][0]["cap_reason"], "wall_time")

    def test_dev_audit_bounds_use_observed_caps_and_leave_missing_slots_unknown(self):
        samples = [
            make_call(0, scenario_id="a", repeat=1, condition="text", grade={"passed": True, "reason": "ok"}),
            make_call(1, scenario_id="a", repeat=2, condition="text", termination="cost_envelope",
                      cap_reason="wall_time", grade={"passed": False, "reason": "wall_time"}),
            make_call(2, scenario_id="a", repeat=3, condition="text", termination="agent_timeout",
                      grade={"passed": False, "reason": "termination"}),
            make_call(3, scenario_id="a", repeat=1, condition="clean", termination="infrastructure",
                      grade={"passed": None, "reason": "unavailable"}),
        ]
        assignments = [({"id": "a"}, "text", n) for n in (1, 2, 3)] + [({"id": "a"}, "clean", 1), ({"id": "b"}, "text", 1)]
        with patch("reports.dev_audit.regrade", side_effect=lambda row: row["grade"]):
            result, _ = audit({c.id: c for c in samples}, assignments, "v0", sample_size=3)
        text, audio = (result["modalities"][mode] for mode in ("text", "audio"))
        self.assertEqual((text["graded"], text["capped"], text["unavailable"], text["missing"]), (3, 1, 0, 1))
        self.assertEqual((text["graded_rate"], text["lower_rate"], text["upper_rate"]), (1/3, 0.25, 0.5))
        self.assertEqual((audio["graded"], audio["capped"], audio["unavailable"], audio["missing"]), (0, 0, 1, 0))
        self.assertEqual(result["initial_classes"]["cost_envelope"]["count"], 1)

    def test_played_text_drilldown_and_safe_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c = make_call(0, audio_path="../escape.wav")
            (root / "calls.jsonl").write_text(json.dumps(c.data), encoding="utf-8")
            row = query({"view": "call", "id": c.id}, root, root / "labels.sqlite")
            self.assertEqual(row["turns"][0]["text"], "Please")
            self.assertNotIn("withheld tail", json.dumps(row))
            self.assertNotIn("judge_flagged", json.dumps(row))
            self.assertIsNone(audio_path(read_calls(root)[c.id], root))
            with (root / "calls.jsonl").open("a", encoding="utf-8") as f:
                f.write("\n" + json.dumps(c.data))
            with self.assertRaisesRegex(ValueError, "duplicate"):
                read_calls(root)

    def test_blind_answers_survive_restart_and_apply_threshold_by_stratum(self):
        calls = {c.id: c for c in (make_call(i) for i in range(50))}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "labels.sqlite"
            state = run_session(calls, path)
            ordered = choose(population(calls))
            for pos, c in enumerate(ordered, 1):
                blind_json = json.dumps(state)
                for secret in ("judge_flagged", "comparison", "case-", "withheld tail", "strata"):
                    self.assertNotIn(secret, blind_json)
                state = run_session(calls, path, vote={"position": pos, "claimed": c.data["judge_flagged"]})
            self.assertTrue(state["comparison"]["classifier_accepted"])
            resumed = run_session(calls, path, export=True)
            self.assertEqual([g["agreed"] for g in resumed["comparison"]["strata"]], [20, 20])
            self.assertEqual(len(resumed["labels"]), 40)
            with self.assertRaisesRegex(ValueError, "population changed"):
                run_session({**calls, "extra": make_call(90)}, path)

    def test_short_flagged_group_and_threshold_failure(self):
        calls = {c.id: c for c in (make_call(i, judge_flagged=i < 5) for i in range(45))}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "labels.sqlite"
            selected = choose(population(calls))
            self.assertEqual(len(selected), 40)
            for pos, c in enumerate(selected, 1):
                state = run_session(calls, path, vote={"position": pos, "claimed": c.data["judge_flagged"]})
            self.assertEqual([g["labelled"] for g in state["comparison"]["strata"]], [5, 35])
            self.assertFalse(state["comparison"]["classifier_accepted"])

    def test_read_project_calls_accepts_720_coprimary_and_1152_heldout_manifests(self):
        from hashlib import sha256
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pack_digest = "a" * 64
            (root / "battery").mkdir()
            (root / "battery/FREEZE.md").write_text(f"heldout_sha256={pack_digest}\n", encoding="utf-8")
            imported = root / "results/released/paired-heldout"
            imported.mkdir(parents=True)
            row = make_call(0, split="heldout", condition="noise_codec", transport="direct_pcm").data
            calls_bytes = (json.dumps(row) + "\n").encode("utf-8")
            (imported / "calls.jsonl").write_bytes(calls_bytes)
            calls_digest = sha256(calls_bytes).hexdigest()
            commit = "deadbeef" * 5
            base = {
                "schema": 1,
                "protocol": "heldout-interleave-v1",
                "frozen_commits": {"v0": commit, "v1": commit},
                "pack_sha256": pack_digest,
                "calls_sha256": calls_digest,
            }
            with patch("reports.records.release_ready", return_value=True), \
                    patch("reports.records.subprocess.check_output", return_value=commit + "\n"):
                for planned, terminal, allowed in ((720, 720, True), (1152, 1152, True),
                                                   (720, 719, False), (500, 500, False)):
                    (imported / "paired-complete.json").write_text(
                        json.dumps({**base, "planned": planned, "terminal": terminal}), encoding="utf-8")
                    with self.subTest(planned=planned, terminal=terminal):
                        if allowed:
                            loaded = read_project_calls(imported, root)
                            self.assertEqual(list(loaded), [row["call_id"]])
                        else:
                            with self.assertRaises(UnreleasedEvidence):
                                read_project_calls(imported, root)


if __name__ == "__main__":
    unittest.main()
