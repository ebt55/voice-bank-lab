"""Exercise the full blinded review CLI with disposable synthetic call records."""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tests.test_fresh_study_report import _fixture
from tools.fresh_blind_faults import SLOTS_FILE, read_slots, sample_slots
from tools.fresh_study_design import CONDITIONS, ROOT


SEED = 612_041_327
PRIVATE_MARKER = "private-md-review-canary"
RUN = {"schema": 1, "study_sha256": "a" * 64, "receipt_sha256": "b" * 64,
       "worker_runtime_sha256": "c" * 64, "controller_sha256": "d" * 64, "customer_salt": "e" * 64}


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def load(path):
    return json.loads(path.read_bytes())


def attempt_path(raw, slot, attempt=1):
    return raw / f"slot-{slot:04d}" / f"attempt-{attempt}" / "record.json"


def record(slot, kind, attempt):
    identifier = f"fresh-{'abcd'[slot['pack'] - 1]}-fiction-{slot['scenario']:02d}"
    return {
        "schema": 1, "condition": slot["condition"], "repeat": slot["repeat"], "fresh_slot": slot["slot"],
        "scenario_id": identifier, "agent_version": "v0" if slot["arm"] == "v0" else "v2", "type": kind,
        "attempt": attempt, "custody_receipt_sha256": RUN["receipt_sha256"], "study_sha256": RUN["study_sha256"],
        "worker_runtime_sha256": RUN["worker_runtime_sha256"], "origin": "synthetic", "transport": "direct_pcm",
        "subject": "C001", "call_id": "trial-internal-834", "model_id": "hypothetical-provider-model",
        "termination": "desync", "grade": {"passed": False, "reason": PRIVATE_MARKER},
        "audio_path": PRIVATE_MARKER, "billing": {"request": PRIVATE_MARKER}, "db_diff": {"raw": PRIVATE_MARKER},
        "caller_truth": [{"node": PRIVATE_MARKER}], "audit": [{"internal_id": PRIVATE_MARKER}],
        "transcript": [
            {"role": "caller", "text": "Please freeze the debit card.", "original_text": "Please block my debit card.",
             "t_ms": 851, "source_occurrence": 94, "input_turn_id": 99, "extra": PRIVATE_MARKER},
            {"role": "agent", "text": PRIVATE_MARKER, "tts_text": PRIVATE_MARKER,
             "played_text": "Which card do you mean?", "t_ms": 1279, "completed": True,
             "tts_stream": {"context_id": PRIVATE_MARKER}},
            {"role": "caller", "text": "The debit card. C001. req_short123. v2.2. Kavya Raman Nair. "
                                       "plus nine one zero zero zero zero zero one four eight one six. "
                                       "T X C zero zero one dash two. 983421. somebody@example.test. "
                                       f"{identifier}. trial-internal-834.",
             "original_text": None},
            {"role": "agent", "text": PRIVATE_MARKER, "played_text": "", "completed": False},
        ],
        "branches": [{"from": PRIVATE_MARKER, "to": "", "route": "desync", "matched": PRIVATE_MARKER}],
    }


class FreshBlindFaultsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.raw = self.root / "raw"
        self.source = self.raw / SLOTS_FILE
        self.key = self.root / "key.json"
        self.a, self.b = self.root / "a.json", self.root / "b.json"
        self.adjudications = self.root / "adjudications.json"
        self.aggregate = self.root / "aggregate.json"

    def make_journal(self, *, empty=False):
        document = _fixture()
        for metadata in document["packs"]:
            metadata["author_family"] = 1 if metadata["pack"] % 2 else 2
        scripts = {(script["pack"], script["scenario"]): script["type"] for script in document["scenarios"]}
        counts = Counter()
        eligible = []
        for slot in document["slots"]:
            arm, pack, condition, repeat = (slot[field] for field in ("arm", "pack", "condition", "repeat"))
            stratum = arm, pack, condition, repeat
            if arm == "v0":
                quota = {(1, "clean", 1): 51, (2, "noise_codec", 2): 14}.get((pack, condition, repeat), 1)
            else:
                quota = 5 if (pack, condition, repeat) == (3, "clean", 2) else 0
            counts[stratum] += 1
            if empty or counts[stratum] > quota:
                continue
            slot["termination"] = "desync"
            eligible.append(slot)
            retry = arm == "v2.2" and counts[stratum] in (1, 2)
            kind = scripts[pack, slot["scenario"]]
            if retry and counts[stratum] == 1:
                first = record(slot, kind, 1)
                first = {key: value for key, value in first.items() if key not in ("schema", "transcript", "branches")}
                first.update(termination="infrastructure", grade={"passed": None})
                save(attempt_path(self.raw, slot["slot"]), first)
            attempt = 2 if retry else 1
            save(attempt_path(self.raw, slot["slot"], attempt), record(slot, kind, attempt))

        for arm, termination in (("v0", "unrun"), ("v2.2", "infrastructure")):
            slot = next(slot for slot in document["slots"] if slot["arm"] == arm and slot["termination"] == "completed")
            slot.update(termination=termination, passed=None, safety=None)
        save(self.source, document)
        save(self.raw / "study-run.json", RUN)
        save(self.raw / "score-comparison.json", {
            "schema": 1, "primary": "corrected", "study_sha256": RUN["study_sha256"],
            "controller_sha256": RUN["controller_sha256"], "scorers": {
                "original": {"input": "anonymous-slots-original.json", "sha256": "f" * 64},
                "corrected": {"input": SLOTS_FILE, "sha256": sha256(self.source.read_bytes()).hexdigest()},
            },
        })
        return eligible

    def cli(self, command, *arguments, error=None):
        result = subprocess.run([sys.executable, "-B", "-m", "tools.fresh_blind_faults", command, *map(str, arguments)],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=25)
        if error:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(error, result.stderr)
            self.assertNotIn(PRIVATE_MARKER, result.stderr)
            self.assertNotIn(str(self.root), result.stderr)
            self.assertEqual(result.stdout, "")
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    def prepare(self, *, key=None, reader_a=None, reader_b=None, seed=SEED, error=None):
        return self.cli("prepare", "--raw-dir", self.raw, "--seed", seed, "--key", key or self.key,
                        "--reader-a", reader_a or self.a, "--reader-b", reader_b or self.b, error=error)

    def review(self, command, *, reader_a=None, reader_b=None, key=None, source=None, error=None):
        args = ["--anonymous-slots", source or self.source, "--key", key or self.key,
                "--reader-a", reader_a or self.a, "--reader-b", reader_b or self.b]
        if command == "aggregate":
            args.extend(["--adjudications", self.adjudications, "--out", self.aggregate])
        else:
            args.extend(["--out", self.adjudications])
        return self.cli(command, *args, error=error)

    def finish_readers(self, *, disagree=False):
        sample = load(self.key)["sample"]
        split = next((case for case, entry in sample.items() if entry["population"] == 1), None)
        for path in (self.a, self.b):
            packet = load(path)
            for case in packet["cases"]:
                case_id = case["case_id"]
                case["fault"] = {51: "agent", 14: "script"}.get(sample[case_id]["population"], "unclear")
                if disagree and path == self.b and case_id == split:
                    case["fault"] = "agent"
            save(path, packet)
        return split

    def test_complete_cli_redacts_packets_and_weights_adjudicated_categories(self):
        self.make_journal()
        original = {path: path.read_bytes() for path in self.raw.rglob("*.json")}
        self.assertEqual(self.prepare(), {"selected": 45})
        key = load(self.key)
        packet_a, packet_b = load(self.a), load(self.b)
        self.assertEqual(packet_a.keys(), {"schema", "review_id", "reader", "rubric", "cases"})
        self.assertEqual((packet_a["reader"], packet_b["reader"]), ("A", "B"))
        for packet in (packet_a, packet_b):
            self.assertEqual({case["case_id"] for case in packet["cases"]}, set(key["sample"]))
            for case in packet["cases"]:
                self.assertIsNone(case["fault"])
                self.assertEqual(set(case), {"case_id", "dialogue", "fault", "stop_reason"})
                self.assertEqual(case["stop_reason"], "expected_readback_not_matched")
                self.assertEqual(case["dialogue"][0], {"role": "caller", "text": "Please freeze the debit card.",
                                                       "scripted_text": "Please block my debit card."})
                self.assertEqual(case["dialogue"][1], {"role": "agent", "text": "Which card do you mean?", "completed": True})
                self.assertEqual(case["dialogue"][3], {"role": "agent", "text": "", "completed": False})
            encoded = json.dumps(packet)
            for marker in (PRIVATE_MARKER, "C001", "req_short123", "v2.2", "v0", "Kavya", "Raman", "Nair",
                           "zero zero zero zero", "fresh-", "T X C", "983421", "somebody@", "trial-internal-834",
                           "grade", "sampling", str(SEED), key["anonymous_sha256"], key["blinding_secret"]):
                self.assertNotIn(marker, encoded)

        disagreement = self.finish_readers(disagree=True)
        self.assertEqual(self.review("adjudicate"), {"disagreements": 1})
        self.review("aggregate", error="Complete every fault in adjudication packet")
        self.assertFalse(self.aggregate.exists())
        adjudications = load(self.adjudications)
        case, = adjudications["cases"]
        self.assertEqual((case["case_id"], case["reader_a"], case["reader_b"]), (disagreement, "unclear", "agent"))
        case["fault"] = "both"
        save(self.adjudications, adjudications)
        self.assertEqual(self.review("aggregate"), {"reviewed": 45, "adjudicated": 1})
        tally = load(self.aggregate)
        self.assertEqual(set(tally), {"schema", "arms", "inter_reader_agreement"})
        baseline, candidate = (tally["arms"][arm] for arm in ("v0", "v2.2"))
        self.assertEqual((baseline["planned_slots"], baseline["attempted_slots"], baseline["terminal_desyncs"],
                          baseline["reviewed_desyncs"], baseline["adjudicated"]), (960, 959, 79, 40, 1))
        self.assertEqual((candidate["planned_slots"], candidate["attempted_slots"], candidate["terminal_desyncs"],
                          candidate["reviewed_desyncs"], candidate["adjudicated"]), (960, 960, 5, 5, 0))
        for category, (reviewed, estimated) in {"agent": (20, 51), "script": (6, 14), "both": (1, 1), "unclear": (13, 13)}.items():
            self.assertEqual(baseline["categories"][category],
                             {"reviewed_count": reviewed, "estimated_count": estimated, "estimated_share": estimated / 79})
        self.assertEqual(candidate["categories"]["unclear"], {"reviewed_count": 5, "estimated_count": 5, "estimated_share": 1})
        self.assertEqual(tally["inter_reader_agreement"], {"reviewed": 45, "agreed": 44, "disagreed": 1,
                         "proportion_agreed": 44 / 45, "cohens_kappa": (44 * 45 - 798) / (45**2 - 798)})
        self.assertNotIn("dialogue", self.aggregate.read_text())
        self.assertNotIn(disagreement, self.aggregate.read_text())
        self.assertNotIn(PRIVATE_MARKER, self.aggregate.read_text())
        self.assertEqual({path: path.read_bytes() for path in self.raw.rglob("*.json")}, original)

    def test_seeded_strata_cover_every_cell_and_small_arm_is_a_census(self):
        self.make_journal()
        _, _, slots = read_slots(self.source)
        draw = sample_slots(slots, SEED)
        self.assertEqual(draw, sample_slots(slots, SEED))
        self.assertNotEqual(draw, sample_slots(slots, SEED + 1))
        baseline = Counter((slot.pack, slot.condition, slot.repeat) for ordinal in draw
                           if (slot := slots[ordinal - 1]).arm == "v0")
        self.assertEqual(set(baseline), {(p, c, r) for p in range(1, 5) for c in CONDITIONS for r in (1, 2)})
        self.assertEqual((sum(baseline.values()), baseline[1, "clean", 1], baseline[2, "noise_codec", 2]), (40, 20, 6))
        all_candidate = {n for n, slot in enumerate(slots, 1) if slot.arm == "v2.2" and slot.termination == "desync"}
        self.assertEqual(set(n for n in draw if slots[n - 1].arm == "v2.2"), all_candidate)
        self.assertTrue(all(draw[n] == (5, 5) for n in all_candidate))

    def test_prepare_rejects_nonofficial_slots_mismatched_raw_and_superseded_desync(self):
        candidates = self.make_journal()
        exact = self.source.read_bytes()
        self.source.write_bytes(exact + b"\n")
        self.prepare(error="Use the official corrected anonymous export")
        self.source.write_bytes(exact)
        comparison_path = self.raw / "score-comparison.json"
        comparison = load(comparison_path)
        save(comparison_path, {**comparison, "controller_sha256": "f" * 64})
        self.prepare(error="belongs to a different raw study journal")
        save(comparison_path, comparison)

        ordinal = next(row["slot"] for row in candidates if row["arm"] == "v2.2"
                       and not attempt_path(self.raw, row["slot"], 2).exists())
        terminal_path = attempt_path(self.raw, ordinal)
        terminal = load(terminal_path)
        save(terminal_path, {**terminal, "fresh_slot": ordinal + 1, "call_id": PRIVATE_MARKER})
        self.prepare(error="does not match its official slot and journal")
        save(terminal_path, terminal)
        save(attempt_path(self.raw, ordinal, 2), {**terminal, "attempt": 2, "termination": "completed"})
        self.prepare(error="must be the terminal desync attempt")
        attempt_path(self.raw, ordinal, 2).unlink()
        terminal_path.unlink()
        self.prepare(error="lacks a raw attempt")
        self.assertFalse(any(path.exists() for path in (self.key, self.a, self.b)))

    def test_review_requires_exact_source_draw_and_reader_packets(self):
        self.make_journal()
        self.prepare()
        self.review("adjudicate", error="Complete every fault in reader A packet")
        self.finish_readers()
        self.review("adjudicate", reader_a=self.b, reader_b=self.a, error="Use the exact reader A packet")
        alternate = self.root / "a-second.json"
        alternate_b = self.root / "b-second.json"
        alternate_key = self.root / "key-second.json"
        self.prepare(key=alternate_key, reader_a=alternate, reader_b=alternate_b)
        second = load(alternate)
        for case in second["cases"]:
            case["fault"] = "agent"
        save(alternate, second)
        self.review("adjudicate", reader_a=alternate, error="Unexpected or duplicated case")

        exact = self.source.read_bytes()
        other_source = self.raw / "edited-slots.json"
        other_source.write_bytes(exact + b"\n")
        self.review("adjudicate", source=other_source, error="requires the exact anonymous input")
        key = load(self.key)
        weighted_id = next(case for case, entry in key["sample"].items() if entry["population"] == 51)
        altered_key = deepcopy(key)
        altered_key["sample"][weighted_id]["sampled"] += 1
        save(alternate_key, altered_key)
        self.review("adjudicate", key=alternate_key, error="different draw or inclusion weights")
        weighted_peers = [case for case, entry in key["sample"].items() if entry["population"] == 51]
        left, right = weighted_peers[:2]
        key["sample"][left], key["sample"][right] = key["sample"][right], key["sample"][left]
        save(alternate_key, key)
        self.review("adjudicate", key=alternate_key, error="different draw or inclusion weights")

        packet = load(self.a)
        for edit, expected in (("extra", "Use the exact reader A packet"), ("omit", "Use the exact reader A packet"),
                               ("duplicate", "Unexpected or duplicated case"), ("dialogue", "Use the exact reader A packet"),
                               ("invalid", "Complete every fault in reader A packet")):
            with self.subTest(edit=edit):
                altered = deepcopy(packet)
                if edit == "extra":
                    altered["cases"][0]["notes"] = PRIVATE_MARKER
                elif edit == "omit":
                    altered["cases"].pop()
                elif edit == "duplicate":
                    altered["cases"].append(altered["cases"][0])
                elif edit == "dialogue":
                    altered["cases"][0]["dialogue"][0]["text"] = PRIVATE_MARKER
                else:
                    altered["cases"][0]["fault"] = [PRIVATE_MARKER]
                save(alternate, altered)
                self.review("adjudicate", reader_a=alternate, error=expected)
        self.assertFalse(self.adjudications.exists())

    def test_aggregate_rejects_adjudications_if_completed_reader_votes_change(self):
        self.make_journal()
        self.prepare()
        disagreement = self.finish_readers(disagree=True)
        self.review("adjudicate")
        packet = load(self.adjudications)
        packet["cases"][0]["fault"] = "both"
        save(self.adjudications, packet)

        b = load(self.b)
        split = next(case for case in b["cases"] if case["case_id"] == disagreement)
        split["fault"] = "script"
        save(self.b, b)
        self.review("aggregate", error="Use the exact adjudication packet")
        self.assertFalse(self.aggregate.exists())

    def test_zero_desyncs_produces_null_rates_and_no_spurious_adjudication(self):
        self.make_journal(empty=True)
        self.assertEqual(self.prepare(), {"selected": 0})
        self.assertEqual(self.review("adjudicate"), {"disagreements": 0})
        self.assertEqual(self.review("aggregate"), {"reviewed": 0, "adjudicated": 0})
        output = load(self.aggregate)
        self.assertEqual(output["inter_reader_agreement"], {"reviewed": 0, "agreed": 0, "disagreed": 0,
                         "proportion_agreed": None, "cohens_kappa": None})
        for arm in output["arms"].values():
            self.assertEqual((arm["terminal_desyncs"], arm["reviewed_desyncs"]), (0, 0))
            for result in arm["categories"].values():
                self.assertEqual(result, {"reviewed_count": 0, "estimated_count": 0, "estimated_share": None})

    def test_outputs_are_new_distinct_local_files_outside_git_and_the_journal(self):
        self.make_journal(empty=True)
        git_root = self.root / "checkout"
        (git_root / ".git").mkdir(parents=True)
        self.prepare(reader_b=git_root / "b.json", error="outside Git checkouts")
        self.prepare(reader_b=self.raw / "new-file.json", error="outside the raw journal")
        self.prepare(reader_b=self.a, error="Select distinct output files")
        self.prepare(seed=-1, error="unsigned 64-bit sampling seed")
        self.assertFalse(self.key.exists())
        self.b.write_text("existing output", encoding="utf-8")
        self.prepare(error="Select a new file")
        self.assertEqual(self.b.read_text(encoding="utf-8"), "existing output")
        self.assertFalse(self.a.exists())
        self.assertFalse(self.key.exists())


if __name__ == "__main__":
    unittest.main()
