"""Prepare and tally a local, blinded review of the final fresh-study desyncs.

The custodian runs prepare with a private seed and gives each reader only their
own packet. Readers independently replace every null fault with a category.
The custodian uses adjudicate to generate a packet for disagreements, then runs
aggregate after the adjudicator fills those faults. Keep the packets and key in
local files outside Git. The commands only read the official study artifacts.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from fractions import Fraction
from hashlib import sha256
from hmac import digest as hmac_digest
import json
import os
from pathlib import Path
from random import Random, SystemRandom
import re
from secrets import token_hex

from bank.fixtures import IDENTITIES
from battery.audio.speech_text import DIGITS, spoken_date
from reports.records import Call
from tools.fresh_study_design import ARMS, ROOT
from tools.fresh_study_report import _distinct_object, _validate_document
from tools.public_privacy import CREDENTIALS, EMAIL, UUID, WORKSTATION


SCHEMA = 1
TARGET_PER_ARM = 40
SLOTS_FILE = "anonymous-slots.json"
READERS = ("A", "B")
RUBRIC = {
    "agent": "The agent's response or omission explains the stop given what it heard.",
    "script": "The caller's wording or routing explains the stop given a reasonable agent response.",
    "both": "There is evidence that the agent and caller script each contributed to the stop.",
    "unclear": "The available evidence is insufficient to assign the stop, including unresolved recognition or playout.",
}
STOP_REASONS = {"playout_incomplete", "question_absent", "otp_not_available", "otp_retry_exhausted"}
HEX_64 = re.compile(r"[a-f0-9]{64}\Z")
HEX_32 = re.compile(r"[a-f0-9]{32}\Z")
CUSTOMER_ID = re.compile(r"C(00[1-9]|0[1-4][0-9]|050)\Z")
IDENTIFIER = re.compile(
    r"\b(?:fresh-[a-d]-[a-z0-9-]+|v0|v2(?:\.2)?|(?:[A-Z]+-)?C[0-9]{3}(?:-(?:TX)?[0-9]+)?"
    r"|(?:req_|resp_|call_|fc_|msg_|rs_|proj_|chatcmpl-)[a-z0-9_-]+|[a-f0-9]{32,64})\b", re.I,
)
PHONE = re.compile(r"(?<!\w)\+?(?:\d[ .()-]?){9,15}\d(?!\w)")
DIGIT_WORD = "(?:" + "|".join(DIGITS) + r"|[0-9])\b"
SPOKEN_REFERENCE = re.compile(
    rf"\b(?:T\s*X|E\s*M\s*I|C\s*A\s*R\s*D)(?:\s|[-–—])+C(?:\s|[-–—])+{DIGIT_WORD}"
    rf"(?:\s+{DIGIT_WORD}){{2}}(?:\s+(?:dash|hyphen))?(?:\s|[-–—])+(?:T\s*X\s+)?{DIGIT_WORD}"
    rf"(?:\s+{DIGIT_WORD})*", re.I,
)
SPOKEN_PRIVATE_DIGITS = re.compile(rf"\b(?:plus\s+)?{DIGIT_WORD}(?:\s+{DIGIT_WORD}){{5,15}}", re.I)
CODE = re.compile(r"(?<![\w,.])[0-9]{6}(?!\w|[,.][0-9])")


class ReviewError(ValueError):
    """An error that can be displayed without revealing source values."""


def require(condition, message):
    if not condition:
        raise ReviewError(message)


def local_path(path):
    path = Path(path).absolute()
    require(not str(path).startswith(("\\\\", "//")), "Use files on a local drive")
    require(not any(item.is_symlink() or item.is_junction() for item in (path, *path.parents)),
            "Use regular local review paths")
    resolved = path.resolve()
    require(not str(resolved).startswith(("\\\\", "//")), "Use files on a local drive")
    return resolved


def _invalid_constant(_):
    raise ReviewError("Non-finite numbers are invalid in review files")


def read_json(path, label):
    require(path.is_file(), f"Missing {label}")
    raw = path.read_bytes()
    try:
        value = json.loads(raw, object_pairs_hook=_distinct_object, parse_constant=_invalid_constant)
    except ValueError:
        raise ReviewError(f"Invalid JSON in {label}") from None
    require(isinstance(value, dict), f"Invalid {label}")
    return value, sha256(raw).hexdigest()


def write_new(outputs, *, outside=None):
    paths = [local_path(path) for path, _ in outputs]
    require(len(set(paths)) == len(paths), "Select distinct output files")
    for path in paths:
        require(not path.is_relative_to(ROOT) and not any((p / ".git").exists() for p in path.parents),
                "Keep review outputs outside Git checkouts")
        require(outside is None or not path.is_relative_to(outside), "Keep review outputs outside the raw journal")
        require(path.parent.is_dir() and not path.exists(), "Select a new file in an existing output directory")

    created = []
    try:
        for path, (_, document) in zip(paths, outputs, strict=True):
            raw = (json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600),
                           "wb") as stream:
                created.append(path)
                stream.write(raw)
    except OSError:
        for path in created:
            path.unlink(missing_ok=True)
        raise


def digest(document):
    encoded = json.dumps(document, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


def blind_id(secret, slot, record_hash):
    return hmac_digest(bytes.fromhex(secret), f"{slot}:{record_hash}".encode(), "sha256").hex()[:32]


def valid_hex(value, pattern=HEX_64):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def schema_one(document):
    return type(document.get("schema")) is int and document["schema"] == SCHEMA


def read_slots(path):
    document, source_hash = read_json(local_path(path), "anonymous slots")
    try:
        _, _, _, scripts, slots = _validate_document(document)
    except (ValueError, TypeError):
        raise ReviewError("The anonymous slots must match the registered study schedule and outcomes") from None
    return source_hash, scripts, slots


def sample_slots(slots, seed):
    """Give every occupied stratum one draw, then assign remaining draws proportionally."""
    require(type(seed) is int and 0 <= seed < 2**64, "Use an unsigned 64-bit sampling seed")
    rng = Random(seed)
    draw = {}
    for arm in ARMS:
        groups = defaultdict(list)
        for ordinal, slot in enumerate(slots, 1):
            if slot.arm == arm and slot.termination == "desync":
                groups[slot.pack, slot.condition, slot.repeat].append(ordinal)
        groups = dict(sorted(groups.items()))
        total = sum(map(len, groups.values()))
        if total <= TARGET_PER_ARM:
            for ordinals in groups.values():
                draw.update(dict.fromkeys(ordinals, (len(ordinals), len(ordinals))))
            continue

        extras = TARGET_PER_ARM - len(groups)
        remaining = total - len(groups)
        shares = {group: divmod((len(ordinals) - 1) * extras, remaining) for group, ordinals in groups.items()}
        left = extras - sum(whole for whole, _ in shares.values())
        largest = sorted(groups, key=lambda group: shares[group][1], reverse=True)[:left]
        for group, ordinals in groups.items():
            count = 1 + shares[group][0] + (group in largest)
            for ordinal in rng.sample(ordinals, count):
                draw[ordinal] = len(ordinals), count
    return draw


def read_run(directory, source_hash):
    run, _ = read_json(local_path(directory / "study-run.json"), "raw study identity")
    comparison, _ = read_json(local_path(directory / "score-comparison.json"), "official score comparison")
    scorers = comparison.get("scorers")
    primary = scorers.get("corrected") if isinstance(scorers, dict) else None
    require(schema_one(comparison) and comparison.get("primary") == "corrected" and isinstance(primary, dict)
            and primary.get("input") == SLOTS_FILE and primary.get("sha256") == source_hash,
            "Use the official corrected anonymous export from this journal")
    fields = ("study_sha256", "receipt_sha256", "worker_runtime_sha256", "controller_sha256")
    require(schema_one(run) and all(valid_hex(run.get(field)) for field in fields)
            and all(comparison.get(field) == run[field] for field in ("study_sha256", "controller_sha256")),
            "The official export belongs to a different raw study journal")
    return run


def read_terminal(directory, run, ordinal, slot, script):
    attempts = []
    for attempt in (1, 2):
        path = local_path(directory / f"slot-{ordinal:04d}" / f"attempt-{attempt}" / "record.json")
        if path.exists():
            row, raw_hash = read_json(path, "private attempt record")
            expected = {"fresh_slot": ordinal, "attempt": attempt, "repeat": slot.repeat, "condition": slot.condition,
                        "agent_version": "v0" if slot.arm == "v0" else "v2", "type": script["type"],
                        "study_sha256": run["study_sha256"], "custody_receipt_sha256": run["receipt_sha256"],
                        "worker_runtime_sha256": run["worker_runtime_sha256"], "origin": "synthetic",
                        "transport": "direct_pcm"}
            require(all(type(row.get(k)) is type(v) and row[k] == v for k, v in expected.items()),
                    "A raw record does not match its official slot and journal")
            scenario = row.get("scenario_id")
            require(isinstance(scenario, str) and scenario.startswith(f"fresh-{'abcd'[slot.pack - 1]}-"),
                    "A raw record does not match its official pack")
            attempts.append((row, raw_hash, path))
    require(bool(attempts), "A selected terminal desync lacks a raw attempt")
    row, _, _ = attempts[-1]
    require(row.get("termination") == "desync" and schema_one(row)
            and all(earlier.get("termination") == "infrastructure" and earlier["scenario_id"] == row["scenario_id"]
                    for earlier, _, _ in attempts[:-1]), "A selected record must be the terminal desync attempt")
    return attempts[-1]


def redactor(record):
    known = [record.get(field) for field in ("scenario_id", "call_id", "model_id")]
    subject = record.get("subject")
    customer = CUSTOMER_ID.fullmatch(subject) if isinstance(subject, str) else None
    if customer:
        name, birth_date, _ = IDENTITIES[int(customer[1]) - 1]
        known.extend([name, *name.split(), birth_date, spoken_date(birth_date)])
    terms = sorted({v for v in known if isinstance(v, str) and len(v) >= 3}, key=len, reverse=True)
    literal = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, terms)) + r")(?!\w)", re.I)

    def redact(words):
        if words is None:
            return None
        words = " ".join(words.split())
        for pattern in (literal, CREDENTIALS, EMAIL, UUID, WORKSTATION, IDENTIFIER, SPOKEN_REFERENCE, PHONE,
                        SPOKEN_PRIVATE_DIGITS, CODE):
            words = pattern.sub("[redacted]", words)
        return words

    return redact


def project_dialogue(record, path):
    transcript, branches = record.get("transcript"), record.get("branches")
    require(isinstance(transcript, list) and bool(transcript) and isinstance(branches, list) and bool(branches),
            "A terminal desync needs a dialogue and a terminal route")
    last = branches[-1]
    require(isinstance(last, dict) and last.get("route") == "desync" and isinstance(last.get("matched"), str),
            "A terminal desync needs a terminal desync route")
    for turn in transcript:
        require(isinstance(turn, dict) and turn.get("role") in ("caller", "agent"), "Invalid raw dialogue turn")
        if turn["role"] == "caller":
            require(isinstance(turn.get("text"), str) and (turn.get("original_text") is None
                    or isinstance(turn["original_text"], str)), "Invalid caller dialogue")
        else:
            require(isinstance(turn.get("played_text"), str) and type(turn.get("completed")) is bool,
                    "Invalid agent playout evidence")

    redact = redactor(record)
    dialogue = []
    for turn, played in zip(transcript, Call(record, path, "", 1).delivered, strict=True):
        projected = {"role": played["role"], "text": redact(played["text"])}
        if turn["role"] == "caller":
            projected["scripted_text"] = redact(turn.get("original_text"))
        else:
            projected["completed"] = played["completed"]
        dialogue.append(projected)
    reason = last["matched"] if last["matched"] in STOP_REASONS else "expected_readback_not_matched"
    return {"dialogue": dialogue, "stop_reason": reason}


def prepare(args):
    source = local_path(args.raw_dir)
    source_hash, scripts, slots = read_slots(source / SLOTS_FILE)
    run = read_run(source, source_hash)
    selection = sample_slots(slots, args.seed)
    key = {"schema": SCHEMA, "anonymous_sha256": source_hash, "seed": args.seed, "sample": {}, "reader_digests": {},
           "blinding_secret": token_hex(32)}
    cases = []
    for ordinal, (population, sampled) in selection.items():
        slot = slots[ordinal - 1]
        record, record_hash, path = read_terminal(source, run, ordinal, slot, scripts[slot.script])
        case_id = blind_id(key["blinding_secret"], ordinal, record_hash)
        key["sample"][case_id] = {"slot": ordinal, "population": population, "sampled": sampled,
                                  "record_sha256": record_hash}
        cases.append({"case_id": case_id, **project_dialogue(record, path), "fault": None})

    outputs = []
    review_id = token_hex(16)
    for reader, path in zip(READERS, (args.reader_a, args.reader_b), strict=True):
        ordered = cases.copy()
        SystemRandom().shuffle(ordered)
        packet = {"schema": SCHEMA, "review_id": review_id, "reader": reader, "rubric": RUBRIC, "cases": ordered}
        key["reader_digests"][reader] = digest(packet)
        outputs.append((path, packet))
    write_new([(args.key, key), *outputs], outside=source)
    return {"selected": len(cases)}


def read_key(path, source_hash, slots):
    key, _ = read_json(local_path(path), "custody sampling key")
    require(schema_one(key) and set(key) == {"schema", "anonymous_sha256", "seed", "sample", "reader_digests", "blinding_secret"}
            and valid_hex(key["blinding_secret"]),
            "Invalid custody sampling key")
    require(key["anonymous_sha256"] == source_hash, "The custody key requires the exact anonymous input")
    draw = sample_slots(slots, key["seed"])
    sample, hashes = key["sample"], key["reader_digests"]
    require(isinstance(sample, dict) and isinstance(hashes, dict) and hashes.keys() == set(READERS)
            and all(valid_hex(value) for value in hashes.values()), "Invalid custody sample or reader identity")
    ordinals = []
    for case_id, entry in sample.items():
        require(valid_hex(case_id, HEX_32) and isinstance(entry, dict)
                and set(entry) == {"slot", "population", "sampled", "record_sha256"}
                and all(type(entry[field]) is int for field in ("slot", "population", "sampled"))
                and draw.get(entry["slot"]) == (entry["population"], entry["sampled"])
                and valid_hex(entry["record_sha256"])
                and case_id == blind_id(key["blinding_secret"], entry["slot"], entry["record_sha256"]),
                "The custody key has a different draw or inclusion weights")
        ordinals.append(entry["slot"])
    require(sorted(ordinals) == sorted(draw), "The custody key must identify exactly the selected slots")
    return key


def read_votes(path, label, blank_digest, case_ids):
    packet, _ = read_json(local_path(path), label)
    cases = packet.get("cases")
    require(isinstance(cases, list), f"Invalid {label} cases")
    votes = {}
    for case in cases:
        require(isinstance(case, dict) and isinstance(case.get("case_id"), str)
                and case["case_id"] in case_ids and case["case_id"] not in votes, f"Unexpected or duplicated case in {label}")
        fault = case.get("fault")
        require(isinstance(fault, str) and fault in RUBRIC, f"Complete every fault in {label} using a rubric category")
        votes[case["case_id"]] = fault
    blank = {**packet, "cases": [{**case, "fault": None} for case in cases]}
    require(votes.keys() == case_ids and digest(blank) == blank_digest, f"Use the exact {label} for this sample")
    return packet, votes


def adjudication_packet(first, second, votes_a, votes_b):
    cases = [{**case, "reader_a": case["fault"], "reader_b": votes_b[case["case_id"]], "fault": None}
             for case in first["cases"] if votes_a[case["case_id"]] != votes_b[case["case_id"]]]
    return {"schema": SCHEMA, "review_id": first["review_id"], "rubric": RUBRIC,
            "completed_reader_packets": [digest(first), digest(second)], "cases": cases}


def agreement(votes_a, votes_b):
    total = len(votes_a)
    agreed = sum(vote == votes_b[case_id] for case_id, vote in votes_a.items())
    counts_a, counts_b = Counter(votes_a.values()), Counter(votes_b.values())
    chance = sum(counts_a[fault] * counts_b[fault] for fault in RUBRIC)
    return {"reviewed": total, "agreed": agreed, "disagreed": total - agreed,
            "proportion_agreed": agreed / total if total else None,
            "cohens_kappa": (agreed * total - chance) / (total**2 - chance) if total**2 > chance else None}


def summary(slots, sample, votes_a, votes_b, decisions):
    arms = {}
    for arm in ARMS:
        terminations = Counter(slot.termination for slot in slots if slot.arm == arm)
        population = terminations["desync"]
        counts, weighted = Counter(), Counter()
        adjudicated = 0
        for case_id, entry in sample.items():
            if slots[entry["slot"] - 1].arm == arm:
                fault = decisions.get(case_id, votes_a[case_id])
                counts[fault] += 1
                weighted[fault] += Fraction(entry["population"], entry["sampled"])
                adjudicated += case_id in decisions
        planned = sum(terminations.values())
        arms[arm] = {"planned_slots": planned, "attempted_slots": planned - terminations["unrun"],
                     "terminal_desyncs": population, "reviewed_desyncs": sum(counts.values()), "adjudicated": adjudicated,
                     "categories": {fault: {"reviewed_count": counts[fault], "estimated_count": float(weighted[fault]),
                                             "estimated_share": float(weighted[fault] / population) if population else None}
                                    for fault in RUBRIC}}
    return {"schema": SCHEMA, "arms": arms, "inter_reader_agreement": agreement(votes_a, votes_b)}


def review(args):
    source = local_path(args.anonymous_slots)
    source_hash, _, slots = read_slots(source)
    key = read_key(args.key, source_hash, slots)
    expected = key["sample"].keys()
    first, votes_a = read_votes(args.reader_a, "reader A packet", key["reader_digests"]["A"], expected)
    second, votes_b = read_votes(args.reader_b, "reader B packet", key["reader_digests"]["B"], expected)
    template = adjudication_packet(first, second, votes_a, votes_b)
    disagreements = {case["case_id"] for case in template["cases"]}
    # Review commands never write alongside the official source or its raw attempts.
    if args.command == "adjudicate":
        write_new([(args.out, template)], outside=source.parent)
        return {"disagreements": len(disagreements)}
    _, decisions = read_votes(args.adjudications, "adjudication packet", digest(template), disagreements)
    write_new([(args.out, summary(slots, key["sample"], votes_a, votes_b, decisions))], outside=source.parent)
    return {"reviewed": len(expected), "adjudicated": len(decisions)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("prepare", help="draw cases and create two blank independent reader packets")
    make.add_argument("--raw-dir", type=Path, required=True, help="final raw journal used by fresh_study.waves report")
    make.add_argument("--seed", type=int, required=True, help="private seed chosen before either reader sees a packet")
    adjudicate = commands.add_parser("adjudicate", help="create a blank packet containing all disagreements")
    aggregate = commands.add_parser("aggregate", help="write only the aggregate of the completed review")
    aggregate.add_argument("--adjudications", type=Path, required=True, help="completed adjudication packet")
    for command in (make, adjudicate, aggregate):
        command.add_argument("--key", type=Path, required=True, help="custody-only sampling key file")
        command.add_argument("--reader-a", type=Path, required=True, help="packet file for independent reader A")
        command.add_argument("--reader-b", type=Path, required=True, help="packet file for independent reader B")
    for command in (adjudicate, aggregate):
        command.add_argument("--anonymous-slots", type=Path, required=True, help="exact official corrected slots export")
        command.add_argument("--out", type=Path, required=True, help="new local JSON output file outside Git")
    args = parser.parse_args(argv)
    try:
        result = prepare(args) if args.command == "prepare" else review(args)
    except ReviewError as error:
        parser.error(str(error))
    except (OSError, RuntimeError, ValueError):
        parser.error("Could not read or write a required local review file")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
