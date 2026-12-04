"""Reconcile a posted charge when a disconnected Nova socket processed less than its archived input."""

import argparse
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from unittest.mock import patch

# The operator may run this script from a separately versioned source tree, with the installed checkout as cwd.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path.cwd()))

from runner.budget import Bound, USD
from runner.journal import run_lock
from runner.speech_lease import project_lock
from runner.waves import _api_tolerance, balance_amount
from tools import live_receipt_funding as funding, voice_study as study
from tools.voice_study_slots import BY_BATCH, SLOTS, WINDOW, pinned_assignment


ROOT = Path(funding.__file__).resolve().parents[1]
RULE = "matched-posted-charge-for-partially-processed-disconnected-socket-v1"
PEER_REASON = "peer_disconnect_processed_samples_differ"
SOURCE = "accounting-source.py"
DECISION = "accounting-decision.json"
SUPPLEMENT = "accounting-supplement.json"
INITIAL = "accounting-initial-hold.json"
ARCHIVE_FILES = (SOURCE, DECISION, SUPPLEMENT, INITIAL)


class PostingPending(ValueError):
    """The charge is not yet large enough to account for the observed provider requests."""


def rule_source():
    return Path(__file__).read_bytes().replace(b"\r\n", b"\n")


def is_candidate(bill):
    return (bill.get("status") == "retained" and not bill.get("reason")
            and bill.get("speech", {}).get("reason") == PEER_REASON and type(bill.get("openai_receipt_nusd")) is int)


def proof(folder, batch):
    """Replay the original refusal, then match only the provider-processed units and posted monetary debit."""
    folder = Path(folder)
    slot = BY_BATCH[batch]
    config = funding.checked_admission(folder, batch)
    funding.check(all(config.get(k) == v for k, v in study.study_protocol().items()) and
                  (config["study"], config["subject"], config["repeat"]) == (slot.study, slot.subject, slot.repeat),
                  "Unexpected public study tariff or assignment")
    original = funding.read(folder / "settlement.json")
    funding.check(is_candidate(original), "The original decision is not an attributed partial-processing disconnect")
    verified = funding.verify_archive_settlement(folder, batch)
    funding.check(verified.get("offline_speech_observation") == original["speech"],
                  "Raw receipts do not reproduce the original retained decision")
    funding.check(not study.reused_provider_identity(folder, batch), "A provider receipt also appears in a different public call")

    closings = sorted(folder.glob("[0-9][0-9][0-9]-closing.json"))
    n = len(closings)
    funding.check(n and [p.name for p in closings] == [f"{i:03}-closing.json" for i in range(1, n + 1)],
                  "The recorded sequence of project readings is incomplete")
    ticket = funding.read(folder / "ticket.json")
    model, previous, args = funding.archived_costs(folder, ticket, n, config)
    opening, closing, usage, meter, ended = args
    funding.check(previous == original["speech"] and model is not None and model == original["openai_receipt_nusd"],
                  "Both provider receipts must belong to the original held ticket")
    start_usd, _ = balance_amount(opening)
    close_usd, _ = balance_amount(closing)
    debit = start_usd - close_usd
    bounds = funding.model_profile(config)[2]
    funding.check(debit == original["posted_project_delta_nusd"] == original["largest_observed_project_debit_nusd"],
                  "Project debit differs from the original window or an earlier observation")

    stt, = meter["request_meters"]["stt"]
    tts, = meter["request_meters"]["tts"]
    units = {row["fingerprint"]: row for row in usage["request_meters"]}
    listener, speaker = units[stt["fingerprint"]], units[tts["fingerprint"]]
    duration = Decimal(listener["processed_seconds"])
    submitted = stt["samples"]
    # The original decision reaches PEER_REASON only after independently decoding the entire submitted uplink,
    # matching it to local meters, verifying the single session/ticket, and matching both exact request fingerprints.
    difference = Decimal(submitted) / meter["sample_rate"] - duration
    funding.check(duration > 0 and difference > 0, "Provider processing must be positive and below the measured submitted input")
    resolution = Decimal(usage["provider_cost_resolution_usd"])
    funding.check(0 < resolution <= Decimal(".00001") and all(
        0 < Decimal(r["balance_resolution_usd"]) <= Decimal(".00000001") for r in (opening, closing)),
        "Unknown project or request cost precision")
    stt_cost, tts_cost = (Decimal(r["provider_cost_usd"]) for r in (listener, speaker))
    caps = config["speech_tariff"]
    funding.check(0 < stt_cost <= duration * caps["stt_nusd_per_minute"] / (60 * USD) + resolution / 2 and
                  0 < tts_cost <= Decimal(tts["characters"] * caps["tts_nusd_per_character"]) / USD + resolution / 2,
                  "Official endpoint cost exceeds the pinned list-price tariff")
    cost = (stt_cost + tts_cost) * USD
    tolerance = _api_tolerance(usage, opening, closing)
    if debit <= tolerance or debit + tolerance < cost:
        raise PostingPending("The posted project debit does not yet cover the two official requests")
    funding.check(0 < debit <= bounds.deepgram and abs(debit - cost) <= tolerance,
                  "Posted project debit exceeds its bound or cannot be isolated to this call")

    filenames = ["admission.json", "ticket.json", "trace.jsonl", "meter.json", "uplink.flac", "opening.json",
                 "ended.json", "settlement.json"]
    for i, path in enumerate(closings, 1):
        old_close = funding.read(path)
        old_usage_name = f"{i:03}-usage.json"
        old_usage = funding.read(folder / old_usage_name)
        funding.check(old_close["project_fingerprint"] == old_usage["project_fingerprint"] == opening["project_fingerprint"]
                      and old_usage["start_utc"] == opening["utc"] and old_usage["end_utc"] == old_close["utc"]
                      and start_usd >= balance_amount(old_close)[0] >= close_usd
                      and not old_usage.get("unexpected_endpoints") and
                      all(row.get("fingerprint") in units for row in old_usage.get("request_meters", ())),
                      "An earlier observation contains activity outside the final request set")
        filenames.extend((path.name, old_usage_name))
    if (folder / INITIAL).exists():
        first = funding.read(folder / INITIAL)
        funding.check(is_candidate(first) and (first.get("ticket"), first.get("plan_sha256")) ==
                      (ticket["ticket"], config["plan_sha256"]), "Initial hold differs from the same disconnected assignment")
        filenames.append(INITIAL)
    return {"schema": 1, "rule": RULE, "accounting_source_sha256": sha256(rule_source()).hexdigest(),
            "batch": batch, "ticket": ticket["ticket"], "plan_sha256": config["plan_sha256"],
            "acquisition_commit": config["source_commit"], "status": "settled", "original_status": "retained",
            "original_reason": PEER_REASON, "observation": n, "interval_utc": [opening["utc"], ended, closing["utc"]],
            "openai_nusd": model, "deepgram_nusd": debit, "openai_held_nusd": 0, "deepgram_held_nusd": 0,
            "listen_fingerprint": stt["fingerprint"], "speak_fingerprint": tts["fingerprint"],
            "request_set_sha256": usage["request_set_sha256"], "submitted_uplink_samples": submitted,
            "submitted_uplink_seconds": str(Decimal(submitted) / meter["sample_rate"]),
            "provider_processed_seconds": str(duration),
            "submitted_minus_processed_seconds": str(difference),
            "tts_characters": tts["characters"], "listen_cost_usd": str(stt_cost), "speak_cost_usd": str(tts_cost),
            "request_total_nusd": int(cost), "posting_difference_nusd": debit - int(cost), "tolerance_nusd": tolerance,
            "evidence_sha256": {name: study.file_hash(folder / name) for name in filenames}}


def effective_bill(folder, batch=None):
    folder = Path(folder)
    original = funding.read(folder / "settlement.json")
    if not (folder / SUPPLEMENT).is_file():
        return original
    expected = proof(folder, batch or folder.name)
    funding.check((folder / SOURCE).read_bytes().replace(b"\r\n", b"\n") == rule_source()
                  and funding.read(folder / DECISION) == funding.read(folder / SUPPLEMENT) == expected,
                  "The supplemental accounting decision, archived rule source or raw receipts changed")
    return expected


def save_rule(folder):
    dest = folder / SOURCE
    if not dest.is_file():
        with NamedTemporaryFile(dir=folder, delete=False) as tmp:
            tmp.write(rule_source())
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, dest)
    funding.check(dest.read_bytes().replace(b"\r\n", b"\n") == rule_source(), "Another accounting revision already owns this observation")


def same_decision(path, value):
    if path.exists():
        funding.check(funding.read(path) == value, "The original supplemental decision cannot be changed")
    else:
        funding.save(path, value)


def apply_locked(root, ledger, slot):
    """The caller holds both study writer locks. The saved decision survives a crash before or after SQLite commit."""
    folder = root / "results/local" / slot.batch
    expected = pinned_assignment(root, slot)
    funding.check(funding.checked_admission(folder, slot.batch) == {**expected, "plan_sha256": funding.plan_sha256(expected)},
                  "Canonical admission differs from the original phase plan")
    with project_lock(ledger, exclusive=True):
        original = funding.read(folder / "settlement.json")
        funding.check(is_candidate(original), "Only the recorded disconnected-socket hold qualifies for this settlement")
        if not (folder / INITIAL).exists():
            funding.save(folder / INITIAL, original)
        decision = proof(folder, slot.batch)
        amount = Bound(decision["openai_nusd"], decision["deepgram_nusd"])
        row = funding.reservation(ledger, batch=slot.batch, config=expected)
        ticket = decision["ticket"]
        reserved = (ticket, "reserved", study.CALL_BOUND.llm, study.CALL_BOUND.deepgram, 0)
        posted = (ticket, "settled", amount.llm, amount.deepgram, 0)
        funding.check(row is not None and (row[:5] == reserved or (row[:5] == posted and (folder / DECISION).is_file())),
                      "Canonical ticket is missing, changed, or already settled through a different decision")
        save_rule(folder)
        same_decision(folder / DECISION, decision)
        ledger.settle(ticket, amount)
        ledger.export()
        same_decision(folder / SUPPLEMENT, decision)
        return decision


def completed(root, ledger, slot, original_completed):
    folder = root / "results/local" / slot.batch
    if not (folder / SUPPLEMENT).exists():
        return original_completed(root, ledger, slot)
    if not (folder / "result.json").exists():
        return False
    expected = pinned_assignment(root, slot)
    config = funding.checked_admission(folder, slot.batch)
    funding.check(config == {**expected, "plan_sha256": funding.plan_sha256(expected)}, "Archived study slot changed")
    bill = effective_bill(folder, slot.batch)
    row = funding.reservation(ledger, batch=slot.batch, config=config)
    funding.check(row is not None and row[:5] == (bill["ticket"], "settled", bill["openai_nusd"], bill["deepgram_nusd"], 0),
                  "Supplemental evidence differs from the original canonical ticket")
    return True


def finish(root, ledger, folder, slot, wait_seconds, original_finish):
    if (folder / SUPPLEMENT).is_file() or (folder / DECISION).is_file():
        return apply_locked(root, ledger, slot)
    original = funding.read(folder / "settlement.json") if (folder / "settlement.json").is_file() else {}
    deadline = monotonic() + wait_seconds
    if not is_candidate(original):
        original = original_finish(root, ledger, folder, slot, wait_seconds)
    while is_candidate(original):
        try:
            return apply_locked(root, ledger, slot)
        except PostingPending:
            left = deadline - monotonic()
            if left <= 0:
                return original
            sleep(min(5, left))
            original = original_finish(root, ledger, folder, slot, 0)
    return original


@contextmanager
def accounting_adapter():
    # The registered source tree stays immutable. Only completion and monetary reconciliation use the supplementary rule.
    original_completed, original_finish = study.completed, study.finish_billing
    with (patch.object(study, "completed", lambda *args: completed(*args, original_completed)),
          patch.object(study, "finish_billing", lambda *args: finish(*args, original_finish))):
        yield


def review(archive_root, study_name):
    report = study.review(archive_root, study_name)
    for row in report["rows"]:
        folder = Path(archive_root) / row["batch"]
        if (folder / SUPPLEMENT).is_file():
            bill = effective_bill(folder, row["batch"])
            funding.check(row["status"] == "retained", "A supplement must preserve its original held acquisition")
            row.update(status=bill["status"], acquisition_billing_status="retained", settlement_basis=RULE,
                       openai_nusd=bill["openai_nusd"], deepgram_nusd=bill["deepgram_nusd"],
                       openai_held_nusd=0, deepgram_held_nusd=0, billing_reason=None,
                       provider_processed_seconds=bill["provider_processed_seconds"],
                       submitted_minus_processed_seconds=bill["submitted_minus_processed_seconds"])
    report["settled"] = sum(r["status"] == "settled" for r in report["rows"])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("audit", "settle", "live", "reconcile", "review"))
    parser.add_argument("--batch", choices=BY_BATCH)
    parser.add_argument("--study", choices=SLOTS)
    parser.add_argument("--archive-root", type=Path, help="Parent of fixed batch directories for offline audit or review")
    parser.add_argument("--frontend", type=Path, default=ROOT / "web")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--expect-plan")
    parser.add_argument("--posting-wait", type=int, default=120)
    args = parser.parse_args(argv)
    if args.action in ("audit", "settle") and not args.batch or args.action in ("live", "reconcile", "review") and not args.study:
        parser.error("Choose the fixed batch for audit/settle or the study for live/reconcile/review")
    if args.archive_root and args.action not in ("review", "audit"):
        parser.error("Only offline audit and review accept an archive directory")
    if args.posting_wait < 0 or args.limit is not None and (args.limit <= 0 or args.action != "live"):
        parser.error("Use a positive live limit and nonnegative posting wait")
    try:
        local = ROOT / "results/local"
        if args.action == "audit":
            folder = (args.archive_root or local) / args.batch
            bill = effective_bill(folder, args.batch) if (folder / SUPPLEMENT).is_file() else proof(folder, args.batch)
            print(json.dumps({"read_only": True, "supplement_on_disk": (folder / SUPPLEMENT).is_file(),
                              "reconstructed_decision": bill}, indent=2))
            return 0
        if args.action == "review":
            print(json.dumps(review(args.archive_root or local, args.study), indent=2))
            return 0
        from web.check_receipt_model_journey import canonical_ledger
        ledger = canonical_ledger()
        if args.action == "settle":
            with run_lock(ROOT / WINDOW), run_lock(local / args.batch):
                decision = apply_locked(ROOT, ledger, BY_BATCH[args.batch])
            print(json.dumps(decision, indent=2))
            return 0
        with accounting_adapter():
            if args.action == "reconcile":
                return study.reconcile_study(ROOT, ledger, args.study, args.posting_wait)
            return study.run_study(ROOT, ledger, args.study, args.frontend.resolve(), limit=args.limit,
                                   wait_seconds=args.posting_wait, expected=args.expect_plan)
    except (ValueError, KeyError, OSError, AssertionError, ArithmeticError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
