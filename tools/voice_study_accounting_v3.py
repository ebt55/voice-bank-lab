"""Reconstruct an isolated posted listen charge when the call synthesized no speech."""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from unittest.mock import patch

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path.cwd()))

from bank.fixtures import fixture
from bank.store import snapshot
from runner.budget import Bound, SPEECH_METER, USD, speech_cost_nusd
from runner.deepgram_billing import _time
from runner.journal import run_lock
from runner.speech_lease import project_lock
from runner.waves import _api_tolerance, balance_amount
from tools import live_receipt_funding as funding, voice_study as study, voice_study_accounting_v2 as previous
from tools.voice_study_slots import BY_BATCH, SLOTS, WINDOW, pinned_assignment


PREVIOUS_SHA = "fbdc7a06c948adfb21699ed3a18abacc3fab8f0164c3e8ecc2bd2df643e41840"
funding.check(sha256(previous.source_bytes(previous.__file__)).hexdigest() == PREVIOUS_SHA, "The preceding accounting source changed")
ROOT = Path(funding.__file__).resolve().parents[1]
RULE = "posted-listen-only-decoded-submission-v1"
SOURCE, INITIAL = "listen-only-source.py", "listen-only-initial-hold.json"
DECISION, SUPPLEMENT = "listen-only-decision.json", "listen-only-supplement.json"
ARCHIVE_FILES = (*previous.ARCHIVE_FILES, SOURCE, INITIAL, DECISION, SUPPLEMENT)


def candidate(folder, bill):
    if not previous.candidate(bill):
        return False
    units = funding.read(folder / "meter.json")["speech_billing"]
    samples = units.get("samples_per_connection")
    return (isinstance(samples, list) and len(samples) == 1 and type(samples[0]) is int and samples[0] > 0
            and units.get("submitted_tts_characters") == 0)


def capture_evidence(folder, expected_samples, rate, config):
    import soundfile as sf
    with sf.SoundFile(folder / "uplink.flac") as uplink:
        funding.check((uplink.format, uplink.subtype, uplink.channels, uplink.samplerate) == ("FLAC", "PCM_16", 1, rate),
                      "The submitted uplink has a different encoding, rate or channel count")
        decoded = sum(len(block) for block in uplink.blocks(blocksize=65536, dtype="int16"))
        funding.check(decoded == len(uplink) == expected_samples, "Decoded uplink differs from the Nova submission")
    browser = funding.read(folder / "browser.json")
    funding.check(browser["channels"] == ["caller browser input", "remote after production render gain"]
                  and not browser["render_onsets"] and not browser["capture_gaps"], "Missing or contradictory receiver evidence")
    frames, pcm = 0, sha256()
    with sf.SoundFile(folder / "audio.flac") as audio:
        funding.check((audio.format, audio.subtype, audio.channels, audio.samplerate) == ("FLAC", "PCM_16", 2, browser["sample_rate"]),
                      "Unexpected receiver recording format")
        for block in audio.blocks(blocksize=65536, dtype="int16"):
            funding.check(not block[:, 1].any(), "The receiver recorded nonzero remote output")
            frames += len(block)
            pcm.update(block.astype("<i2", copy=False).tobytes())
    funding.check(0 < frames == browser["end_frame"] - browser["first_frame"] and pcm.hexdigest() == browser["observed_pcm_sha256"],
                  "Receiver PCM differs from the stored browser observation")
    sources = {item["source_id"]: item["source_sha256"] for item in config["caller_inputs"]}
    funding.check(all(sources.get(i["source_id"]) == i["source_sha256"] and i["start_frame"] < i["end_frame"]
                      for i in browser["inputs"]), "The scheduled browser inputs differ from the signed caller WAVs")
    # A buffer can be scheduled after the saved capture ends. Do not count it as played.
    contained = sum(browser["first_frame"] <= i["start_frame"] < i["end_frame"] <= browser["end_frame"]
                    for i in browser["inputs"])
    return decoded, frames, len(browser["inputs"]), contained


def no_bank_change(folder):
    path = (folder / "bank.sqlite").resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        funding.check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and snapshot(db) == fixture()
                      and db.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0,
                      "Persisted bank state differs from the original seeded call")


def official_charge(usage, listener, speaker, duration, tariff):
    rows = usage["request_meters"]
    ids = {r["fingerprint"]: r for r in rows}
    funding.check(usage["status"] == "complete" and not usage["missing_fields"] and usage["unexpected_endpoints"] == 0
                  and set(ids) in ({listener}, {listener, speaker}) and len(rows) == len(ids) == usage["requests"]
                  and usage["requests_by_endpoint"] == ({"listen": 1, "speak": 1} if speaker in ids else {"listen": 1})
                  and usage["request_set_sha256"] == sha256("\n".join(sorted(ids)).encode()).hexdigest(),
                  "Official requests do not match the local sockets exclusively")
    listen = ids[listener]
    funding.check(listen["endpoint"] == "listen" and Decimal(listen["processed_seconds"]) == duration > 0
                  and usage["stt_connection_seconds"] == [listen["processed_seconds"]]
                  and Decimal(usage["actual_processed_seconds"]) == duration
                  and usage["stt_seconds"] == int(duration.to_integral_value(rounding=ROUND_CEILING))
                  and usage["tts_characters"] == 0 and usage["tts_connection_characters"] == ([0] if speaker in ids else [])
                  and (speaker not in ids or (ids[speaker]["endpoint"], ids[speaker]["characters"],
                       Decimal(ids[speaker]["provider_cost_usd"])) == ("speak", 0, 0)),
                  "The provider's processed duration or synthesis units disagree with the decoded submission")
    listed = Decimal(listen["provider_cost_usd"])
    resolution = Decimal(usage["provider_cost_resolution_usd"])
    funding.check(0 < resolution <= Decimal(".00001") and 0 < listed == Decimal(usage["provider_cost_usd"])
                  and listed <= duration * tariff["stt_nusd_per_minute"] / (60 * USD) + resolution / 2
                  and (listed * USD).to_integral_value() == listed * USD, "Official cost or request precision exceeds the pinned tariff")
    return ids, int(listed * USD)


def proof(folder, batch):
    folder = Path(folder)
    config = funding.checked_admission(folder, batch)
    funding.check(all(config.get(k) == v for k, v in {**asdict(BY_BATCH[batch]), **study.study_protocol()}.items()),
                  "Assignment or study tariff differs from the admitted public draw")
    held = funding.read(folder / "settlement.json")
    funding.check(candidate(folder, held), "The original decision is not a positive listen-only hold")
    replay = funding.verify_archive_settlement(folder, batch)
    funding.check(replay["offline_speech_observation"] == held["speech"] and not study.reused_provider_identity(folder, batch),
                  "Original hold could not be reconstructed or a provider identity was reused")
    closings = sorted(folder.glob("[0-9][0-9][0-9]-closing.json"))
    n = len(closings)
    funding.check(n and [p.name for p in closings] == [f"{i:03}-closing.json" for i in range(1, n + 1)]
                  and len(list(folder.glob("[0-9][0-9][0-9]-usage.json"))) == n, "Incomplete or unpaired project observations")
    ticket = funding.read(folder / "ticket.json")
    model, original, (opening, closing_read, usage, units, ended) = funding.archived_costs(folder, ticket, n, config)
    funding.check(model == 0 and original == held["speech"] and units["complete"] is True and units["meter"] == SPEECH_METER
                  and all(units.get(k) == v for k, v in config["speech_tariff"].items()) and units["dob_recovery_submissions"] == [],
                  "Local speech or model evidence differs from the recorded hold")
    listen, = units["request_meters"]["stt"]
    speak, = units["request_meters"]["tts"]
    listener, speaker, samples, rate = listen["fingerprint"], speak["fingerprint"], listen["samples"], units["sample_rate"]
    seconds = (samples + rate - 1) // rate
    funding.check(all(re.fullmatch(r"[0-9a-f]{64}", x) for x in (listener, speaker)) and listener != speaker
                  and type(samples) is int and 0 < samples <= rate * config["caps"]["audio_seconds"]
                  and units["samples_per_connection"] == [samples] and type(speak["characters"]) is int and speak["characters"] == 0
                  and type(units["submitted_tts_characters"]) is int and units["submitted_tts_characters"] == 0
                  and units["rounded_seconds"] == seconds and units["regular_nusd"] == speech_cost_nusd(seconds, 0)
                  and units["buffered_nusd"] == speech_cost_nusd(seconds, 0, margin=True),
                  "Local fingerprints, submitted units or metered tariff disagree")
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines() if line.strip()]
    def only(kind):
        row, = [r for r in trace if r["kind"] == kind]
        return row

    meter = funding.read(folder / "meter.json")
    local = only("usage")
    funding.check(only("model_receipts")["events"] == [] and only("bank_audit")["events"] == []
                  and only("exploratory_db_diff")["changes"] == {} and meter["model_usage"]["complete"] is True
                  and only("stopped")["reason"] == meter["termination"] and only("stopped")["session_id"] == only("session_started")["session_id"]
                  and local["input_sample_rate"] == rate and samples <= local["reserved_input_samples"] <= rate * config["caps"]["audio_seconds"]
                  and local["reserved_tts_characters"] == 0
                  and not any(r["kind"] in {"agent_text", "tts_stream", "assistant_start", "assistant_end", "assistant_played", "playout_ack"} for r in trace),
                  "A model, bank, media meter or rendered turn contradicts the listen-only observation")
    no_bank_change(folder)
    decoded, frames, scheduled, contained = capture_evidence(folder, samples, rate, config)
    duration = Decimal(samples) / rate
    ids, cost = official_charge(usage, listener, speaker, duration, config["speech_tariff"])
    before, after = balance_amount(opening)[0], balance_amount(closing_read)[0]
    debit = before - after
    tolerance = _api_tolerance(usage, opening, closing_read)
    names = ["admission.json", "ticket.json", "opening.json", "ended.json", "meter.json", "trace.jsonl", "settlement.json",
             "bank.sqlite", "uplink.flac", "browser.json", "audio.flac"]
    if (folder / "network.json").is_file():
        media = funding.read(folder / "network.json").get("media_after")
        if media is not None:
            funding.check(media["submitted_stt_samples"] == samples and media["pipeline_decoded_samples"] == local["reserved_input_samples"],
                          "The captured network counters disagree with the submission or pipeline input")
        names.append("network.json")
    observed_holds = []
    previous_balance, previous_stamp = before, _time(ended)
    for i, path in enumerate(closings, 1):
        usefile = f"{i:03}-usage.json"
        balance, observed = funding.read(path), funding.read(folder / usefile)
        amount, stamp = balance_amount(balance)[0], _time(balance["utc"])
        requests = observed["request_meters"]
        funding.check(opening["project_fingerprint"] == balance["project_fingerprint"] == observed["project_fingerprint"]
                      and _time(observed["start_utc"]) == _time(opening["utc"]) < _time(ended) <= previous_stamp <= stamp == _time(observed["end_utc"])
                      and ("utc" not in observed or _time(observed["utc"]) >= stamp)
                      and 0 < Decimal(opening["balance_resolution_usd"]) <= Decimal(".00000001")
                      and 0 < Decimal(balance["balance_resolution_usd"]) <= Decimal(".00000001")
                      and previous_balance >= amount >= after and observed["unexpected_endpoints"] == 0
                      and observed["requests"] == len(requests) == len({r["fingerprint"] for r in requests})
                      and observed["requests_by_endpoint"] == dict(Counter(r["endpoint"] for r in requests))
                      and all("created" not in r or _time(observed["start_utc"]) <= _time(r["created"]) < stamp for r in requests)
                      and all(r["fingerprint"] in ids and r["endpoint"] == ids[r["fingerprint"]]["endpoint"]
                              for r in requests), "Foreign activity or conflicting project/UTC balance window")
        observed_holds.append({**held, "posted_project_delta_nusd": before - amount,
                               "largest_observed_project_debit_nusd": before - amount,
                               "speech": funding.speech_charge(opening, balance, observed, units, ended)})
        previous_balance, previous_stamp = amount, stamp
        names.extend((path.name, usefile))
    funding.check(debit == held["posted_project_delta_nusd"] == held["largest_observed_project_debit_nusd"],
                  "The independent project debit differs from the original accounting record")
    if debit <= tolerance or debit + tolerance < cost:
        raise previous.previous.PostingPending("The listen request still awaits its matching posted debit")
    funding.check(0 < debit <= study.CALL_BOUND.deepgram and abs(debit - cost) <= tolerance,
                  "Posted debit exceeds the source bound or rounding range of the isolated request")
    for name in (previous.INITIAL, INITIAL):
        if (folder / name).is_file():
            first = funding.read(folder / name)
            funding.check(first in observed_holds, "Preserved initial hold disagrees with the original ticket and recorded observations")
            names.append(name)
    return {"schema": 1, "rule": RULE, "accounting_source_sha256": sha256(previous.source_bytes(__file__)).hexdigest(),
            "previous_accounting_source_sha256": PREVIOUS_SHA, "acquisition_commit": config["source_commit"], "batch": batch,
            "ticket": ticket["ticket"], "plan_sha256": config["plan_sha256"], "original_status": "retained",
            "original_reason": held["speech"]["reason"], "status": "settled", "openai_nusd": 0, "deepgram_nusd": debit,
            "openai_held_nusd": 0, "deepgram_held_nusd": 0, "observation": n, "interval_utc": [opening["utc"], ended, closing_read["utc"]],
            "submitted_uplink_samples": samples, "decoded_uplink_samples": decoded, "pipeline_reserved_input_samples": local["reserved_input_samples"],
            "submitted_uplink_seconds": str(duration), "provider_processed_seconds": str(duration), "submitted_minus_processed_seconds": "0",
            "tts_characters": 0, "receiver_recorded_frames": frames, "remote_channel_silent": True,
            "scheduled_caller_buffers": scheduled, "caller_buffers_within_recording": contained, "database_unchanged": True,
            "listen_fingerprint": listener, "speak_fingerprint": speaker, "posted_speak_request": speaker in ids,
            "request_set_sha256": usage["request_set_sha256"], "request_total_nusd": cost, "posting_difference_nusd": debit - cost,
            "tolerance_nusd": tolerance, "evidence_sha256": {name: study.file_hash(folder / name) for name in names}}


def check_exclusive(folder):
    others = (previous.DECISION, previous.SUPPLEMENT, previous.previous.DECISION, previous.previous.SUPPLEMENT)
    funding.check(not any((folder / name).exists() for name in others), "An earlier accounting rule already decided this ticket")


def effective_bill(folder, batch=None):
    folder = Path(folder)
    if not (folder / SUPPLEMENT).is_file():
        return previous.effective_bill(folder, batch)
    check_exclusive(folder)
    expected = proof(folder, batch or folder.name)
    funding.check((folder / INITIAL).is_file() and previous.source_bytes(folder / SOURCE) == previous.source_bytes(__file__)
                  and funding.read(folder / DECISION) == funding.read(folder / SUPPLEMENT) == expected,
                  "The archived listen-only rule, receipts or supplemental decision changed")
    return expected


def save_once(path, content):
    if not path.exists():
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, path)
    funding.check(path.read_bytes() == content, f"Conflicting archived {path.name}")


def apply_locked(root, ledger, slot):
    """Called under study and call writer locks. Persist proof before the recoverable ledger commit."""
    folder = root / "results/local" / slot.batch
    expected = pinned_assignment(root, slot)
    funding.check(funding.checked_admission(folder, slot.batch) == {**expected, "plan_sha256": funding.plan_sha256(expected)},
                  "The canonical call differs from its signed study slot")
    with project_lock(ledger, exclusive=True):
        check_exclusive(folder)
        original = funding.read(folder / "settlement.json")
        funding.check(candidate(folder, original), "Only a positive listen-only hold can use this settlement")
        if not (folder / INITIAL).is_file():
            first = folder / previous.INITIAL
            save_once(folder / INITIAL, (first if first.is_file() else folder / "settlement.json").read_bytes())
        decision = proof(folder, slot.batch)
        row = funding.reservation(ledger, batch=slot.batch, config=expected)
        ticket, amount = decision["ticket"], Bound(0, decision["deepgram_nusd"])
        reserved = (ticket, "reserved", study.CALL_BOUND.llm, study.CALL_BOUND.deepgram, 0)
        settled = (ticket, "settled", 0, amount.deepgram, 0)
        funding.check(row and (row[:5] == reserved or row[:5] == settled and (folder / DECISION).is_file()),
                      "The ticket is missing, changed or settled by a different decision")
        save_once(folder / SOURCE, previous.source_bytes(__file__))
        previous.previous.same_decision(folder / DECISION, decision)
        ledger.settle(ticket, amount)
        ledger.export()
        previous.previous.same_decision(folder / SUPPLEMENT, decision)
        return decision


def completed(root, ledger, slot, inner):
    folder = root / "results/local" / slot.batch
    if not (folder / SUPPLEMENT).is_file():
        return previous.completed(root, ledger, slot, inner)
    if not (folder / "result.json").is_file():
        return False
    expected = pinned_assignment(root, slot)
    funding.check(funding.checked_admission(folder, slot.batch) == {**expected, "plan_sha256": funding.plan_sha256(expected)},
                  "Canonical admission differs from the recorded listen-only assignment")
    bill = effective_bill(folder, slot.batch)
    row = funding.reservation(ledger, batch=slot.batch, config=expected)
    funding.check(row and row[:5] == (bill["ticket"], "settled", 0, bill["deepgram_nusd"], 0),
                  "Canonical settlement differs from its listen-only receipt")
    return True


def finish(root, ledger, folder, slot, wait_seconds, inner):
    if (folder / DECISION).is_file() or (folder / SUPPLEMENT).is_file():
        return apply_locked(root, ledger, slot)
    if (folder / previous.DECISION).is_file():
        return previous.apply_locked(root, ledger, slot)
    original = funding.read(folder / "settlement.json") if (folder / "settlement.json").is_file() else {}
    deadline = monotonic() + wait_seconds
    if not previous.candidate(original):
        original = inner(root, ledger, folder, slot, wait_seconds)
    while candidate(folder, original):
        try:
            return apply_locked(root, ledger, slot)
        except previous.previous.PostingPending:
            remaining = deadline - monotonic()
            if remaining <= 0:
                return original
            sleep(min(5, remaining))
            original = inner(root, ledger, folder, slot, 0)
    if previous.candidate(original):
        return previous.finish(root, ledger, folder, slot, max(0, deadline - monotonic()), inner)
    return original


@contextmanager
def combined_adapter():
    with previous.previous.accounting_adapter():
        v1_completed, v1_finish = study.completed, study.finish_billing
        with (patch.object(study, "completed", lambda *a: completed(*a, v1_completed)),
              patch.object(study, "finish_billing", lambda *a: finish(*a, v1_finish))):
            yield


def review(archive_root, study_name):
    report = previous.review(archive_root, study_name)
    for row in report["rows"]:
        folder = Path(archive_root) / row["batch"]
        if (folder / SUPPLEMENT).is_file():
            funding.check(row["status"] == "retained", "Missing original listen-only hold")
            bill = effective_bill(folder, row["batch"])
            row.update(status="settled", acquisition_billing_status="retained", settlement_basis=RULE,
                       openai_nusd=0, deepgram_nusd=bill["deepgram_nusd"], openai_held_nusd=0, deepgram_held_nusd=0,
                       billing_reason=None, provider_processed_seconds=bill["provider_processed_seconds"],
                       submitted_minus_processed_seconds=bill["submitted_minus_processed_seconds"])
    report["settled"] = sum(r["status"] == "settled" for r in report["rows"])
    return report


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("live", "reconcile", "plan"):
        with combined_adapter():
            return study.main(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("audit", "settle", "review"))
    parser.add_argument("--batch", choices=BY_BATCH)
    parser.add_argument("--study", choices=SLOTS)
    parser.add_argument("--archive-root", type=Path)
    args = parser.parse_args(argv)
    if args.action == "review" and not args.study or args.action != "review" and not args.batch:
        parser.error("Select a study for review or a batch for audit or settlement")
    if args.archive_root and args.action == "settle":
        parser.error("Settlement uses the canonical checkout and ledger")
    try:
        local = ROOT / "results/local"
        if args.action == "review":
            print(json.dumps(review(args.archive_root or local, args.study), indent=2))
            return 0
        folder = (args.archive_root or local) / args.batch
        if not candidate(folder, funding.read(folder / "settlement.json")):
            return previous.main(argv)
        if args.action == "audit":
            check_exclusive(folder)
            supplemental = (folder / SUPPLEMENT).is_file()
            bill = effective_bill(folder, args.batch) if supplemental else proof(folder, args.batch)
            print(json.dumps({"read_only": True, "supplement_on_disk": supplemental, "reconstructed_decision": bill}, indent=2))
            return 0
        from web.check_receipt_model_journey import canonical_ledger
        with run_lock(ROOT / WINDOW), run_lock(folder):
            print(json.dumps(apply_locked(ROOT, canonical_ledger(), BY_BATCH[args.batch]), indent=2))
        return 0
    except (ValueError, TypeError, KeyError, OSError, AssertionError, ArithmeticError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
