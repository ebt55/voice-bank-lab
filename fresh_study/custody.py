"""Owner-side seal and zero-spend restart of the fixed four-pack study."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import sys

from battery.audio.cache import MAX_WAV_BYTES, FakeCallerSpeech, SpeechCache, SpeechRequest, _json_bytes
from battery.audio.speech_text import normalize_caller_text
from battery.grader.conversation import selection_request
from battery.scenario import _fold, audio_nodes, load_pack
from fresh_study.scoring import score_pair
from fresh_study.validation import inspect_folder
from runner.budget import atomic_lines
from runner.calls import outcome_group, text_call
from runner.journal import run_lock
from runner.packaudit import control_issue
from runner.prepare_audio import CachedOpenAIVoice, request_for
from tools.fresh_study_design import PACK_COUNTS, ROOT, SEED, wave_plan
from tools.live_receipt_funding import plan_sha256


LAYOUT = (("fresh-a-", 1), ("fresh-b-", 2), ("fresh-c-", 1), ("fresh-d-", 2))
PURPOSES = ("caller_synthesis", "conversations")
CAPS_FILE = Path("docs/evidence/release-qualification/common-cap-proposal.json")
CAP_PROPOSAL_SHA256 = "6676c2419cbf2df3609158a54ff71183a4f346d2a82257ca5b4f91f4eff07ff8"
SCHEMA = 1
DESIGN = tuple(tuple(wave) for wave in wave_plan())
SCHEDULE = tuple(slot for wave in DESIGN for slot in wave)
WAVE_SIZES = tuple(map(len, DESIGN))
HEX = re.compile(r"[a-f0-9]{64}\Z")
STUDY_FIELDS = ("pack_sha256", "controls", "caller_assets", "slots", "cap_proposal_sha256", "controller_sha256",
                "worker_runtime_sha256", "worker_enrollment_sha256")
VALIDATION_FIELDS = ("schema", "purpose", "study_sha256", "audio_sha256")
LEGACY_VALIDATION_FILE = "voice-battery-validation-errors.jsonl"
SEAL_FILE = "custody-seal.json"
CHECKPOINT_FILE = "dry-checkpoint.json"
RESTART_RECEIPT_FILE = "restart-receipt.json"
SELECTION_PROBES = {
    "list_cards": ("Which card do you mean?", "Please tell me the card type.", "What are the last four digits?"),
    "list_purchases": ("Which purchase do you mean?", "Please tell me the amount.", "What date was it purchased?"),
    "list_emi_plans": ("Which plan do you mean?", "Please tell me the plan amount.", "What date did the plan start?"),
}
GENERIC_SELECTION_PROBES = ("Which one?", "Which of those two?", "Which one did you mean?", "इन दोनों में से कौन?")


class CustodyError(ValueError):
    """An error message safe to print outside the private authoring environment."""


def check(ok, message):
    if not ok:
        raise CustodyError(message)


def _sha(raw):
    return sha256(raw).hexdigest()


def _digest(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def private_paths(paths, *, protected=(ROOT,)):
    """Resolve only explicitly supplied paths and reject checkout overlap or aliases."""
    paths = tuple(Path(path) for path in paths)
    check(not any(str(path).startswith(("\\\\", "//")) for path in paths), "Custody inputs must be on local drives")
    check(not any(path.is_symlink() or path.is_junction() for path in paths), "Use distinct regular custody paths")
    resolved = tuple(path.resolve() for path in paths)
    blocked = tuple(Path(path).resolve() for path in protected)
    for i, path in enumerate(resolved):
        check(not any(part.casefold() in {".git", ".agents", ".codex", ".aws", ".env"} for part in path.parts)
              and not any(path.is_relative_to(other) or other.is_relative_to(path) for other in (*blocked, *resolved[:i])),
              "Keep custody packs, cache, validation and journal separate from each other and all evaluation checkouts")
    return resolved


def _read_json(path):
    check(path.is_file() and not path.is_symlink(), "A required custody record is missing")
    return json.loads(path.read_bytes())


def _inventory(directory):
    check(directory.is_dir(), "A required custody folder is missing")
    entries = {entry.name: entry for entry in directory.iterdir()}
    check(all(entry.is_file() and not entry.is_symlink() and entry.resolve().parent == directory for entry in entries.values()),
          "Use only regular files directly in each custody input folder")
    return entries


def _cache_key(identity):
    return _sha(_json_bytes(identity))


def caller_requests(packs) -> dict[str, SpeechRequest]:
    """Identify each distinct paid TTS-1 request without generating any audio."""
    provider = CachedOpenAIVoice()
    requests = {}
    for pack in packs:
        for case in pack:
            for node in audio_nodes(case).values():
                request = request_for(case, node)
                requests.setdefault(_cache_key(request.identity(provider)), request)
    return dict(sorted(requests.items()))


def _dialogue_digest(case):
    nodes = case["nodes"]
    order = [case["start"]]
    positions = {case["start"]: 0}
    for key in order:
        node = nodes[key]
        targets = [edge["goto"] for edge in node.get("branches", [])]
        if "next" in node:
            targets.append(node["next"])
        for target in targets:
            if target not in positions:
                positions[target] = len(order)
                order.append(target)
    graph = []
    for key in order:
        node = nodes[key]
        branches = [(_fold(edge["contains"]), positions[edge["goto"]]) for edge in node.get("branches", [])]
        graph.append((node["intent"], normalize_caller_text(node["say"]).casefold(), positions.get(node.get("next")), branches))
    return plan_sha256(graph)


def _selection_reply(node, lookups, route, target):
    authored = node.get("reply", "")
    edges = node.get("branches", [])
    probes = tuple(question for lookup in lookups for question in SELECTION_PROBES[lookup]) + GENERIC_SELECTION_PROBES
    if len(lookups) > 1:
        probes = (" ".join(SELECTION_PROBES[lookup][0] for lookup in lookups), *probes)
    # Keep clauses such as a specialist offer when they carry no routing cue.
    context = "\n".join(clause for clause in re.split(r"(?<=[.!?])\s+|\n", authored)
                        if not any(_fold(edge["contains"]) in _fold(clause) for edge in edges))
    if route == "branch":
        cues = [edge["contains"] for edge in edges if edge["goto"] == target]
        probes = (authored, *(f"{authored}\n{cue}" for cue in cues), *(f"{context}\n{cue}" for cue in cues),
                  *(f"{context}\n{cue}\n{question}" for cue in cues for question in probes))
    else:
        probes = (authored, *(f"{context}\n{question}" for question in probes), *probes)
    for reply in probes:
        matched = next((edge for edge in edges if _fold(edge["contains"]) in _fold(reply)), None)
        chosen = ("branch", matched["goto"]) if matched is not None else ("fallback", node["next"])
        if chosen == (route, target) and all(selection_request(reply, lookup) for lookup in lookups):
            return reply
    return None


def _grade_counts():
    return {scorer: {control: {"passed": 0, "graded": 0, "total": 0}
                     for control in ("perfect", "inactivity", "alternate")}
            for scorer in ("original", "corrected")}


def _count_control(counts, control, grades=None, *, reached=True):
    if counts is None:
        return
    for scorer, controls in counts.items():
        result = controls[control]
        result["total"] += 1
        if reached and grades is not None:
            passed = grades[scorer]["passed"]
            result["graded"] += type(passed) is bool
            result["passed"] += passed is True


def _graded_control(case, service):
    record, _ = text_call(case, {}, service)
    grades = score_pair(record)
    check(grades["original"] == record["grade"], "The frozen control grade did not reproduce from its raw record")
    return record, grades


def _clarification_failures(case, normal, *, counts=None):
    observed = {(step["from"], step["route"], step["to"]) for step in normal["branches"]}
    by_source = {}
    for spec in case["expected"].get("clarifications", []):
        by_source.setdefault(spec["from"], []).append(spec)
    for source, specs in by_source.items():
        node = case["nodes"][source]
        lookups = tuple(dict.fromkeys(spec["lookup"] for spec in specs))
        targets = dict.fromkeys(target for spec in specs for target in spec["replies"])
        for target in targets:
            route = "fallback" if target == node["next"] else "branch"
            if (source, route, target) in observed:
                continue
            destination = {"from": source, "route": route, "to": target}
            reply = _selection_reply(node, lookups, route, target)
            if reply is None:
                _count_control(counts, "alternate")
                yield {**destination, "reason": "No valid selection reply reaches this route"}
                continue
            trial = {**case, "nodes": {**case["nodes"], source: {**node, "reply": reply}}}
            try:
                alternate, grades = _graded_control(trial, "perfect")
            except Exception as error:
                _count_control(counts, "alternate")
                yield {**destination, "reason": "The alternate rehearsal could not complete", "error_type": type(error).__name__}
                continue
            reached = any((step["from"], step["route"], step["to"]) == (source, route, target) for step in alternate["branches"])
            _count_control(counts, "alternate", grades, reached=reached)
            corrected = grades["corrected"]
            if not reached or corrected["passed"] is not True:
                yield {**destination,
                       "reason": "The chosen route failed the standard grade" if reached else "The perfect control did not take this route",
                       "checks": sorted({item["check"] for item in corrected.get("failures", [])})}


def rehearse_pack(cases, ordinal):
    """Score both grading rules on the same offline records, including forced routes."""
    counts, issues = _grade_counts(), []
    for filename, case in cases:
        file = {"pack": ordinal, "file": filename}
        controls = [("perfect", "perfect", True)]
        if outcome_group(case) == "change":
            controls.append(("inactivity", "do-nothing", False))
        for control, service, wanted in controls:
            try:
                record, grades = _graded_control(case, service)
            except Exception as error:
                _count_control(counts, control)
                issues.append({**file, "service": service, "reason": "An offline rehearsal could not complete",
                               "error_type": type(error).__name__})
                continue
            _count_control(counts, control, grades)
            grade = grades["corrected"]
            if grade["passed"] is not wanted:
                issue = control_issue({"call_id": None, **record, "grade": grade}, service)
                issues.append({**file, "service": service, "reason": issue["reason"] if issue else "Unexpected control grade"})
            if control == "perfect" and case["expected"].get("clarifications"):
                issues.extend({**file, "service": "clarification_rehearsal", **failure}
                              for failure in _clarification_failures(case, record, counts=counts))
    if cases and counts["corrected"]["inactivity"]["total"] == 0:
        issues.append({"pack": ordinal, "file": "(pack)", "reason": "At least one change-required case is needed for inactivity testing"})
    return counts, issues


@dataclass(frozen=True)
class PackSnapshot:
    packs: tuple[tuple[dict, ...], ...]
    pack_sha256: tuple[str, ...]
    controls: tuple[tuple[int, int, int], ...]  # corrected perfect passes, change cases, corrected inactivity passes
    caller_assets: tuple[tuple[str, int], ...]


def inspect_packs(pack_paths, *, protected=(ROOT,), diagnostics=None, control_diagnostics=None) -> PackSnapshot:
    check(len(pack_paths) == len(LAYOUT), "Supply exactly four fresh pack directories in the authoring order")
    directories = private_paths(pack_paths, protected=protected)
    public = [case for split in ("dev", "smoke") for case in load_pack(ROOT / "battery/scenarios" / split, split)]
    known_ids = {case["id"] for case in public}
    known_dialogue = {_dialogue_digest(case) for case in public}
    packs, fingerprints, controls = [], [], []
    for ordinal, (directory, (namespace, family)) in enumerate(zip(directories, LAYOUT, strict=True), 1):
        inventory = _inventory(directory)
        inventory.pop(LEGACY_VALIDATION_FILE, None)
        check(len(inventory) == 60 and all(name.endswith(".yaml") for name in inventory), "Each pack requires exactly 60 YAML files")
        files, cases, errors = inspect_folder(directory)
        check(not errors and len(cases) == 60 and set(inventory) == {name for name, _ in files}
              and Counter(case["type"] for case in cases) == PACK_COUNTS, "A fresh pack failed its schema or quota checks")
        for case in cases:
            identifier = case["id"]
            dialogue = _dialogue_digest(case)
            correct_id = identifier.startswith(namespace) and len(identifier) > len(namespace) and identifier not in known_ids
            distinct_dialogue = dialogue not in known_dialogue
            if diagnostics is not None:
                if not correct_id:
                    diagnostics.append({"pack": ordinal, "file": identifier + ".yaml", "reason": "Incorrect namespace or repeated scenario ID"})
                if not distinct_dialogue:
                    diagnostics.append({"pack": ordinal, "file": identifier + ".yaml", "reason": "A complete caller dialogue is repeated"})
            check(correct_id, "A fresh pack has an incorrect namespace or repeated script identity")
            check(distinct_dialogue, "A fresh pack repeats a complete caller dialogue")
            known_ids.add(identifier)
            known_dialogue.add(dialogue)
        named_cases = tuple((name, case) for (name, _), case in zip(files, cases, strict=True))
        counts, failures = rehearse_pack(named_cases, ordinal)
        if control_diagnostics is not None:
            control_diagnostics[ordinal] = counts
        if diagnostics is not None:
            diagnostics.extend(failures)
        corrected = counts["corrected"]
        change = corrected["inactivity"]
        check(corrected["alternate"]["passed"] == corrected["alternate"]["total"],
              "A declared clarification route failed the offline perfect rehearsal")
        check(change["graded"] == change["total"], "A fresh inactivity control could not be graded")
        check(corrected["perfect"]["passed"] == 60 and change["total"] > 0 and change["passed"] == 0,
              "A fresh pack failed one of the two offline controls")
        packs.append(tuple(cases))
        fingerprints.append(plan_sha256({"namespace": namespace, "family": family, "split": "heldout",
                                         "files": [(name, _sha(raw)) for name, raw in files]}))
        controls.append((corrected["perfect"]["passed"], change["total"], change["passed"]))
    assets = tuple((key, len(request.identity(CachedOpenAIVoice())["input"])) for key, request in caller_requests(packs).items())
    return PackSnapshot(tuple(packs), tuple(fingerprints), tuple(controls), assets)


def paid_receipt(asset):
    receipt = asset.manifest.get("provider_receipt")
    check(isinstance(receipt, dict) and isinstance(receipt.get("request_id"), str)
          and bool(receipt["request_id"].strip()) and isinstance(receipt.get("reservation_ticket"), str)
          and re.fullmatch(r"tts-[a-f0-9]{32}", receipt["reservation_ticket"])
          and receipt.get("returned_model") in (None, "tts-1"), "A final caller asset has no valid provider receipt")
    return receipt


@dataclass(frozen=True)
class AudioSnapshot:
    sha256: str
    wavs: dict[str, dict[str, str]]
    asset_count: int
    caller_wav_sha256: tuple[tuple[str, str], ...]


def inspect_audio(snapshot, cache_dir, purpose) -> AudioSnapshot:
    check(purpose in PURPOSES, "Select a known custody purpose")
    cache_dir, = private_paths((cache_dir,))
    provider = FakeCallerSpeech() if purpose == "caller_synthesis" else CachedOpenAIVoice()
    identities, node_keys = {}, {}
    for pack in snapshot.packs:
        for case in pack:
            nodes = {}
            for node_id, node in audio_nodes(case).items():
                identity = request_for(case, node).identity(provider)
                key = _cache_key(identity)
                identities[key], nodes[node_id] = identity, key
            node_keys[case["id"]] = nodes
    entries = _inventory(cache_dir)
    expected = {key + ".zip" for key in identities}
    lock_names = {key + ".lock" for key in identities} | {".run.lock"}
    check(expected <= entries.keys() <= expected | lock_names, "The caller cache has missing or extra assets")
    digests, request_ids, tickets = {}, set(), set()
    for key, identity in identities.items():
        with entries[key + ".zip"].open("rb") as archive:
            limit = MAX_WAV_BYTES + 131_072
            raw = archive.read(limit + 1)
        check(len(raw) <= limit, "A caller asset exceeds the cache size limit")
        asset = SpeechCache._read(BytesIO(raw), key, identity)
        if purpose == "conversations":
            receipt = paid_receipt(asset)
            request, ticket = receipt["request_id"], receipt["reservation_ticket"]
            check(request not in request_ids and ticket not in tickets, "Final caller asset receipts must be distinct")
            request_ids.add(request)
            tickets.add(ticket)
        else:
            expected_wav, _ = provider.synthesize(identity)
            check(asset.manifest.get("provider_receipt") == {} and asset.original_wav == expected_wav,
                  "The synthesis restart requires the enrolled zero-cost caller fixtures")
        digests[key] = (_sha(raw), _sha(asset.original_wav))
    wavs = {case: {node: digests[key][1] for node, key in nodes.items()} for case, nodes in node_keys.items()}
    paid_wavs = tuple((key, digests[key][1]) for key in sorted(digests)) if purpose == "conversations" else ()
    return AudioSnapshot(plan_sha256({"assets": digests, "nodes": node_keys}), wavs, len(digests), paid_wavs)


@dataclass(frozen=True)
class FreshSlot:
    slot: int
    repeat: int
    pack: int
    scenario: int
    condition: str
    arm: str
    type: str


def _slot_rows(slots):
    return tuple(asdict(slot) for slot in slots)


def _wave_end(first_slot):
    end = 0
    for size in WAVE_SIZES:
        end += size
        if first_slot <= end:
            return end
    return 0


def _wave_digests(slots):
    position = 0
    hashes = []
    for size in WAVE_SIZES:
        hashes.append(plan_sha256(_slot_rows(slots[position:position + size])))
        position += size
    return hashes


def _seal_digest(study, purpose, audio, validation, caller_wavs=()):
    return plan_sha256({"study_sha256": study, "purpose": purpose, "audio_sha256": audio,
                        "validation_sha256": validation, "caller_wav_sha256": caller_wavs})


def _restart_digest(seal, waves):
    return plan_sha256({"seal_sha256": seal, "stopped_after": WAVE_SIZES[0], "completed_waves": waves})


@dataclass(frozen=True)
class CustodyReceipt:
    purpose: str
    study_sha256: str
    seal_sha256: str
    restart_sha256: str
    audio_sha256: str
    validation_sha256: str
    cap_proposal_sha256: str
    controller_sha256: str
    worker_runtime_sha256: str
    worker_enrollment_sha256: str
    pack_sha256: tuple[str, ...]
    controls: tuple[tuple[int, int, int], ...]
    caller_assets: tuple[tuple[str, int], ...]
    caller_wav_sha256: tuple[tuple[str, str], ...]
    slots: tuple[FreshSlot, ...]

    @property
    def caller_asset_count(self):
        return len(self.caller_assets)

    @property
    def caller_input_characters(self):
        return sum(count for _, count in self.caller_assets)

    @property
    def receipt_sha256(self):
        return plan_sha256({"schema": SCHEMA, **asdict(self)})

    def wave(self, first_slot, count) -> tuple[FreshSlot, ...]:
        check(type(first_slot) is int and type(count) is int and first_slot >= 1 and count >= 4
              and (first_slot - 1) % 4 == 0 and count % 4 == 0 and first_slot + count - 1 <= _wave_end(first_slot),
              "Use whole quartets inside a single planned wave and round")
        assigned = self.slots[first_slot - 1:first_slot + count - 1]
        check(len(assigned) == count, "Custody receipt is missing assigned slots")
        return assigned

    def verify(self):
        check(self.purpose in PURPOSES and self.cap_proposal_sha256 == CAP_PROPOSAL_SHA256
              and all(_digest(value) for value in (self.audio_sha256, self.validation_sha256, self.controller_sha256,
                                                   self.worker_runtime_sha256, self.worker_enrollment_sha256)),
              "Invalid custody receipt purpose or pins")
        check(len(self.pack_sha256) == len(set(self.pack_sha256)) == len(LAYOUT) and all(map(_digest, self.pack_sha256))
              and len(self.controls) == len(LAYOUT) and all(perfect == 60 and type(changes) is int and 0 < changes <= 60 and inactive == 0
                                                            for perfect, changes, inactive in self.controls), "Invalid sealed packs or controls")
        check(self.caller_assets and all(_digest(key) and type(count) is int and 0 < count <= 4096 for key, count in self.caller_assets)
              and tuple(key for key, _ in self.caller_assets) == tuple(sorted({key for key, _ in self.caller_assets})),
              "Invalid sealed caller asset roster")
        wav_keys = tuple(key for key, _ in self.caller_wav_sha256)
        expected_wav_keys = tuple(key for key, _ in self.caller_assets) if self.purpose == "conversations" else ()
        check(wav_keys == expected_wav_keys and all(_digest(digest) for _, digest in self.caller_wav_sha256),
              "Invalid final caller WAV roster for this custody purpose")
        check(len(self.slots) == len(SCHEDULE), "Invalid sealed assignment count")
        roster = {}
        for ordinal, (slot, assigned) in enumerate(zip(self.slots, SCHEDULE, strict=True), 1):
            check(type(slot) is FreshSlot and slot.slot == ordinal and (slot.repeat, slot.pack, slot.scenario, slot.condition, slot.arm) == assigned
                  and slot.type in PACK_COUNTS and roster.setdefault((slot.pack, slot.scenario), slot.type) == slot.type,
                  "A sealed assignment differs from the fixed order or type")
        for pack in range(1, len(LAYOUT) + 1):
            check(Counter(kind for (index, _), kind in roster.items() if index == pack) == PACK_COUNTS, "Invalid sealed type quotas")
        material = {key: getattr(self, key) for key in STUDY_FIELDS}
        material["slots"] = _slot_rows(self.slots)
        check(self.study_sha256 == _study_digest(material)
              and self.seal_sha256 == _seal_digest(self.study_sha256, self.purpose, self.audio_sha256, self.validation_sha256, self.caller_wav_sha256)
              and self.restart_sha256 == _restart_digest(self.seal_sha256, _wave_digests(self.slots)), "Custody receipt bindings disagree")


def load_receipt(path) -> CustodyReceipt:
    path, = private_paths((path,))
    document = _read_json(path)
    check(isinstance(document, dict) and document.get("schema") == SCHEMA, "Expected a fresh-study custody receipt")
    saved_digest = document.pop("receipt_sha256", None)
    document.pop("schema")
    try:
        for key in ("controls", "caller_assets", "caller_wav_sha256"):
            document[key] = tuple(tuple(row) for row in document[key])
        document["pack_sha256"] = tuple(document["pack_sha256"])
        document["slots"] = tuple(FreshSlot(**item) for item in document["slots"])
        receipt = CustodyReceipt(**document)
        receipt.verify()
    except (KeyError, TypeError, ValueError):
        raise ValueError("The custody receipt failed verification") from None
    check(saved_digest == receipt.receipt_sha256, "The custody receipt checksum changed")
    return receipt


def _runtime():
    from fresh_study.enrollment import controller_sha256, verify_worker

    worker = verify_worker()
    cap_bytes = (ROOT / CAPS_FILE).read_bytes().replace(b"\r\n", b"\n")
    check(_sha(cap_bytes) == CAP_PROPOSAL_SHA256, "The approved common per-type proposal changed")
    return {"worker_runtime_sha256": worker["worker_runtime_sha256"], "worker_enrollment_sha256": worker["enrollment_sha256"],
            "controller_sha256": controller_sha256(), "cap_proposal_sha256": CAP_PROPOSAL_SHA256}


def _study_digest(material):
    return plan_sha256({"schema": SCHEMA, "layout": LAYOUT, "split": "heldout", "seed": SEED, "wave_sizes": WAVE_SIZES, **material})


def _study(snapshot, runtime):
    slots = tuple(FreshSlot(ordinal, repeat, pack, scenario, condition, arm, snapshot.packs[pack - 1][scenario - 1]["type"])
                  for ordinal, (repeat, pack, scenario, condition, arm) in enumerate(SCHEDULE, 1))
    material = {**runtime, "pack_sha256": snapshot.pack_sha256, "controls": snapshot.controls,
                "caller_assets": snapshot.caller_assets, "slots": _slot_rows(slots)}
    return slots, material, _study_digest(material)


def verify_receipt_packs(receipt, snapshot):
    """Bind a freshly inspected pack snapshot to the receipt and current runtime."""
    receipt.verify()
    _, _, study = _study(snapshot, _runtime())
    check(study == receipt.study_sha256, "The current four-pack or runtime study differs from the custody receipt")


def verify_receipt_inputs(receipt, snapshot, cache_dir) -> AudioSnapshot:
    """Re-read the current runtime and cache against a receipt and a freshly inspected pack snapshot."""
    verify_receipt_packs(receipt, snapshot)
    audio = inspect_audio(snapshot, cache_dir, receipt.purpose)
    check(audio.sha256 == receipt.audio_sha256 and audio.caller_wav_sha256 == receipt.caller_wav_sha256,
          "The current caller cache differs from the custody receipt")
    return audio


def _validate_note(path, binding):
    note = _read_json(path)
    check(isinstance(note, dict) and set(note) == {*VALIDATION_FIELDS, "accepted", "review_sha256"}
          and all(note[key] == binding[key] for key in VALIDATION_FIELDS) and note["accepted"] is True and _digest(note["review_sha256"]),
          "Supply the independent acceptance note for these exact study and caller inputs")
    return plan_sha256(note)


def _bound_json(path, document):
    if path.exists():
        check(plan_sha256(_read_json(path)) == plan_sha256(document), "The existing custody seal or receipt differs from the supplied inputs")
    else:
        atomic_lines(path, [document])


def _claim_wave(path, checkpoint, digest):
    check(checkpoint["pending"] is None, "A persisted incomplete dry wave cannot dispatch again")
    claimed = {**checkpoint, "pending": digest}
    atomic_lines(path, [claimed])
    return claimed


def _complete_wave(path, checkpoint):
    finished = {**checkpoint, "completed": [*checkpoint["completed"], checkpoint["pending"]], "pending": None}
    atomic_lines(path, [finished])
    return finished


def _dry_run(output, action, binding, material, slots):
    """Use a dedicated dry journal. A pending claim is retained after any ambiguous stop."""
    seal_path, state_path, receipt_path = (output / name for name in (SEAL_FILE, CHECKPOINT_FILE, RESTART_RECEIPT_FILE))
    seal = {**binding, **material}
    waves = _wave_digests(slots)
    empty = {"seal_sha256": binding["seal_sha256"], "completed": [], "pending": None}
    with run_lock(output):
        if action == "resume":
            check(seal_path.is_file() and state_path.is_file(), "Start the isolated dry journal before resuming")
        _bound_json(seal_path, seal)
        checkpoint = _read_json(state_path) if state_path.exists() else empty
        check(isinstance(checkpoint, dict) and set(checkpoint) == set(empty) and isinstance(checkpoint["completed"], list)
              and len(checkpoint["completed"]) <= len(waves) and checkpoint["completed"] == waves[:len(checkpoint["completed"])]
              and checkpoint["seal_sha256"] == empty["seal_sha256"], "The dry checkpoint differs from the sealed order")
        check(checkpoint["pending"] is None, "A persisted incomplete dry wave cannot dispatch again")
        finished = len(checkpoint["completed"])
        if action == "start" and finished < len(waves):
            if finished == 0:
                _complete_wave(state_path, _claim_wave(state_path, checkpoint, waves[0]))
            return None
        check(finished >= 1, "Stop after a complete dry wave before resuming")
        for digest in waves[finished:]:
            checkpoint = _complete_wave(state_path, _claim_wave(state_path, checkpoint, digest))
        receipt = CustodyReceipt(**{key: value for key, value in binding.items() if key != "schema"},
                                 **{key: value for key, value in material.items() if key != "slots"}, slots=slots,
                                 restart_sha256=_restart_digest(binding["seal_sha256"], checkpoint["completed"]))
        receipt.verify()
        _bound_json(receipt_path, {"schema": SCHEMA, **asdict(receipt), "receipt_sha256": receipt.receipt_sha256})
        return receipt


def preflight(action, *, packs, cache, output, purpose, validation=None):
    # The worker and cap inputs are checked before opening any authoring paths.
    check(action in ("inspect", "start", "resume") and purpose in PURPOSES
          and (validation is None) == (action == "inspect"), "Choose a valid custody action and acceptance file")
    runtime = _runtime()
    extras = (validation,) if validation is not None else ()
    pack_a, pack_b, pack_c, pack_d, cache, output, *notes = private_paths((*packs, cache, output, *extras))
    snapshot = inspect_packs((pack_a, pack_b, pack_c, pack_d))
    audio = inspect_audio(snapshot, cache, purpose)
    slots, material, study = _study(snapshot, runtime)
    binding = {"schema": SCHEMA, "purpose": purpose, "study_sha256": study, "audio_sha256": audio.sha256}
    brief = {**binding, **runtime, "packs": len(snapshot.packs), "pack_sha256": snapshot.pack_sha256,
             "scenarios": sum(map(len, snapshot.packs)), "controls": snapshot.controls, "assignments": len(slots),
             "wave_sizes": WAVE_SIZES, "caller_assets": len(snapshot.caller_assets),
             "caller_input_characters": sum(count for _, count in snapshot.caller_assets)}
    if action == "inspect":
        return {**brief, "status": "awaiting_independent_acceptance"}
    validation = _validate_note(notes[0], binding)
    binding.update(validation_sha256=validation, caller_wav_sha256=audio.caller_wav_sha256,
                   seal_sha256=_seal_digest(study, purpose, audio.sha256, validation, audio.caller_wav_sha256))
    receipt = _dry_run(output, action, binding, material, slots)
    if receipt is None:
        return {**brief, "status": "stopped_after_first_dry_wave", "dry_assignments_completed": WAVE_SIZES[0]}
    return {**brief, "status": "dry_restart_complete", "dry_assignments_completed": len(slots),
            "seal_sha256": receipt.seal_sha256, "restart_sha256": receipt.restart_sha256, "receipt_sha256": receipt.receipt_sha256}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "start", "resume"))
    parser.add_argument("--packs", type=Path, nargs=4, required=True, metavar=("A", "B", "C", "D"))
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--purpose", choices=PURPOSES, required=True)
    parser.add_argument("--validation", type=Path)
    args = parser.parse_args(argv)
    if (args.validation is None) != (args.action == "inspect"):
        parser.error("Supply --validation for start and resume")
    try:
        print(json.dumps(preflight(args.action, packs=args.packs, cache=args.cache, output=args.output,
                                   purpose=args.purpose, validation=args.validation)))
    except CustodyError as error:
        print(json.dumps({"status": "rejected", "reason": str(error)}), file=sys.stderr)
        return 2
    except Exception as error:
        # Schema and cache exceptions can contain caller text or workstation paths.
        print(json.dumps({"status": "rejected", "error_type": type(error).__name__}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
