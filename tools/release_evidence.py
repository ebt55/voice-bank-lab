"""Stage the fixed local study evidence and regenerate the report without provider calls."""

import argparse
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import wave

from battery.scenario import load_pack
from labels.session import DEV_PANEL, SEED, choose, comparison, panel_members, population, population_digest
from reports.__main__ import COLUMNS, generate
from reports.claims import attach, words
from reports.records import read_calls, read_project_calls
from runner.budget import CALIBRATION_CAP, USD, atomic_lines, ceiling
from runner.cap_policy import for_type
from runner.calibration import PROFILE, study_profile
from runner.journal import run_lock
from runner.plan import check_pack, corpus_digest, matrix
from tools.human_panel import assignment


ROOT = Path(__file__).resolve().parents[1]
LOCAL = Path("results/local")
RELEASED = Path("results/released")
PAIRED = RELEASED / "paired-heldout"
STUDY = RELEASED / "local-study"
DEV = Path("battery/scenarios/dev")
LABELS = "hand-labels.json"
MANIFEST = "local-study-complete.json"
CLAIMS = Path("results/claims.jsonl")
SPEND = Path("results/spend.jsonl")
VERSIONS = ("v0", "v1")
MODES = ("text", "audio", "serial")
AMOUNTS = ("llm_nusd", "deepgram_nusd", "caller_tts_nusd")
HEX_ID = r"[0-9a-f]{32}"


def _canonical(root, path, *, exists=True):
    if not path.is_relative_to(root) or ".." in path.parts or path.resolve(strict=exists) != path:
        raise ValueError("Expected a canonical project evidence path")
    return path


def _batch_name(version, mode):
    purpose = "serial" if mode == "serial" else "battery"
    return f"{purpose}-dev-live-{mode}-{version}"


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _hash(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _files(path, allowed=None):
    files = {}
    for entry in sorted(path.rglob("*")):
        _canonical(path, entry)
        if entry.is_file():
            name = entry.relative_to(path).as_posix()
            if allowed is not None and name not in allowed:
                raise ValueError("Existing evidence differs. Preserve it for owner review.")
            files[name] = _hash(entry)
    return files


def _copy(root, source, target=None):
    _canonical(root, source)
    if not source.is_file():
        raise ValueError("Expected a project evidence file")
    if target is None:
        return source
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target


def _install(stage, target):
    if target.exists():
        expected = _files(stage)
        if expected != _files(target, allowed=expected):
            raise ValueError("Existing evidence differs. Preserve it for owner review.")
    else:
        stage.rename(target)


def _paired(root):
    directory = root / PAIRED
    path = _canonical(root, directory / "calls.jsonl")
    manifest_path = _canonical(root, directory / "paired-complete.json")
    calls = read_project_calls(path, root)
    ordered = sorted(calls.values(), key=lambda call: call.line)
    versions = Counter(call.data["agent_version"] for call in ordered)
    if (versions != {"v0": 576, "v1": 576}
            or any((call.data["split"], call.data["origin"], call.data["purpose"])
                   != ("heldout", "synthetic", "battery") for call in ordered)):
        raise ValueError("Complete the canonical paired import before staging local evidence")
    run_id = _attempts(ordered, _canonical(root, directory / "attempts.jsonl"))
    return ordered, json.loads(manifest_path.read_text(encoding="utf-8")), run_id


def _study_context(root, commits):
    directory = _canonical(root, root / DEV)
    for path in directory.glob("*.yaml"):
        _canonical(root, path)
    pack = load_pack(directory, "dev")
    check_pack(pack, "dev")
    digest = corpus_digest(directory)
    declarations = [_canonical(root, root / "battery/FREEZE.md").read_text(encoding="utf-8")]
    def frozen_file(version, path):
        return subprocess.check_output(["git", "-C", str(root), "show", f"{commits[version]}:{path}"],
                                       text=True, encoding="utf-8", stderr=subprocess.DEVNULL)
    declarations.extend(frozen_file(version, "battery/FREEZE.md") for version in VERSIONS)
    if any(re.findall(r"^dev_sha256=([a-f0-9]{64})$", content, re.M) != [digest] for content in declarations):
        raise ValueError("The development pack differs from its frozen assignment")
    _canonical(root, root / PROFILE)
    profile = study_profile(root)
    if any(json.loads(frozen_file(version, PROFILE.as_posix())) != profile for version in VERSIONS):
        raise ValueError("The measured profile differs from a frozen version")
    return pack, profile, digest


def _terminal(call):
    grade = call.data.get("grade")
    return (isinstance(grade, dict) and "passed" in grade
            and (grade["passed"] is None or type(grade["passed"]) is bool)
            and isinstance(call.data.get("termination"), str) and bool(call.data["termination"]))


def _attempts(calls, path):
    match = re.fullmatch(rf"({HEX_ID})-1", calls[0].id)
    if match is None:
        raise ValueError("Invalid measured journal identity")
    run_id = match[1]
    for index, call in enumerate(calls, 1):
        attempt = call.data.get("attempt")
        if call.line != index or call.id != f"{run_id}-{index}" or type(attempt) is not int or attempt not in (1, 2):
            raise ValueError("The terminal calls do not match the journal slots")
    observed = set()
    for fault in _lines(path):
        if not isinstance(fault, dict) or set(fault) != {"job", "attempt", "reason"}:
            raise ValueError("Invalid measured attempt evidence")
        job, attempt, reason = (fault[key] for key in ("job", "attempt", "reason"))
        if (type(job) is not int or not 0 <= job < len(calls) or type(attempt) is not int
                or not 1 <= attempt <= calls[job].data["attempt"] or (job, attempt) in observed
                or not isinstance(reason, str) or not re.fullmatch(r"[A-Za-z][A-Za-z_0-9]{0,79}", reason)):
            raise ValueError("Invalid measured attempt evidence")
        observed.add((job, attempt))
    if any((index, 1) not in observed for index, call in enumerate(calls) if call.data["attempt"] == 2):
        raise ValueError("A retried call is missing the original failed attempt")
    return run_id


def _waveform(root, call, source_dir, target, *, human=False):
    record = call.data
    audio_meta = record.get("audio") or {}
    capture = record.get("caller_audio") or {}
    paths = [p for p in (record.get("audio_path"), audio_meta.get("path"), capture.get("file")) if p is not None]
    if not paths:
        return
    expected = "caller.wav" if human else f"audio/{call.id}.wav"
    if paths != [expected] * len(paths) or record["condition"] == "text":
        raise ValueError("A measured recording path is not in its assigned run")
    path = _copy(root, source_dir / expected, target / expected if target else None)
    with wave.open(str(path), "rb") as audio:
        samples = audio.getnframes()
        if ((audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16_000)
                or not samples or path.stat().st_size < 44 + 2 * samples):
            raise ValueError("Expected a nonempty measured 16 kHz PCM recording")
        if human and (capture.get("sample_rate") != audio.getframerate() or capture.get("samples") != samples
                      or capture.get("sha256") != _hash(path)):
            raise ValueError("The selected human recording differs from its call evidence")


def _reservation(calls, profile, *, human=False):
    totals = Counter({"attempts": 0, **{f"reserved_{key}": 0 for key in AMOUNTS}})
    for call in calls:
        n = 1 if human else call.data["attempt"]
        caps = for_type(profile,call.data.get("type"))
        if "type_cap_policy" in profile and (
                call.data.get("caps")!=asdict(caps)
                or call.data.get("cap_table_sha256")!=profile["type_cap_policy"]["table_sha256"]):
            raise ValueError("Measured resource envelope differs from the approved scenario type")
        bound = ceiling(audio=call.data["condition"] != "text", caps=caps, model_id=profile["model_id"])
        totals.update({"attempts": n, "reserved_llm_nusd": n * bound.llm,
                       "reserved_deepgram_nusd": n * bound.deepgram, "reserved_caller_tts_nusd": n * bound.caller_tts})
    return dict(totals)


def _panel(root, directory, pack, profile, target=None):
    calls = {}
    reservations = {}
    counts = {}

    def add(batch, call_map, *, human=False):
        if batch in reservations or calls.keys() & call_map.keys():
            raise ValueError("Measured records or batches overlap")
        reservations[batch] = _reservation(call_map.values(), profile, human=human)
        calls.update(call_map)

    for version in VERSIONS:
        for mode in MODES:
            name = _batch_name(version, mode)
            source, destination = directory / name, target / name if target else None
            path = _copy(root, source / "calls.jsonl", destination / "calls.jsonl" if destination else None)
            attempts = _copy(root, source / "attempts.jsonl", destination / "attempts.jsonl" if destination else None)
            rows = read_calls(path)
            ordered = sorted(rows.values(), key=lambda call: call.line)
            expected = matrix(pack, mode)
            if len(ordered) != len(expected):
                raise ValueError(f"Incomplete fixed measure batch {name}")
            run_id = _attempts(ordered, attempts)
            from runner.waves import POLICY, verify_archive
            if profile.get("speech_policy")==POLICY and mode in ("audio","serial"):
                waves = _copy(root,source/"speech-waves.jsonl",destination/"speech-waves.jsonl" if destination else None)
                verify_archive([json.loads(line) for line in waves.read_bytes().splitlines()],run_id,profile["profile_sha256"],
                               [(i,condition) for i,(_,condition,_) in enumerate(expected)],
                               ledger_path=root/"results/.spend.sqlite" if target else None)
            purpose = "serial" if mode == "serial" else "battery"
            transport = {"text": "text", "audio": "direct_pcm", "serial": "browser"}[mode]
            for call, (case, condition, repeat) in zip(ordered, expected, strict=True):
                identity = dict(origin="synthetic", purpose=purpose, split="dev", agent_version=version,
                                scenario_id=case["id"], subject=case["subject"], type=case["type"],
                                condition=condition, repeat=repeat, transport=transport)
                identity.update(caps=asdict(for_type(profile,case["type"])))
                identity.update({k: profile[k] for k in ("profile_sha256", "model_id", "reasoning_effort",
                                                         "readback_decision", "reservation_wave_size")})
                if not _terminal(call) or any(call.data.get(k) != v for k, v in identity.items()):
                    raise ValueError(f"A terminal slot differs from the frozen measure batch {name}")
                _waveform(root, call, source, destination)
            add(run_id, rows)
            counts[name] = len(rows)

    selected = {case["id"]: case for case in assignment(pack)}
    seen = set()
    for folder in sorted(_canonical(root, directory / "human").iterdir()):
        if not re.fullmatch(HEX_ID, folder.name):
            continue
        _canonical(root, folder)
        path = _canonical(root, folder / "calls.jsonl", exists=False)
        if not path.exists():
            continue
        rows = read_calls(path)
        if set(rows) != {folder.name}:
            raise ValueError("A human evidence folder needs one matching terminal call ID")
        call = rows[folder.name]
        case = selected.get(call.data["scenario_id"])
        if case is None:
            continue
        identity = dict(origin="human", purpose="human", split="dev", agent_version="v1", condition="clean",
                        repeat=1, transport="browser", subject=case["subject"], type=case["type"], model_id=profile["model_id"])
        if not _terminal(call) or any(call.data.get(k) != v for k, v in identity.items()) or case["id"] in seen:
            raise ValueError("Invalid or duplicate selected human-panel record")
        destination = target / "human" / folder.name if target else None
        if profile.get("speech_policy")==POLICY:
            evidence = _copy(root,folder/"speech-waves.jsonl",destination/"speech-waves.jsonl" if destination else None)
            verify_archive([json.loads(line) for line in evidence.read_bytes().splitlines()],
                           f"interactive-voice-{call.id}",profile["profile_sha256"],[(0,"clean")],
                           ledger_path=root/"results/.spend.sqlite" if target else None)
        if destination:
            if _lines(_copy(root, path, destination / "calls.jsonl")) != [call.data]:
                raise ValueError("The selected human-panel record changed during staging")
        _waveform(root, call, folder, destination, human=True)
        add(f"interactive-voice-{call.id}", rows, human=True)
        seen.add(case["id"])
    if seen != selected.keys():
        raise ValueError("All 20 fixed v1 human-panel tasks require exactly one terminal record")
    counts["human-v1"] = len(seen)
    return calls, reservations, counts


def _check_spend(root, reservations,profile):
    sums = {batch: Counter() for batch in reservations}
    seen = set()
    exposure = Counter()
    for row in _lines(_canonical(root, root / SPEND)):
        batch, state = row["batch"], row["state"]
        amounts = (*AMOUNTS, *(f"reserved_{key}" for key in AMOUNTS), "attempts")
        if (not isinstance(batch, str) or state not in {"reserved", "settled", "estimated", "carried"}
                or (batch, state) in seen or any(type(row.get(key)) is not int or row[key] < 0 for key in amounts)
                or not row["attempts"] or any(row[key] > row[f"reserved_{key}"] for key in AMOUNTS)):
            raise ValueError("Invalid shared aggregate spend export")
        seen.add((batch, state))
        if batch in sums:
            sums[batch].update({k: row[k] for k in reservations[batch]})
        if batch.startswith("calibration/"):
            exposure["calibration"] += sum(row[key] for key in AMOUNTS)
        else:
            exposure["llm"] += row["llm_nusd"]
            exposure["deepgram"] += row["deepgram_nusd"]
        exposure["openai"] += row["llm_nusd"] + row["caller_tts_nusd"]
        exposure["deepgram_source"] += row["deepgram_nusd"]
    if any(dict(sums[batch]) != expected for batch, expected in reservations.items()):
        raise ValueError("The study reservations do not match the shared spend export")
    caps = profile.get("funding_caps_nusd",{"calibration": CALIBRATION_CAP, "llm": 60 * USD,
                                          "deepgram": 150 * USD, "openai": 73_630_000_000})
    if any(exposure[key] > limit for key, limit in caps.items()):
        raise ValueError("The shared spend export crosses a project cap")


def _check_labels(calls, path):
    review = json.loads(path.read_text(encoding="utf-8"))
    members = population(panel_members(calls, DEV_PANEL))
    chosen = choose(members)
    votes = review.get("labels") or []
    if (not chosen or review.get("schema") != 1 or review.get("seed") != SEED or review.get("complete") is not True
            or review.get("controls") is not False or review.get("population_scope") != DEV_PANEL
            or review.get("total") != len(chosen) or review.get("answered") != len(chosen)
            or review.get("population_sha256") != population_digest(members) or len(votes) != len(chosen)):
        raise ValueError("The completed hand labels do not match the fixed development population")
    for vote, call in zip(votes, chosen, strict=True):
        turns = vote.get("turns")
        if (vote.get("call_id") != call.id or vote.get("judge_flagged") is not call.data["judge_flagged"]
                or type(vote.get("claimed")) is not bool or not isinstance(turns, list)
                or any(type(index) is not int or index not in words(call) for index in turns)
                or turns != sorted(set(turns)) or (turns and vote["claimed"] is not True)):
            raise ValueError("An exported hand label differs from the fixed blind sample")
    if review.get("comparison") != comparison(votes):
        raise ValueError("Hand-label agreement differs from the exported votes")


def _release_context(root):
    paired, manifest, batch = _paired(root)
    pack, profile, digest = _study_context(root, manifest["frozen_commits"])
    from runner.waves import POLICY, verify_archive
    if profile.get("speech_policy")==POLICY:
        evidence = _canonical(root,root/PAIRED/"speech-waves.jsonl")
        if manifest.get("speech_waves_sha256")!=_hash(evidence):
            raise ValueError("Paired billing archive differs from the imported manifest")
        verify_archive([json.loads(line) for line in evidence.read_bytes().splitlines()],batch,profile["profile_sha256"],
                       [(i,call.data["condition"]) for i,call in enumerate(paired) if call.data["condition"]!="text"])
    reservation = _reservation(paired, profile)
    identity = dict(schema=1, dev_pack_sha256=digest, profile_sha256=profile["profile_sha256"],
                    paired_calls_sha256=manifest["calls_sha256"], frozen_commits=manifest["frozen_commits"])
    return paired, pack, profile, {batch: reservation}, identity


def stage(root=ROOT):
    target = _canonical(root, root / STUDY, exists=False)
    local = _canonical(root, root / LOCAL)
    paired, pack, profile, reservations, identity = _release_context(root)
    with ExitStack() as stack:
        for rel in (".work/release-evidence", ".work/measured-run", ".work/human-panel"):
            directory = _canonical(root, root / rel, exists=False)
            _canonical(root, directory / ".run.lock", exists=False)
            stack.enter_context(run_lock(directory))
        scratch = stack.enter_context(TemporaryDirectory(prefix=".local-study-", dir=target.parent))
        work = Path(scratch) / "local-study"
        work.mkdir()
        calls, spends, counts = _panel(root, local, pack, profile, work)
        _check_spend(root, reservations | spends,profile)
        if calls.keys() & {call.id for call in paired} or reservations.keys() & spends.keys():
            raise ValueError("The paired and local study records overlap")
        labels = _copy(root, local / LABELS, work / LABELS)
        dev_claims = _canonical(root, local / "dev-labels/claims.jsonl")
        _check_labels(attach(panel_members(calls, DEV_PANEL), dev_claims), labels)
        atomic_lines(work / MANIFEST, [{**identity, "counts": counts, "reservations": reservations | spends,
                                      "files": _files(work)}])
        _install(work, target)
    return counts


def _publish_report(root, stage, target):
    expected = {"REPORT.md", *(f"tables/{name}.csv" for name in COLUMNS),
                *(f"figures/{name}.svg" for name in ("paired", "latency", "failures"))}
    files = _files(stage, allowed=expected)
    if files.keys() != expected:
        raise ValueError("Report generation did not produce all expected outputs")
    destinations = {name: _canonical(root, target / name, exists=False) for name in files}
    for name, path in destinations.items():
        if path.exists() and not path.is_file():
            raise ValueError("Expected a report output file")
        if path.parent.exists() and not path.parent.is_dir():
            raise ValueError("Expected a report output directory")
    for name, path in destinations.items():
        if not path.is_file() or _hash(path) != files[name]:
            path.parent.mkdir(parents=True, exist_ok=True)
            (stage / name).replace(path)


def _render(root, source, target, labels=None, claims=None, *, publish=False):
    _canonical(root, target, exists=False)
    parent = _canonical(root, root / ".work", exists=False) if publish else target.parent
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".study-report-", dir=parent) as scratch:
        output = Path(scratch) / "report"
        generate(source, output, labels, claims, reader=lambda path: read_project_calls(path, root))
        if publish:
            _publish_report(root, output, target)
        else:
            _install(output, target)


def report(root=ROOT, *, tracked=False):
    study = _canonical(root, root / STUDY)
    source = _canonical(root, root / RELEASED)
    claims = _canonical(root, root / CLAIMS)
    labels = _canonical(root, study / LABELS)
    recorded = json.loads(_canonical(root, study / MANIFEST).read_text(encoding="utf-8"))
    files = _files(study, allowed={*recorded["files"], MANIFEST})
    files.pop(MANIFEST)
    if recorded.get("files") != files:
        raise ValueError("Staged local evidence differs from its release manifest")
    paired, pack, profile, reservations, identity = _release_context(root)
    local, spends, counts = _panel(root, study, pack, profile)
    if (recorded != {**identity, "counts": counts, "reservations": reservations | spends, "files": files}
            or set(read_project_calls(source, root)) != local.keys() | {call.id for call in paired}):
        raise ValueError("The released population differs from the study assignments")
    _check_spend(root, reservations | spends,profile)
    target = root / ("results" if tracked else ".work/measured-report")
    _render(root, source, target, labels, claims, publish=tracked)
    return target.relative_to(root) / "REPORT.md"


def workbench_report(root=ROOT):
    manifest = _canonical(root, root / STUDY / MANIFEST, exists=False)
    if manifest.is_file():
        return report(root, tracked=True)
    source = _canonical(root, root / LOCAL, exists=False)
    target = root / ".work/local-report"
    if not any(source.rglob("calls.jsonl")):
        source = _canonical(root, root / "results/examples")
        target = root / ".work/example-report"
    _render(root, source, target, publish=True)
    return target.relative_to(root) / "REPORT.md"


def example_smoke(root=ROOT):
    source = _canonical(root, root / "results/examples")
    area = _canonical(root, root / ".work", exists=False)
    area.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="example-report-", dir=area) as scratch:
        first, second = Path(scratch) / "first", Path(scratch) / "second"
        _render(root, source, first)
        _render(root, source, second)
        files = _files(first)
        if files != _files(second) or "tables/primary.csv" not in files or "REPORT.md" not in files:
            raise ValueError("The committed examples did not reproduce the offline report")
        return len(files), sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "report", "workbench-report", "example-smoke"))
    args = parser.parse_args()
    try:
        if args.action == "stage":
            counts = stage()
            print(json.dumps({"staged": STUDY.as_posix(), "counts": counts}, sort_keys=True))
        elif args.action in ("report", "workbench-report"):
            path = report() if args.action == "report" else workbench_report()
            print(f"Report written to {path.as_posix()}")
        else:
            count, digest = example_smoke()
            print(f"example_report_files={count} files_sha256={digest}")
    except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
