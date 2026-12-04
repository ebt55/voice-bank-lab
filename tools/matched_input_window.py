"""Open, inspect and reconcile the separate acoustic window of the public matched-input pilot."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from runner import deepgram_billing
from runner.budget import atomic_lines, attempt_ticket, dollars
from runner.journal import run_lock
from runner.matched_input_pilot import AREA, FIRST_MODEL, FIRST_SPEECH, SOURCE_LIMIT, owner_ledger, speech_tickets
from runner.speech_lease import project_lock
from runner.waves import _api_tolerance, _posted_pilot, _settle_records, _utc, balance_amount, json_text
from tools.live_receipt_funding import plan_sha256, read


class WindowError(ValueError):
    """Safe status text for an acquisition or settlement prerequisite."""


def require(condition, message):
    if not condition:
        raise WindowError(message)


def private_out(owner_root):
    return owner_root / "results/local/matched-input-pilot"


def _preparation(owner_root, evidence):
    from tools.matched_input_speech import load_manifest

    settled = read(owner_root / "results/local/matched-input-speech/settlement.json")
    require(settled.get("status") == "posted", "Caller preparation has not posted.")
    protocol = read(evidence / "protocol.json")
    protocol_hash = protocol["protocol_sha256"]
    require(plan_sha256({k: v for k, v in protocol.items() if k != "protocol_sha256"}) == protocol_hash,
            "The recorded enrollment protocol changed.")
    manifest = load_manifest(evidence / "recognized.json")
    require(settled.get("protocol_sha256") == protocol_hash
            and settled.get("recognition_manifest_sha256") == manifest["manifest_sha256"],
            "The speech preparation receipt differs from the recognized corpus or enrollment.")
    amounts = [settled.get(k) for k in ("asr_nusd", "caller_synthesis_nusd")]
    require(all(type(n) is int and n >= 0 for n in amounts) and sum(amounts) <= SOURCE_LIMIT
            and type(settled.get("requests")) is int and settled["requests"] > 0,
            "Caller preparation has incomplete or out-of-scope charges.")
    return {
        "protocol_sha256": protocol_hash,
        "recognition_manifest_sha256": manifest["manifest_sha256"],
        "journal_manifest_sha256": plan_sha256(manifest),
        "preparation_receipt_sha256": plan_sha256(settled),
        "preparation_end_utc": settled["end_utc"],
    }


def _journal_counts(out):
    result = {"planned_calls": 78, "planned_acoustic_calls": 26, "terminal_calls": 0,
              "started_acoustic_attempts": 0, "terminal_acoustic_calls": 0}
    path = out / ".run.sqlite"
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for plan, state, attempt in db.execute("SELECT plan,state,attempt FROM jobs"):
                result["terminal_calls"] += state == "done"
                if json.loads(plan)[1] == "clean":
                    result["started_acoustic_attempts"] += attempt
                    result["terminal_acoustic_calls"] += state == "done"
    return result


def open_window(owner_root, *, evidence=AREA, reader=deepgram_billing):
    out = private_out(owner_root)
    ledger = owner_ledger(owner_root)
    with run_lock(owner_root / ".work/measured-run"), project_lock(ledger, exclusive=True):
        seal = _preparation(owner_root, evidence)
        path = out / "opening.json"
        if path.is_file():
            existing = read(path)
            require(existing.get("matched_input_preparation") == seal, "Existing opening uses different preparation evidence.")
            balance_amount(existing)
            return status(owner_root)
        require(not any((out / p).exists() for p in (".run.sqlite", "ended.json", "billing-decision.json")),
                "Existing pilot state lacks its original opening. Preserve the existing reservations.")
        with closing(ledger._db()) as db:
            require(not db.execute("SELECT 1 FROM owner_windows WHERE state IN ('open','ready')").fetchone(),
                    "A different measured speech window is active.")
        balances = ledger.balances()
        require(balances["openai"] >= FIRST_MODEL and balances["deepgram_source"] >= FIRST_SPEECH
                and balances["calibration"] >= FIRST_MODEL + FIRST_SPEECH,
                "Remaining prepaid project credit does not cover the enrolled first attempts.")
        opening = reader.observe_balance(owner_root)
        available, _ = balance_amount(opening)
        require(available >= FIRST_SPEECH, "The official speech balance does not cover the enrolled acoustic calls.")
        require(_utc(seal["preparation_end_utc"]) <= _utc(opening["utc"]), "The two speech windows overlap.")
        atomic_lines(path, [{**opening, "matched_input_preparation": seal}])
        return status(owner_root)


def _official_sockets(usage):
    meters = usage.get("request_meters")
    require(isinstance(meters, list) and meters and len(meters) == usage.get("requests"),
            "Official per-request records are incomplete.")
    official = {}
    costs = Decimal(0)
    for meter in meters:
        identity = meter.get("fingerprint")
        require(isinstance(identity, str) and re.fullmatch(r"[0-9a-f]{64}", identity) and identity not in official
                and meter.get("endpoint") in {"listen", "speak"} and meter.get("provider_cost_usd") is not None,
                "Official socket identity, endpoint or charges are incomplete.")
        official[identity] = meter
        cost = Decimal(str(meter["provider_cost_usd"]))
        require(cost.is_finite() and cost >= 0, "An official request lacks a comparable charge.")
        costs += cost
    require(Counter(item["endpoint"] for item in meters) == usage.get("requests_by_endpoint")
            and sha256("\n".join(sorted(official)).encode()).hexdigest() == usage.get("request_set_sha256")
            and costs == Decimal(str(usage["provider_cost_usd"])), "Official socket totals differ from the usage summary.")
    return official


def _local_sockets(ledger, out, batch, expected, seal):
    """Read each attempted socket once. Missing identities cannot support a clock-aligned query."""
    local = {}
    residuals = []
    with closing(sqlite3.connect((out / ".run.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as journal, closing(ledger._db()) as db:
        run_id, config = journal.execute("SELECT id,config FROM run").fetchone()
        require(batch == "calibration/" + run_id
                and json.loads(config)["recognized_manifest_sha256"] == seal["journal_manifest_sha256"],
                "The journal does not belong to this recognition manifest.")
        visited = set()
        for job, plan, last_attempt, raw in journal.execute("SELECT id,plan,attempt,record FROM jobs ORDER BY id"):
            if json.loads(plan)[1] != "clean":
                continue
            for attempt in range(1, last_attempt + 1):
                ticket = attempt_ticket(run_id, job, attempt)
                visited.add(ticket)
                sidecar = out / "speech-attempts" / (ticket + ".json")
                final_record = json.loads(raw or "{}") if attempt == last_attempt else {}
                receipt = final_record
                if sidecar.is_file():
                    receipt = read(sidecar)
                    require(receipt.get("call_id") == f"{run_id}-{job+1}" and receipt.get("attempt") == attempt,
                            "A speech receipt belongs to another attempt.")
                    units = receipt.get("speech_billing") or {}
                    final_units = final_record.get("speech_billing") or {}
                    require(not final_units or final_units == units, "The journal and attempt receipt disagree.")
                else:
                    units = receipt.get("speech_billing") or {}
                statement = "SELECT samples,characters,regular FROM speech_submissions WHERE ticket=?"
                saved = db.execute(statement, (ticket,)).fetchone()
                if saved is None and units.get("complete") is True:
                    # Recover a crash after the durable attempt or journal receipt and before its meter was booked.
                    ledger.audio_estimate(ticket, receipt)
                    saved = db.execute(statement, (ticket,)).fetchone()
                require(saved and saved[0], "An acoustic attempt lacks attributable ledger counters.")
                samples = json.loads(saved[0])
                remaining = Counter(("listen", n) for n in samples)
                remaining[("speak", saved[1])] += 1
                if not units:
                    # A charged failed attempt in older journals may retain its measured counters only.
                    # Keep these counters separate from exact request identities.
                    residuals.extend(remaining.elements())
                    continue
                require(units.get("complete") is True and samples == units.get("samples_per_connection")
                        and saved[1:] == (units.get("submitted_tts_characters"), units.get("regular_nusd")),
                        "An acoustic attempt and its ledger meter do not agree.")
                meters = units.get("request_meters") or {}
                for kind, unit, endpoint in (("stt", "samples", "listen"), ("tts", "characters", "speak")):
                    sockets = meters.get(kind, [])
                    recorded = Counter(samples) if kind == "stt" else Counter([saved[1]])
                    submitted = Counter(socket.get(unit) for socket in sockets)
                    require(not (submitted - recorded), "Local socket units differ from the ledger.")
                    for socket in sockets:
                        identity = socket.get("fingerprint")
                        if identity is None:
                            continue
                        require(isinstance(identity, str) and re.fullmatch(r"[0-9a-f]{64}", identity)
                                and identity not in local, "Duplicate or invalid local acoustic request identity.")
                        local[identity] = (endpoint, socket[unit])
                        remaining[(endpoint, socket[unit])] -= 1
                residuals.extend(remaining.elements())
    require(visited == expected, "The acoustic ledger and enrolled attempt set differ.")
    return local, residuals


def _compare_meters(usage, local, residuals):
    official = _official_sockets(usage)
    absent_zero = Counter()
    for identity, (endpoint, submitted) in local.items():
        provider = official.get(identity, {})
        if not provider and submitted == 0:
            # A locally opened websocket can close without submitting any characters or audio.
            # Its known identity earns no official-request or charge credit.
            absent_zero[endpoint] += 1
            continue
        require(provider.get("endpoint") == endpoint, "A local socket is missing from this official billing interval.")
        if endpoint == "listen":
            seconds = Decimal(str(provider["processed_seconds"]))
            require(seconds.is_finite() and 0 <= seconds <= Decimal(submitted) / 16000 + Decimal(".001"),
                    "An official STT socket exceeds the locally submitted audio.")
        else:
            require(submitted == provider.get("characters"), "A TTS socket's submitted characters differ.")
    rest = {k: v for k, v in official.items() if k not in local}
    residual_coverage = _residual_coverage(rest, residuals)
    residual_coverage["unreported_zero_character_tts"] += absent_zero["speak"]
    residual_coverage["unreported_zero_sample_stt"] += absent_zero["listen"]
    return {"official_requests": len(official), "identity_matched_requests": len(local) - sum(absent_zero.values()),
            "known_ids_without_official_zero_unit_request": sum(absent_zero.values()),
            **residual_coverage, "provider_query_padding_seconds": usage.get("provider_query_padding_seconds", 0)}


def _residual_coverage(meters, residuals):
    """Keep unmatched attempt counters distinct from independently captured socket identities."""
    assigned = set()
    counts = Counter()
    for meter in meters.values():
        candidates = []
        for i, (kind, units) in enumerate(residuals):
            if kind != meter["endpoint"]:
                continue
            if kind == "speak":
                fits = meter["characters"] == units
            else:
                observed = Decimal(str(meter["processed_seconds"]))
                submitted = Decimal(units) / 16000
                fits = (observed.is_finite() and 0 <= observed <= submitted + Decimal(".001")
                        and observed.to_integral_value(rounding=ROUND_CEILING)
                        == submitted.to_integral_value(rounding=ROUND_CEILING))
            if fits and (units or Decimal(str(meter["provider_cost_usd"])) == 0):
                candidates.append(i)
        require(len(candidates) == 1 and candidates[0] not in assigned,
                "An official residual socket lacks a unique matching attempt counter.")
        assigned.add(candidates[0])
        counts[meter["endpoint"]] += 1
    absent = [u for i, u in enumerate(residuals) if i not in assigned]
    require(all(units == 0 for _, units in absent),
            "A positive local speech counter has no attributable official request.")
    return {"counter_only_requests": len(assigned), "counter_only_stt_requests": counts["listen"],
            "counter_only_tts_requests": counts["speak"],
            "unreported_zero_character_tts": absent.count(("speak", 0)),
            "unreported_zero_sample_stt": absent.count(("listen", 0))}



def _attributed_usage(owner, reader, opening, closing_read, end, local, residuals):
    """Only known local IDs can join the billing cohort outside the original acquisition interval."""
    project = opening.get("project_fingerprint")
    require(project and closing_read.get("project_fingerprint") == project, "The official balance projects differ.")
    start = opening["utc"]
    direct = reader.observe_usage(owner, start, end, include_request_meters=True)
    require(direct.get("project_fingerprint") == project and direct.get("start_utc") == start
            and direct.get("end_utc") == end and not direct.get("unexpected_endpoints"),
            "The official usage project or interval differs.")
    observed = {m.get("fingerprint") for m in direct.get("request_meters", [])}
    required_ids = {identity for identity, (_, submitted) in local.items() if submitted > 0}
    if len(observed) != direct.get("requests") or not (required_ids - observed):
        return direct
    narrow_meters = {m["fingerprint"]: m for m in direct.get("request_meters", [])}
    # Before extending time boundaries, every positive residual must already be present,
    # and no other narrow request may match the counters. Ambiguity holds the booking.
    _residual_coverage({k: v for k, v in narrow_meters.items() if k not in local}, residuals)
    margin = timedelta(seconds=90)
    query_start, query_end = (_utc(start) - margin).isoformat(), (_utc(end) + margin).isoformat()
    expanded = reader.observe_usage(owner, query_start, query_end, include_request_meters=True)
    expanded_ids = set(_official_sockets(expanded))
    require(expanded.get("start_utc") == query_start and expanded.get("end_utc") == query_end
            and expanded.get("project_fingerprint") == project and expanded.get("status") == "complete"
            and not expanded.get("unexpected_endpoints") and observed | required_ids <= expanded_ids <= observed | set(local),
            "Clock alignment may only add independently recorded local acoustic request identities.")
    padded_meters = {m["fingerprint"]: m for m in expanded["request_meters"]}
    require(all(padded_meters[k] == v for k, v in narrow_meters.items()),
            "The official residual or known socket changed between usage observations.")
    # The canonical pilot validator takes local acquisition bounds. Preserve the actual
    # provider query bounds and its narrow predecessor alongside the attributed meters.
    return {**expanded, "start_utc": start, "end_utc": end, "provider_query_start_utc": query_start,
            "provider_query_end_utc": query_end, "provider_query_padding_seconds": 90,
            "narrow_request_set_sha256": direct.get("request_set_sha256"),
            "narrow_requests": direct.get("requests"), "source": "Official acquisition-interval meters, plus independently recorded same-project request IDs from the padded query"}


def _post_with_zero_submissions(ledger, batch, opening, closing_read, usage, expected, coverage):
    """Settle only observed requests when a measured zero-unit stream has no official request."""
    before, precision = balance_amount(opening)
    after, closing_precision = balance_amount(closing_read)
    require(precision == closing_precision and opening["project_fingerprint"] == closing_read["project_fingerprint"]
            == usage.get("project_fingerprint") and opening["utc"] == usage["start_utc"]
            and _utc(opening["utc"]) < _utc(usage["end_utc"]) <= _utc(closing_read["utc"])
            and usage["status"] == "complete" and not usage.get("unexpected_endpoints"),
            "Posted speech observations disagree on the project, precision or interval.")
    official = _official_sockets(usage)
    stt = sorted(Decimal(str(m["processed_seconds"])) for m in official.values() if m["endpoint"] == "listen")
    tts = sorted(m["characters"] for m in official.values() if m["endpoint"] == "speak")
    require(stt == sorted(map(Decimal, usage["stt_connection_seconds"])) and tts == sorted(usage["tts_connection_characters"])
            and sum(stt) == Decimal(usage["actual_processed_seconds"]) and sum(tts) == usage["tts_characters"]
            and sum(x.to_integral_value(rounding=ROUND_CEILING) for x in stt) == usage["stt_seconds"],
            "The official per-request units disagree with their published totals.")
    drop = before - after
    cost = dollars(usage["provider_cost_usd"])
    require(drop > 0 and cost > 0 and abs(drop - cost) < _api_tolerance(usage, opening, closing_read),
            "The official per-request charges disagree with the observed posted credit debit.")
    evidence = json_text({"opening": opening, "closing": closing_read, "usage": usage})
    with closing(ledger._db()) as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT result,evidence FROM posted_pilots WHERE batch=?", (batch,)).fetchone()
        if prior:
            require(prior[1] == evidence, "Original speech settlement evidence differs.")
            return json.loads(prior[0])
        require(not db.execute("SELECT 1 FROM speech_matches WHERE batch=?", (batch,)).fetchone(),
                "The pilot already has a different speech match.")
        records = list(db.execute("""SELECT s.ticket,s.reserved_dg,e.regular,e.seconds,e.characters,e.llm,e.samples
            FROM spend s LEFT JOIN speech_submissions e ON s.ticket=e.ticket AND e.tariff=?
            WHERE s.batch=? AND s.reserved_dg>0 ORDER BY s.ticket""", (ledger._speech_tariff(), batch)))
        require({r[0] for r in records} == expected and all(r[2] is not None and r[6] for r in records),
                "Some attempted speech reservations lack independent submissions.")
        regular, seconds, chars = (sum(r[i] for r in records) for i in (2, 3, 4))
        limit = sum(r[1] for r in records)
        require(regular > 0 and drop <= limit and chars == sum(tts)
                and len(tts) + coverage["unreported_zero_character_tts"] == len(records)
                and len(stt) + coverage["unreported_zero_sample_stt"] == sum(len(json.loads(r[6])) for r in records),
                "The submitted units, missing zero-unit streams or credit reservation differ.")
        small = min(regular, drop) < max(dollars(".25"), 25 * precision)
        result = {"batch": batch, "status": "deferred_to_first_measured_wave" if small else "posted",
                  "retained_holds": small, "console_drop_nusd": drop, "regular_nusd": regular,
                  "reserved_deepgram_nusd": limit, "rounded_seconds": seconds, "submitted_tts_characters": chars,
                  "complete_attempts": len(records), "provider_rounded_stt_seconds": usage["stt_seconds"],
                  "provider_processed_seconds": usage["actual_processed_seconds"], "actual_vs_model_nusd": drop - regular,
                  **coverage}
        if not small:
            _settle_records(db, records, drop, regular)
        db.execute("INSERT OR IGNORE INTO owner_policy VALUES('posted-pilot')")
        db.execute("INSERT INTO posted_pilots VALUES(?,?,?)", (batch, evidence, json_text(result)))
        db.commit()
    ledger.export()
    return result


PUBLIC_FIELDS = {"status", "reason", "retained_holds", "console_drop_nusd", "reserved_deepgram_nusd",
                 "regular_nusd", "complete_attempts", "rounded_seconds", "submitted_tts_characters",
                 "official_requests", "identity_matched_requests", "counter_only_requests", "provider_query_padding_seconds",
                 "counter_only_stt_requests", "counter_only_tts_requests", "unreported_zero_character_tts", "unreported_zero_sample_stt",
                 "known_ids_without_official_zero_unit_request"}


def _observed_decision(out, result):
    selected = {k: v for k, v in result.items() if k in PUBLIC_FIELDS}
    atomic_lines(out / "billing-decision.json", [selected])
    return selected


def close_window(owner_root, *, reader=deepgram_billing):
    out = private_out(owner_root)
    ledger = owner_ledger(owner_root)
    with run_lock(owner_root / ".work/measured-run"), project_lock(ledger, exclusive=True):
        require((out / "opening.json").is_file(), "The original acoustic opening is missing.")
        counts = _journal_counts(out)
        if counts["terminal_calls"] != 78:
            return {**counts, "status": "incomplete", "retained_holds": True}
        batch, expected = speech_tickets(out)
        opening = read(out / "opening.json")
        seal = opening["matched_input_preparation"]
        endpoint = out / "ended.json"
        if not endpoint.is_file():
            atomic_lines(endpoint, [{"utc": datetime.now(timezone.utc).isoformat()}])
        end = read(endpoint)["utc"]
        require(_utc(opening["utc"]) < _utc(end), "The recorded acoustic interval is invalid.")
        with closing(ledger._db()) as db:
            prior = db.execute("SELECT evidence FROM posted_pilots WHERE batch=?", (batch,)).fetchone()
            active = db.execute("SELECT 1 FROM owner_windows WHERE state IN ('open','ready')").fetchone()
        require(prior or not active, "A different measured speech window is active.")
        try:
            local, residuals = _local_sockets(ledger, out, batch, expected, seal)
        except (WindowError, KeyError, ValueError, TypeError) as err:
            message = str(err) if isinstance(err, WindowError) else "An acoustic attempt lacks a readable meter."
            return {**counts, **_observed_decision(out, {"status": "decision_required", "retained_holds": True,
                                                       "reason": message})}
        if prior:
            # Recover the decision-file write after a crash, without new readings or a second debit.
            originals = json.loads(prior[0])
            require(originals["opening"] == opening and originals["usage"]["end_utc"] == end,
                    "The current interval differs from the original ledger settlement.")
            closing_read, usage = originals["closing"], originals["usage"]
        else:
            try:
                closing_read = reader.observe_balance(owner_root)
                usage = _attributed_usage(owner_root, reader, opening, closing_read, end, local, residuals)
            except (ValueError, OSError, TypeError, ArithmeticError, KeyError) as error:
                reason = str(error) if isinstance(error, WindowError) else "An official balance or timed usage reading is unavailable. Retry the same interval."
                return {**counts, **_observed_decision(out, {"status": "decision_required", "retained_holds": True,
                                                           "reason": reason})}
            atomic_lines(out / "acoustic-billing-observation.json", [{"closing": closing_read, "usage": usage}])
        try:
            require(usage.get("status") == "complete" and _utc(usage["utc"]) >= _utc(end),
                    "Official usage is still pending for this interval.")
            coverage = _compare_meters(usage, local, residuals)
            if coverage["unreported_zero_character_tts"] or coverage["unreported_zero_sample_stt"]:
                decision = _post_with_zero_submissions(ledger, batch, opening, closing_read, usage, expected, coverage)
            else:
                decision = _posted_pilot(ledger, batch, opening, closing_read, usage, expected=expected,
                                         window_start_utc=opening["utc"], window_end_utc=end, api_sources=True)
        except WindowError as err:
            return {**counts, **_observed_decision(out, {"status": "decision_required", "reason": str(err), "retained_holds": True})}
        except (ValueError, ArithmeticError, TypeError, KeyError):
            return {**counts, **_observed_decision(out, {"status": "decision_required", "retained_holds": True,
                                                        "reason": "Journal, ledger and official billing evidence do not reconcile."})}
        return {**counts, **_observed_decision(out, {**decision, **coverage})}


def status(owner_root):
    out = private_out(owner_root)
    counts = _journal_counts(out)
    # Ledger posting and the sidecar replacement are separate durable writes.
    # If the collector died between them, the canonical debit is authoritative.
    ledger_path, journal_path = owner_root / "results/.spend.sqlite", out / ".run.sqlite"
    if ledger_path.is_file() and journal_path.is_file():
        with closing(sqlite3.connect(journal_path.resolve().as_uri() + "?mode=ro", uri=True)) as journal:
            saved = journal.execute("SELECT id FROM run").fetchone()
        if saved:
            with closing(sqlite3.connect(ledger_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                posted = db.execute("SELECT result FROM posted_pilots WHERE batch=?", ("calibration/" + saved[0],)).fetchone()
            if posted:
                canonical = json.loads(posted[0])
                covered = read(out / "billing-decision.json") if (out / "billing-decision.json").is_file() else {}
                extra = {key: covered[key] for key in ("official_requests", "identity_matched_requests", "counter_only_requests", "provider_query_padding_seconds",
                        "counter_only_stt_requests", "counter_only_tts_requests", "unreported_zero_character_tts", "unreported_zero_sample_stt",
                        "known_ids_without_official_zero_unit_request")
                         if covered.get("status") == canonical["status"] and key in covered}
                return {**counts, **{k: v for k, v in canonical.items() if k in PUBLIC_FIELDS}, **extra}
    if (out / "billing-decision.json").is_file():
        saved = read(out / "billing-decision.json")
        if saved.get("status") in {"posted", "deferred_to_first_measured_wave"}:
            return {**counts, "status": "decision_required", "retained_holds": True,
                    "reason": "The saved billing result has no matching canonical ledger posting."}
        return {**counts, **{k: v for k, v in saved.items() if k in PUBLIC_FIELDS}}
    if not (out / "opening.json").is_file():
        return {**counts, "status": "not_opened"}
    return {**counts, "status": "awaiting_reconciliation" if counts["terminal_calls"] == 78 else "open",
            "retained_holds": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("open", "close", "status"))
    parser.add_argument("--owner-root", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = {"open": open_window, "close": close_window, "status": status}[args.action](args.owner_root.resolve())
    except WindowError as error:
        result = {"status": "decision_required", "reason": str(error)}
    except (OSError, sqlite3.Error, ValueError, KeyError, ArithmeticError, TypeError):
        # The raw management evidence is private and may contain balances or provider IDs.
        result = {"status": "decision_required", "reason": "Required local evidence, project lock or official reading is unavailable."}
    print(json.dumps(result, indent=2, allow_nan=False))
    return 2 if result["status"] in {"decision_required", "incomplete"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
