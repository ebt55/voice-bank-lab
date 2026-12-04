"""Exercise the release operator on disposable local metadata and PCM only."""

from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

from agent.model import MODEL_ID, REASONING_EFFORT
from bank import DEFAULT_SEED
from battery.scenario import load_pack
from labels.session import DEV_PANEL, SEED, choose, comparison, panel_members, population, population_digest
from reports.claims import JUDGE, attach, digest, eligible
from reports.records import read_calls, read_project_calls
from runner.budget import Caps, MODEL_RATES, atomic_lines, ceiling
from runner.calibration import PROFILE, digest as profile_digest
from runner.paired import PROTOCOL, paired_jobs
from runner.plan import corpus_digest, matrix
from runner.trial_stages import assignment_fields
from tools import release_evidence as operation
from tools.human_panel import assignment


ROOT = Path(__file__).resolve().parents[1]


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), "-c", "user.name=Release fixture", "-c",
                             "user.email=fixture@example.invalid", *args], text=True, capture_output=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def row(call_id, case, version, condition, repeat, *, origin="synthetic", purpose="battery", transport="text"):
    return {**assignment_fields(case), "schema":1, "call_id": call_id, "scenario_id": case["id"], "split": case["split"],
            "type": case["type"], "subject": case.get("subject"), "agent_version": version,
            "origin": origin, "purpose": purpose, "condition": condition, "repeat": repeat, "transport": transport,
            "model_id": MODEL_ID, "termination": "completed", "grade": {"passed": True}, "group": "read_only",
            "seed": case.get("seed", DEFAULT_SEED), "db_diff": {}, "audit": [],
            "transcript": [{"role": "agent", "text": "Fixture reply", "played_text": "Fixture reply", "completed": True}]}


def record_wav(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\1\0" * 320)
    return sha256(path.read_bytes()).hexdigest()


def classifications(calls):
    return [{"schema": 1, "call_id": call.id, "record_sha256": digest(call), "judge": JUDGE,
             "judge_flagged": bool(index % 2), "turns": [1] if index % 2 else [], "status": "classified"}
            for index, call in enumerate(call for call in calls.values() if eligible(call))]


def fixture_figures(_tables, out):
    for name in ("paired", "latency", "failures"):
        (out / f"{name}.svg").write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"/>\n')


class ReleaseEvidenceTests(unittest.TestCase):
    def test_unreleased_preview_preserves_tracked_report(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            cases = root / "results/examples"
            atomic_lines(cases / "calls.jsonl", [row("1", {"id": "fixture", "split": "smoke", "type": "single"},
                                                     "v0", "text", 1, origin="fake", purpose="smoke")])
            tracked = root / "results/REPORT.md"
            tracked.write_bytes(b"previous report\n")
            with patch("reports.__main__.figures", fixture_figures):
                self.assertEqual(operation.workbench_report(root), Path(".work/example-report/REPORT.md"))
            self.assertEqual(tracked.read_bytes(), b"previous report\n")
            self.assertTrue((root / ".work/example-report/tables/primary.csv").is_file())

    def test_stage_exact_population_and_regenerate_from_a_clean_clone(self):
        with TemporaryDirectory() as scratch:
            location = Path(scratch).resolve()
            root = location / "source"
            shutil.copytree(ROOT / operation.DEV, root / operation.DEV)
            shutil.copyfile(ROOT / ".gitattributes", root / ".gitattributes")
            pack = load_pack(root / operation.DEV, "dev")
            heldout_hash = "a" * 64
            (root / "battery/FREEZE.md").write_text(
                f"dev_sha256={corpus_digest(root / operation.DEV)}\nheldout_sha256={heldout_hash}\n", encoding="utf-8")
            caps = Caps(input_tokens=20, output_tokens=20, audio_seconds=2, agent_chars=20, wall_seconds=2, request_output=20)
            profile = {"schema": 1, "scenario_schema": 2, "model_id": MODEL_ID, "reasoning_effort": REASONING_EFFORT,
                       "model_nusd_per_token": list(MODEL_RATES[MODEL_ID]), "caps": asdict(caps),
                       "maxima": {key: 0 for key in asdict(caps)}, "readback_decision": {"smokes": 10},
                       "accepted_smokes": {"passed_ten": True, "task_passes": 10, "denominator": 10},
                       "speech_policy": "retain_all_until_match", "reservation_wave_size": None}
            profile["profile_sha256"] = profile_digest(profile)
            atomic_lines(root / PROFILE, [profile])
            git(root, "init", "-q")
            git(root, "add", ".gitattributes", "battery", PROFILE.as_posix())
            git(root, "commit", "-qm", "Fake study fixtures")
            for version in ("v0", "v1"):
                git(root, "tag", f"{version}-frozen")
            frozen = {version: git(root, "rev-parse", f"{version}-frozen") for version in ("v0", "v1")}

            ledger = []

            def reserve(batch, rows, human=False):
                totals = {key: 0 for key in operation.AMOUNTS}
                attempts = 0
                for data in rows:
                    n = 1 if human else data["attempt"]
                    bound = ceiling(data["condition"] != "text", caps=caps)
                    attempts += n
                    totals["llm_nusd"] += n * bound.llm
                    totals["deepgram_nusd"] += n * bound.deepgram
                ledger.append({"batch": batch, "state": "reserved", "attempts": attempts,
                               **totals, **{f"reserved_{key}": value for key, value in totals.items()}})

            local = root / operation.LOCAL
            for ordinal, (version, mode) in enumerate((v, m) for v in ("v0", "v1") for m in ("text", "audio", "serial")):
                batch = f"{ordinal + 100:032x}"
                purpose = "serial" if mode == "serial" else "battery"
                directory = local / f"{purpose}-dev-live-{mode}-{version}"
                transport = {"text": "text", "audio": "direct_pcm", "serial": "browser"}[mode]
                rows = []
                for index, (case, condition, repeat) in enumerate(matrix(pack, mode), 1):
                    data = row(f"{batch}-{index}", case, version, condition, repeat, purpose=purpose, transport=transport)
                    data.update({key: profile[key] for key in ("profile_sha256", "caps", "readback_decision",
                                                               "reasoning_effort", "reservation_wave_size")})
                    data["attempt"] = 2 if index == 1 else 1
                    if mode == "audio" and index == 1:
                        data["audio_path"] = f"audio/{data['call_id']}.wav"
                        record_wav(directory / data["audio_path"])
                    rows.append(data)
                atomic_lines(directory / "calls.jsonl", rows)
                atomic_lines(directory / "attempts.jsonl", [{"job": 0, "attempt": 1, "reason": "TimeoutError"}])
                (directory / ".run.sqlite").write_bytes(b"ignored fixture journal")
                reserve(batch, rows)

            for index, case in enumerate(assignment(pack), 1):
                call_id = f"{index:032x}"
                human = row(call_id, case, "v1", "clean", 1, origin="human", purpose="human", transport="browser")
                directory = local / "human" / call_id
                if index == 1:
                    digest_wav = record_wav(directory / "caller.wav")
                    human.update(audio_path="caller.wav", caller_audio={"file": "caller.wav", "sha256": digest_wav,
                                                                       "samples": 320, "sample_rate": 16_000})
                atomic_lines(directory / "calls.jsonl", [human])
                reserve(f"interactive-voice-{call_id}", [human], human=True)

            # Placeholder call metadata for the existing canonical import reader. No external folder or authored pack.
            placeholders = [{"id": f"placeholder-{i:02}", "type": "single", "split": "heldout"} for i in range(60)]
            batch = f"{200:032x}"
            paired = []
            for index, (case, condition, repeat) in enumerate(paired_jobs(placeholders), 1):
                transport = "text" if condition == "text" else "direct_pcm"
                data = row(f"{batch}-{index}", case, case["_version"], condition, repeat, transport=transport)
                data.update(attempt=1, grade={"passed": None}, termination="infrastructure")
                paired.append(data)
            imported = root / operation.PAIRED
            atomic_lines(imported / "calls.jsonl", paired)
            atomic_lines(imported / "attempts.jsonl", [])
            atomic_lines(imported / "paired-complete.json", [{"schema": 1, "protocol": PROTOCOL, "frozen_commits": frozen,
                         "pack_sha256": heldout_hash, "planned": 1152, "terminal": 1152,
                         "calls_sha256": sha256((imported / "calls.jsonl").read_bytes()).hexdigest()}])
            reserve(batch, paired)
            atomic_lines(root / operation.SPEND, ledger)

            dev_calls = panel_members(read_calls(local), DEV_PANEL)
            claim_fixture = classifications(dev_calls)
            claim_path = local / "dev-labels/claims.jsonl"
            atomic_lines(claim_path, claim_fixture)
            members = population(attach(dev_calls, claim_path))
            votes = [{"call_id": c.id, "judge_flagged": c.data["judge_flagged"],
                      "claimed": c.data["judge_flagged"], "turns": c.data["claim_turns"]} for c in choose(members)]
            atomic_lines(local / operation.LABELS, [{"schema": 1, "seed": SEED, "complete": True, "controls": False,
                         "population_scope": DEV_PANEL, "population_sha256": population_digest(members),
                         "answered": 40, "total": 40, "labels": votes, "comparison": comparison(votes)}])
            (local / "human" / "browser-cache").mkdir()
            (local / "human" / "browser-cache" / "cache.json").write_bytes(b"fixture only")

            expected = {"human-v1": 20, "battery-dev-live-text-v0": 420, "battery-dev-live-audio-v0": 924,
                        "serial-dev-live-serial-v0": 40, "battery-dev-live-text-v1": 420,
                        "battery-dev-live-audio-v1": 924, "serial-dev-live-serial-v1": 40}
            self.assertEqual(operation.stage(root), expected)
            self.assertEqual(operation.stage(root), expected)
            released = root / operation.STUDY
            staged = read_calls(released/"battery-dev-live-text-v0"/"calls.jsonl")
            self.assertEqual({r.data["scenario_schema"] for r in staged.values()},{2})
            self.assertEqual({r.data["calling_from"] for r in staged.values()},{"registered","other"})
            self.assertEqual(len(list(released.rglob("*.wav"))), 3)
            self.assertEqual(len(list(released.rglob("attempts.jsonl"))), 6)
            self.assertEqual(len(list(released.rglob("*.sqlite"))), 0)
            self.assertFalse(any(released.rglob("browser-cache")))

            attempt = local / "battery-dev-live-audio-v0/attempts.jsonl"
            atomic_lines(attempt, [{"job": 0, "attempt": 1, "reason": "OSError"}])
            with self.assertRaisesRegex(ValueError, "Existing evidence differs"):
                operation.stage(root)
            self.assertIn("TimeoutError", (released / "battery-dev-live-audio-v0/attempts.jsonl").read_text())

            claims = {item["call_id"]: item for item in classifications(read_project_calls(root / operation.RELEASED, root))}
            claims.update({item["call_id"]: item for item in claim_fixture})
            atomic_lines(root / operation.CLAIMS, [claims[call_id] for call_id in sorted(claims)])
            git(root, "add", "results/released", operation.CLAIMS.as_posix(), operation.SPEND.as_posix())
            git(root, "commit", "-qm", "Release synthetic exercise")
            clone = location / "clone"
            git(location, "clone", "-q", "--no-hardlinks", str(root), str(clone))
            self.assertFalse((clone / operation.LOCAL).exists())
            raw_before = operation._files(clone / "results")
            rendering = nullcontext() if find_spec("matplotlib") else patch("reports.__main__.figures", fixture_figures)
            with rendering:
                operation.report(clone)
                self.assertEqual(operation.workbench_report(clone), Path("results/REPORT.md"))
            report = clone / ".work/measured-report"
            self.assertIn("Primary estimate pending", (report / "REPORT.md").read_text(encoding="utf-8"))
            self.assertIn("Both planned strata met 18/20", (report / "REPORT.md").read_text(encoding="utf-8"))
            self.assertTrue((report / "tables/sources.csv").is_file())
            tracked = operation._files(clone / "results")
            self.assertEqual({name: tracked[name] for name in raw_before}, raw_before)
            self.assertEqual({name: value for name, value in tracked.items() if name not in raw_before},
                             operation._files(report))


if __name__ == "__main__":
    unittest.main()
