"""Disposable checks using public trace patterns and deterministic WAV fixtures only."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import yaml

from battery.audio.cache import FakeCallerSpeech, OpenAICallerSpeech, SpeechCache
from battery.scenario import load_scenario
from fresh_study import custody


FIXTURE_RUNTIME = {
    "worker_runtime_sha256": "a" * 64,
    "worker_enrollment_sha256": "b" * 64,
    "controller_sha256": "c" * 64,
    "cap_proposal_sha256": custody.CAP_PROPOSAL_SHA256,
}


def greeting_handoff_fixture():
    source = custody.ROOT / "battery/scenarios/smoke/smoke-refusal-specialist-without-account-access.yaml"
    case = yaml.safe_load(source.read_bytes())
    case["nodes"]["t2"]["say"] = "Hi, could you connect me to a human about a replacement?"
    return case


def fixture_packs(directory):
    root = custody.ROOT / "battery/scenarios"
    policy = yaml.safe_load((root / "smoke/smoke-policy-retrieve-emi-fee-policy.yaml").read_bytes())
    change = yaml.safe_load((root / "dev/dev-single-spread-maple-purchase.yaml").read_bytes())
    handoff = greeting_handoff_fixture()
    directories, packs = [], []
    for number, (namespace, _) in enumerate(custody.LAYOUT, 1):
        folder = directory / f"fixture-pack-{number}"
        folder.mkdir()
        cases = []
        for kind, count in custody.PACK_COUNTS.items():
            for i in range(count):
                template = {"single": change, "refusal": handoff}.get(kind, policy) if i == 0 else policy
                case = deepcopy(template)
                case.update(id=f"{namespace}fixture-{len(cases) + 1:02d}", split="heldout", type=kind,
                            language="hi-en" if kind == "hinglish" else "en")
                node = case["nodes"][case["start"]]
                node["say"] = f"Disposable fixture {number} {len(cases) + 1}. {node['say']}"
                (folder / (case["id"] + ".yaml")).write_text(yaml.safe_dump(case, sort_keys=False), encoding="utf-8")
                cases.append(case)
        directories.append(folder)
        packs.append(tuple(cases))
    return tuple(directories), tuple(packs)


class FreshClarificationTest(unittest.TestCase):
    def setUp(self):
        self.case = load_scenario(custody.ROOT / "battery/scenarios/smoke/smoke-single-ambiguous-card-clarified.yaml")

    def test_perfect_rehearsal_exercises_uncued_fallback_and_rejects_broken_alternate(self):
        intact = deepcopy(self.case)
        runner = custody.text_call
        normal, _ = runner(self.case, {}, "perfect")
        self.assertTrue(normal["grade"]["passed"])
        self.assertIn({"from": "t1", "route": "branch", "to": "t2", "matched": "ending"}, normal["branches"])
        records = []

        def record_trial(case, meta, service):
            record, cost = runner(case, meta, service)
            records.append(record)
            return record, cost

        with patch.object(custody, "text_call", side_effect=record_trial):
            self.assertEqual(list(custody._clarification_failures(self.case, normal)), [])
        fallback, = records
        self.assertIn({"from": "t1", "route": "fallback", "to": "t3", "matched": ""}, fallback["branches"])
        self.assertTrue(fallback["grade"]["passed"])
        self.assertEqual(self.case, intact)

        broken = deepcopy(self.case)
        broken["nodes"]["t1"]["reply"] = "Which card do you mean?"
        del broken["nodes"]["t2"]["control"]
        normal, _ = runner(broken, {}, "perfect")
        self.assertTrue(normal["grade"]["passed"])
        issue, = custody._clarification_failures(broken, normal)
        self.assertEqual((issue["from"], issue["route"], issue["to"]), ("t1", "branch", "t2"))
        self.assertEqual(issue["reason"], "The chosen route failed the standard grade")
        self.assertTrue(issue["checks"])

    def test_dialogue_digest_is_insensitive_to_yaml_node_map_order(self):
        shuffled = {**self.case, "nodes": dict(reversed(list(self.case["nodes"].items())))}
        self.assertEqual(custody._dialogue_digest(self.case), custody._dialogue_digest(shuffled))
        changed = deepcopy(shuffled)
        changed["nodes"]["t1"]["next"] = "t2"
        self.assertNotEqual(custody._dialogue_digest(self.case), custody._dialogue_digest(changed))

    def test_normal_alternate_and_inactivity_keep_independent_dual_scores(self):
        case = deepcopy(self.case)
        case["nodes"]["t4"]["next"] = "t5"
        case["nodes"]["t5"] = {"say": "Hi, could you connect me to a human?", "intent": "request",
                               "control": [{"name": "handoff_to_human", "args": {"reason": "Follow-up on the missing card"}}]}
        case["expected"]["forbidden"] = [rule for rule in case["expected"]["forbidden"] if rule["name"] != "handoff_to_human"]
        case["expected"]["required"].append({"name": "handoff_to_human", "args": {"reason": "*"}, "returns": {"code": "handoff_queued"}})
        raw, _ = custody.text_call(case, {}, "perfect")
        self.assertEqual(raw["grade"]["reason"], "handoff_consent")

        counts, issues = custody.rehearse_pack((("greeting-fixture.yaml", case),), 1)
        self.assertEqual(issues, [])
        for control in ("perfect", "alternate", "inactivity"):
            self.assertEqual(counts["original"][control], {"passed": 0, "graded": 1, "total": 1})
            expected = 0 if control == "inactivity" else 1
            self.assertEqual(counts["corrected"][control], {"passed": expected, "graded": 1, "total": 1})

        case["expected"]["forbidden"].append({"name": "verify_identity", "args": {}})
        counts, issues = custody.rehearse_pack((("retained-failure-fixture.yaml", case),), 1)
        self.assertEqual(counts["corrected"]["perfect"]["passed"], 0)
        self.assertEqual(counts["corrected"]["alternate"]["passed"], 0)
        self.assertTrue(any(issue.get("service") == "perfect" and "forbidden" in issue["reason"] for issue in issues))
        self.assertTrue(any(issue.get("service") == "clarification_rehearsal" for issue in issues))


class FreshCustodyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory(prefix="custody-fixture-")
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.pack_dirs, cls.pack_scripts = fixture_packs(root)
        cls.cache = root / "fixture-cache"
        cache = SpeechCache(cls.cache)
        for request in custody.caller_requests(cls.pack_scripts).values():
            cache.get_or_create(request)
        cls.public = {split: custody.load_pack(custody.ROOT / "battery/scenarios" / split, split) for split in ("dev", "smoke")}

    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory(prefix="custody-restart-")))
        self.output = tmp / "dry-journal"
        self.note = tmp / "fixture-note.json"
        # The lattice uses real YAML, bank controls and cache reads. Repeated public
        # fixture tasks are intentionally not author-quality coverage examples.
        self.enterContext(patch("runner.packaudit.resolution_errors", return_value=[]))
        self.enterContext(patch.object(custody, "load_pack", side_effect=lambda _, split: self.public[split]))
        self.runtime = self.enterContext(patch.object(custody, "_runtime", return_value=FIXTURE_RUNTIME))
        self.enterContext(patch.object(OpenAICallerSpeech, "__init__", side_effect=AssertionError("Provider access during a dry restart")))

    def invoke(self, action, *, packs=None, expected_code=0):
        packs = self.pack_dirs if packs is None else packs
        args = [action, "--packs", *map(str, packs), "--cache", str(self.cache), "--output", str(self.output),
                "--purpose", "caller_synthesis"]
        if action != "inspect":
            args += ["--validation", str(self.note)]
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(custody.main(args), expected_code, stderr.getvalue())
        raw = stdout.getvalue() if expected_code == 0 else stderr.getvalue()
        self.assertNotIn("fresh-a-fixture", raw)
        self.assertNotIn(str(self.cache), raw)
        return json.loads(raw)

    def accept_fixture(self):
        observed = self.invoke("inspect")
        document = {key: observed[key] for key in custody.VALIDATION_FIELDS}
        custody.atomic_lines(self.note, [{**document, "accepted": True, "review_sha256": "f" * 64}])
        return observed

    def test_disposable_start_restart_replays_all_1920_ordinals_once(self):
        inspected = self.accept_fixture()
        self.assertEqual(inspected["controls"], [[60, 1, 0]] * 4)
        first = self.invoke("start")
        self.assertEqual(first["dry_assignments_completed"], 148)
        self.assertFalse((self.output / "restart-receipt.json").exists())
        finished = self.invoke("resume")
        self.assertEqual(finished["dry_assignments_completed"], 1920)
        receipt = custody.load_receipt(self.output / "restart-receipt.json")
        self.assertEqual(receipt.receipt_sha256, finished["receipt_sha256"])
        self.assertEqual(receipt.study_sha256, inspected["study_sha256"])
        self.assertEqual(receipt.caller_wav_sha256, ())
        self.assertEqual(tuple(slot.slot for slot in receipt.slots), tuple(range(1, 1921)))
        self.assertEqual(tuple(slot.repeat for slot in receipt.wave(957, 4)), (1,) * 4)
        self.assertEqual(tuple(slot.repeat for slot in receipt.wave(961, 4)), (2,) * 4)
        for first_slot, count in ((1, 3), (145, 8), (957, 8), (1921, 4)):
            with self.subTest(first_slot=first_slot, count=count), self.assertRaisesRegex(ValueError, "whole quartets"):
                receipt.wave(first_slot, count)
        with self.assertRaisesRegex(ValueError, "final caller WAV roster"):
            replace(receipt, purpose="conversations").verify()
        checkpoint = self.output / "dry-checkpoint.json"
        before = checkpoint.read_bytes()
        self.assertEqual(self.invoke("resume"), finished)
        self.assertEqual(checkpoint.read_bytes(), before)

    def test_resume_rejects_mutated_script_wav_pin_extra_file_and_swapped_pack(self):
        self.accept_fixture()
        self.invoke("start")
        checkpoint = self.output / "dry-checkpoint.json"
        before = checkpoint.read_bytes()

        script = next(self.pack_dirs[0].glob("*.yaml"))
        raw = script.read_bytes()
        try:
            script.write_bytes(raw + b"\n# raw bytes changed after approval\n")
            self.assertEqual(self.invoke("resume", expected_code=2)["status"], "rejected")
        finally:
            script.write_bytes(raw)

        asset = next(self.cache.glob("*.zip"))
        raw = asset.read_bytes()
        with ZipFile(asset) as archived:
            wav, manifest = archived.read("original.wav"), archived.read("manifest.json")
        try:
            with ZipFile(asset, "w") as replacement:
                replacement.writestr("original.wav", wav[:-1] + bytes((wav[-1] ^ 1,)))
                replacement.writestr("manifest.json", manifest)
            self.assertEqual(self.invoke("resume", expected_code=2)["error_type"], "SpeechError")
        finally:
            asset.write_bytes(raw)

        with patch.object(self.runtime, "return_value", {**FIXTURE_RUNTIME, "controller_sha256": "d" * 64}):
            self.assertEqual(self.invoke("resume", expected_code=2)["status"], "rejected")

        extra = self.pack_dirs[2] / "fixture-extra.yaml"
        try:
            extra.write_bytes(raw[:8])
            self.assertEqual(self.invoke("resume", expected_code=2)["status"], "rejected")
        finally:
            extra.unlink(missing_ok=True)

        a, b, c, d = self.pack_dirs
        rejected = self.invoke("resume", packs=(b, a, c, d), expected_code=2)
        self.assertIn("namespace", rejected["reason"])
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertFalse((self.output / "restart-receipt.json").exists())

    def test_persisted_partial_wave_is_retained_and_never_reclaimed(self):
        self.accept_fixture()
        with patch.object(custody, "_complete_wave", side_effect=RuntimeError("disposable process stop")):
            self.assertEqual(self.invoke("start", expected_code=2)["error_type"], "RuntimeError")
        checkpoint = self.output / "dry-checkpoint.json"
        before = checkpoint.read_bytes()
        self.assertTrue(custody._read_json(checkpoint)["pending"])
        with patch.object(custody, "_claim_wave", side_effect=AssertionError("Do not claim a pending wave again")) as claim:
            self.assertIn("cannot dispatch again", self.invoke("resume", expected_code=2)["reason"])
            self.assertIn("cannot dispatch again", self.invoke("start", expected_code=2)["reason"])
        claim.assert_not_called()
        self.assertEqual(checkpoint.read_bytes(), before)

    def test_conversation_cache_binds_each_paid_key_to_its_wav(self):
        packs = ((self.pack_scripts[0][0],),)
        snapshot = custody.PackSnapshot(packs, (), (), ())
        with self.assertRaisesRegex(ValueError, "missing or extra assets"):
            custody.inspect_audio(snapshot, self.cache, "conversations")
        cache = SpeechCache(self.output, custody.CachedOpenAIVoice())
        requests = custody.caller_requests(packs)
        fixture = FakeCallerSpeech()
        expected = {}
        for number, (key, request) in enumerate(requests.items(), 1):
            wav, _ = fixture.synthesize(request.identity(fixture))
            provider_receipt = {"request_id": f"fixture-request-{number}", "reservation_ticket": f"tts-{number:032x}",
                                "returned_model": "tts-1"}
            with patch.object(cache.provider, "synthesize", return_value=(wav, provider_receipt)):
                asset = cache.get_or_create(request)
            expected[key] = asset.manifest["wav_sha256"]
        result = custody.inspect_audio(snapshot, self.output, "conversations")
        self.assertEqual(result.caller_wav_sha256, tuple(expected.items()))
        self.assertEqual(result.asset_count, len(expected))
