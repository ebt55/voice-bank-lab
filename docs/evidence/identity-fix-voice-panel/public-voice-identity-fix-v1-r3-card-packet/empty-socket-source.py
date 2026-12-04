"""Recover the posted charge on a receipted empty listen socket; retain the previous disconnect rule."""

import argparse
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import re
import sys
from time import monotonic, sleep
from unittest.mock import patch

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path.cwd()))

from runner.budget import Bound, SPEECH_METER, USD
from runner.journal import run_lock
from runner.speech_lease import project_lock
from runner.waves import _api_tolerance, balance_amount
from tools import live_receipt_funding as funding, voice_study as study
from tools.voice_study_slots import BY_BATCH, SLOTS, WINDOW, pinned_assignment


def source_bytes(path):
    return Path(path).read_bytes().replace(b"\r\n", b"\n")


previous_path = Path(__file__).with_name("voice_study_accounting.py")
PREVIOUS_SHA = "66b5ef8c3a5dbcf1c6ae615d65d5cc36a3ed2350966f77003d33d8468c733463"
funding.check(sha256(source_bytes(previous_path)).hexdigest() == PREVIOUS_SHA, "The previous accounting rule changed")
previous_spec = spec_from_file_location("_public_voice_accounting_v1", previous_path)
previous = module_from_spec(previous_spec)
previous_spec.loader.exec_module(previous)

ROOT = Path(funding.__file__).resolve().parents[1]
RULE = "posted-empty-listen-socket-v1"
SOURCE = "empty-socket-source.py"
DECISION = "empty-socket-decision.json"
SUPPLEMENT = "empty-socket-supplement.json"
INITIAL = "empty-socket-initial-hold.json"
ARCHIVE_FILES = (*previous.ARCHIVE_FILES, SOURCE, DECISION, SUPPLEMENT, INITIAL)


def candidate(bill):
    return (bill.get("status") == "retained" and not bill.get("reason")
            and bill.get("openai_receipt_nusd") == 0 and bill.get("speech", {}).get("reason") == "inconsistent_local_submissions")


def browser_evidence(folder, config):
    import soundfile as sf
    browser = funding.read(folder / "browser.json")
    sources = {e["source_id"]: e["source_sha256"] for e in config["caller_inputs"]}
    funding.check(browser["channels"] == ["caller browser input", "remote after production render gain"]
                  and browser["inputs"] and not browser["render_onsets"] and not browser["capture_gaps"]
                  and all(sources.get(e["source_id"]) == e["source_sha256"] and
                          browser["first_frame"] <= e["start_frame"] < e["end_frame"] <= browser["end_frame"]
                          for e in browser["inputs"]), "The caller input or stereo transport evidence is incomplete")
    with sf.SoundFile(folder / "audio.flac") as audio:
        funding.check((audio.format, audio.subtype, audio.channels, audio.samplerate) ==
                      ("FLAC", "PCM_16", 2, browser["sample_rate"]) and len(audio) == browser["end_frame"] - browser["first_frame"],
                      "Recorded browser frames disagree with the stereo metadata")
        caller_audio = False
        for block in audio.blocks(blocksize=65536, dtype="int16"):
            funding.check(not block[:, 1].any(), "The remote browser channel contains delivered audio")
            caller_audio |= bool(block[:, 0].any())
        funding.check(caller_audio, "Missing rendered caller input on the local channel")
    return len(browser["inputs"])


def proof(folder, batch):
    folder = Path(folder)
    config = funding.checked_admission(folder, batch)
    slot = BY_BATCH[batch]
    funding.check(all(config.get(k) == v for k, v in study.study_protocol().items())
                  and (config["study"], config["case_id"], config["repeat"], config["arm"]) ==
                  (slot.study, slot.case_id, slot.repeat, slot.arm), "Unknown public assignment or tariff")
    held = funding.read(folder / "settlement.json")
    funding.check(candidate(held), "The original decision is not a zero-model empty-socket candidate")
    recovered = funding.verify_archive_settlement(folder, batch)
    funding.check(recovered["offline_speech_observation"] == held["speech"] and not study.reused_provider_identity(folder, batch),
                  "Original hold failed to replay or a provider identity was reused")
    closings = sorted(folder.glob("[0-9][0-9][0-9]-closing.json"))
    n = len(closings)
    funding.check(n and [p.name for p in closings] == [f"{i:03}-closing.json" for i in range(1, n + 1)],
                  "Incomplete recorded sequence of billing observations")
    ticket = funding.read(folder / "ticket.json")
    model, original_speech, args = funding.archived_costs(folder, ticket, n, config)
    opening, closing, usage, units, ended = args
    meter = funding.read(folder / "meter.json")
    funding.check(model == 0 and original_speech == held["speech"] and meter["termination"] == "caller_hangup"
                  and units["complete"] is True and units["meter"] == SPEECH_METER and
                  all(units.get(k) == v for k, v in config["speech_tariff"].items())
                  and units["samples_per_connection"] == [0] and units["dob_recovery_submissions"] == []
                  and all(type(units[k]) is int and units[k] == 0 for k in
                          ("rounded_seconds", "submitted_tts_characters", "regular_nusd", "buffered_nusd")),
                  "The admitted conversation does not have complete zero-unit local meters")
    stt, = units["request_meters"]["stt"]
    tts, = units["request_meters"]["tts"]
    listen_id, speak_id = stt["fingerprint"], tts["fingerprint"]
    funding.check(stt.get("samples") == tts.get("characters") == 0 and listen_id != speak_id
                  and all(re.fullmatch(r"[0-9a-f]{64}", x) for x in (listen_id, speak_id)),
                  "Both local zero-submission sockets must carry separate request fingerprints")
    trace = [json.loads(l) for l in (folder / "trace.jsonl").read_bytes().splitlines() if l.strip()]
    def only(kind):
        row, = (r for r in trace if r["kind"] == kind)
        return row
    funding.check(only("model_receipts")["events"] == [] and only("bank_audit")["events"] == []
                  and only("exploratory_db_diff")["changes"] == {}
                  and only("stopped")["reason"] == meter["termination"] and only("stopped")["session_id"] == only("session_started")["session_id"]
                  and only("usage")["reserved_input_samples"] == only("usage")["reserved_tts_characters"] == 0
                  and not any(r["kind"] in {"agent_text", "tts_stream", "assistant_played"} for r in trace),
                  "A terminal model, bank, speech or rendered turn contradicts a transport-only observation")
    speech = funding.read(folder / "speech.json")
    funding.check(not speech["matches"] and not speech["live_stt_segments"] and not (folder / "uplink.flac").exists(),
                  "Recognizer evidence contradicts the empty uplink")
    heard = browser_evidence(folder, config)

    ids = {r["fingerprint"]: r for r in usage["request_meters"]}
    funding.check(usage["status"] == "complete" and not usage["missing_fields"] and usage["unexpected_endpoints"] == 0
                  and set(ids) in ({listen_id}, {listen_id, speak_id}) and len(ids) == usage["requests"] == len(usage["request_meters"])
                  and usage["requests_by_endpoint"] == ({"listen": 1, "speak": 1} if speak_id in ids else {"listen": 1})
                  and ids[listen_id]["endpoint"] == "listen" and Decimal(ids[listen_id]["processed_seconds"]) == 0
                  and usage["stt_connection_seconds"] == [ids[listen_id]["processed_seconds"]]
                  and usage["stt_seconds"] == usage["tts_characters"] == 0 and Decimal(usage["actual_processed_seconds"]) == 0
                  and usage["tts_connection_characters"] == ([0] if speak_id in ids else [])
                  and (speak_id not in ids or (ids[speak_id]["endpoint"], ids[speak_id]["characters"]) == ("speak", 0))
                  and usage["request_set_sha256"] == sha256("\n".join(sorted(ids)).encode()).hexdigest(),
                  "Official request identities, endpoints or processed units differ from the empty local sockets")
    amounts = {finger: Decimal(row["provider_cost_usd"]) for finger, row in ids.items()}
    listed = Decimal(usage["provider_cost_usd"])
    funding.check(all(v.is_finite() and v >= 0 for v in amounts.values()) and sum(amounts.values()) == listed
                  and 0 < Decimal(usage["provider_cost_resolution_usd"]) <= Decimal(".00001")
                  and all(0 < Decimal(r["balance_resolution_usd"]) <= Decimal(".00000001") for r in (opening, closing)),
                  "Invalid per-request cost or project precision")
    before, after = balance_amount(opening)[0], balance_amount(closing)[0]
    drop = before - after
    tolerance = _api_tolerance(usage, opening, closing)
    funding.check(opening["project_fingerprint"] == closing["project_fingerprint"] == usage["project_fingerprint"]
                  and drop == held["posted_project_delta_nusd"] == held["largest_observed_project_debit_nusd"]
                  and 0 <= drop <= study.CALL_BOUND.deepgram, "The posted project debit or credit bound changed")
    if listed > 0 and (drop <= tolerance or drop + tolerance < listed * USD):
        raise previous.PostingPending("The empty-socket request cost is still awaiting its posted debit")
    funding.check(abs(drop - listed * USD) <= tolerance and (listed > 0 or drop == 0),
                  "Unattributed balance movement in the empty-socket window")

    names = ["admission.json", "ticket.json", "opening.json", "ended.json", "meter.json", "trace.jsonl",
             "speech.json", "browser.json", "audio.flac", "settlement.json"]
    for i, path in enumerate(closings, 1):
        usefile = f"{i:03}-usage.json"
        older, observed = funding.read(path), funding.read(folder / usefile)
        funding.check(older["project_fingerprint"] == observed["project_fingerprint"] == opening["project_fingerprint"]
                      and observed["start_utc"] == opening["utc"] and observed["end_utc"] == older["utc"]
                      and before >= balance_amount(older)[0] >= after and not observed["unexpected_endpoints"]
                      and all(r["fingerprint"] in ids for r in observed.get("request_meters", [])),
                      "An earlier observation records foreign activity or a larger debit")
        names.extend((path.name, usefile))
    if (folder / INITIAL).exists():
        first = funding.read(folder / INITIAL)
        funding.check(candidate(first) and (first["plan_sha256"], first["ticket"]) == (config["plan_sha256"], ticket["ticket"]),
                      "Preserved initial hold belongs to another assignment")
        names.append(INITIAL)
    return {"schema": 1, "rule": RULE, "accounting_source_sha256": sha256(source_bytes(__file__)).hexdigest(),
            "previous_accounting_source_sha256": PREVIOUS_SHA, "acquisition_commit": config["source_commit"],
            "batch": batch, "ticket": ticket["ticket"], "plan_sha256": config["plan_sha256"], "original_status": "retained",
            "original_reason": held["speech"]["reason"], "status": "settled", "openai_nusd": 0, "deepgram_nusd": drop,
            "openai_held_nusd": 0, "deepgram_held_nusd": 0, "observation": n,
            "interval_utc": [opening["utc"], ended, closing["utc"]], "locally_submitted_samples": 0,
            "provider_processed_seconds": ids[listen_id]["processed_seconds"], "submitted_minus_processed_seconds": "0",
            "tts_characters": 0, "caller_buffers": heard, "remote_channel_silent": True,
            "listen_fingerprint": listen_id, "speak_fingerprint": speak_id, "posted_speak_request": speak_id in ids,
            "request_set_sha256": usage["request_set_sha256"], "request_total_nusd": int(listed * USD),
            "posting_difference_nusd": drop - int(listed * USD), "tolerance_nusd": tolerance,
            "evidence_sha256": {name: study.file_hash(folder / name) for name in names}}


def effective_bill(folder, batch=None):
    folder = Path(folder)
    if not (folder / SUPPLEMENT).is_file():
        return previous.effective_bill(folder, batch)
    decision = proof(folder, batch or folder.name)
    funding.check(not (folder / previous.SUPPLEMENT).exists() and source_bytes(folder / SOURCE) == source_bytes(__file__)
                  and funding.read(folder / DECISION) == funding.read(folder / SUPPLEMENT) == decision,
                  "Changed or conflicting supplemental rule, evidence or decision")
    return decision


def apply_locked(root, ledger, slot):
    folder = root / "results/local" / slot.batch
    expected = pinned_assignment(root, slot)
    funding.check(funding.checked_admission(folder, slot.batch) == {**expected, "plan_sha256": funding.plan_sha256(expected)},
                  "The canonical study slot changed")
    with project_lock(ledger, exclusive=True):
        original = funding.read(folder / "settlement.json")
        funding.check(candidate(original) and not (folder / previous.DECISION).exists(), "The held ticket belongs to a different decision")
        if not (folder / INITIAL).exists():
            funding.save(folder / INITIAL, original)
        decision = proof(folder, slot.batch)
        row = funding.reservation(ledger, batch=slot.batch, config=expected)
        ticket = decision["ticket"]
        reserved = (ticket, "reserved", study.CALL_BOUND.llm, study.CALL_BOUND.deepgram, 0)
        posted = (ticket, "settled", 0, decision["deepgram_nusd"], 0)
        funding.check(row is not None and (row[:5] == reserved or row[:5] == posted and (folder / DECISION).is_file()),
                      "The canonical ticket differs from its original hold or supplemental decision")
        src = folder / SOURCE
        if not src.exists():
            from tempfile import NamedTemporaryFile
            import os
            with NamedTemporaryFile(dir=folder, delete=False) as tmp:
                tmp.write(source_bytes(__file__))
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, src)
        funding.check(source_bytes(src) == source_bytes(__file__), "A different accounting source owns this observation")
        previous.same_decision(folder / DECISION, decision)
        ledger.settle(ticket, Bound(0, decision["deepgram_nusd"]))
        ledger.export()
        previous.same_decision(folder / SUPPLEMENT, decision)
        return decision


def completed(root, ledger, slot, inner):
    folder = root / "results/local" / slot.batch
    if not (folder / SUPPLEMENT).is_file():
        return inner(root, ledger, slot)
    if not (folder / "result.json").is_file():
        return False
    expected = pinned_assignment(root, slot)
    funding.check(funding.checked_admission(folder, slot.batch) == {**expected, "plan_sha256": funding.plan_sha256(expected)},
                  "Canonical public assignment changed")
    bill = effective_bill(folder, slot.batch)
    row = funding.reservation(ledger, batch=slot.batch, config=expected)
    funding.check(row and row[:5] == (bill["ticket"], "settled", 0, bill["deepgram_nusd"], 0),
                  "Supplemental charge differs from the canonical ticket")
    return True


def finish(root, ledger, folder, slot, wait_seconds, inner):
    if (folder / DECISION).is_file():
        return apply_locked(root, ledger, slot)
    original = funding.read(folder / "settlement.json") if (folder / "settlement.json").exists() else {}
    deadline = monotonic() + wait_seconds
    if not candidate(original):
        original = inner(root, ledger, folder, slot, wait_seconds)
    while candidate(original):
        try:
            return apply_locked(root, ledger, slot)
        except previous.PostingPending:
            left = deadline - monotonic()
            if left <= 0:
                return original
            sleep(min(5, left))
            original = inner(root, ledger, folder, slot, 0)
    return original


@contextmanager
def combined_adapter():
    with previous.accounting_adapter():
        inner_completed, inner_finish = study.completed, study.finish_billing
        with (patch.object(study, "completed", lambda *a: completed(*a, inner_completed)),
              patch.object(study, "finish_billing", lambda *a: finish(*a, inner_finish))):
            yield


def review(archive_root, study_name):
    report = previous.review(archive_root, study_name)
    for row in report["rows"]:
        folder = Path(archive_root) / row["batch"]
        if (folder / SUPPLEMENT).is_file():
            bill = effective_bill(folder, row["batch"])
            funding.check(row["status"] == "retained", "The original setup hold must remain archived")
            row.update(status="settled", acquisition_billing_status="retained", settlement_basis=RULE, openai_nusd=0,
                       deepgram_nusd=bill["deepgram_nusd"], openai_held_nusd=0, deepgram_held_nusd=0, billing_reason=None,
                       provider_processed_seconds=bill["provider_processed_seconds"], submitted_minus_processed_seconds="0")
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
        parser.error("Select a study to review or a fixed batch to audit or settle")
    if args.archive_root and args.action == "settle":
        parser.error("Only the existing canonical ledger can be settled")
    try:
        local = ROOT / "results/local"
        if args.action == "review":
            print(json.dumps(review(args.archive_root or local, args.study), indent=2))
            return 0
        folder = (args.archive_root or local) / args.batch
        if not candidate(funding.read(folder / "settlement.json")):
            return previous.main(argv)
        if args.action == "audit":
            result = effective_bill(folder, args.batch) if (folder / SUPPLEMENT).exists() else proof(folder, args.batch)
            print(json.dumps({"read_only": True, "supplement_on_disk": (folder / SUPPLEMENT).exists(), "reconstructed_decision": result}, indent=2))
            return 0
        from web.check_receipt_model_journey import canonical_ledger
        ledger = canonical_ledger()
        with run_lock(ROOT / WINDOW), run_lock(folder):
            decision = apply_locked(ROOT, ledger, BY_BATCH[args.batch])
        print(json.dumps(decision, indent=2))
        return 0
    except (ValueError, KeyError, OSError, AssertionError, ArithmeticError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
