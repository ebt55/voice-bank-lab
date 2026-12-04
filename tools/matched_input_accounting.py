"""Export only aggregate costs for the enrolled public diagnostic and verify their arithmetic."""

import argparse
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from runner.matched_input_pilot import AREA, TOTAL_LIMIT
from runner.waves import balance_amount
from tools.live_receipt_funding import check, read


REPORT = AREA / "billing.json"


def verify(report, outcomes):
    arms = outcomes["arms"].values()
    conversation = report["conversation"]
    preparation = report["caller_preparation"]
    total = sum(row["terminal"] for row in arms)
    check(total == report["assignments"] == 78, "A cost requires all enrolled assignments")
    check(sum(row["attempts"] for row in arms) == conversation["attempts"], "Attempt count differs")
    check(sum(row["attributed_terminal_model_nusd"] for row in arms) == conversation["terminal_model_nusd"],
          "Terminal model cost differs from the public receipts")
    check(sum(row["calls_with_attributed_terminal_model_receipts"] for row in arms)
          == conversation["calls_with_terminal_model_receipts"], "Receipt coverage differs")
    check(report["plan_sha256"] == outcomes["plan_sha256"], "The bill is for a different enrollment")
    check(report["experiment_limit_nusd"] == TOTAL_LIMIT, "Approved cap differs")
    check(0 <= conversation["terminal_model_nusd"] <= conversation["ledger_model_settled_or_held_nusd"]
          <= conversation["all_attempt_model_reservations_nusd"], "Model receipts exceed the original admissions")
    check(0 < conversation["observed_speech_debit_nusd"] <= conversation["all_attempt_speech_reservations_nusd"],
          "Speech debit exceeds the original admissions")
    check(conversation["official_requests"] == conversation["identity_matched_requests"] + conversation["counter_only_requests"],
          "Speech request coverage differs")
    check(conversation["counter_only_requests"] == conversation["counter_only_stt_requests"] + conversation["counter_only_tts_requests"]
          and conversation["known_ids_without_official_zero_unit_request"] <=
          conversation["unreported_zero_character_tts"] + conversation["unreported_zero_sample_stt"],
          "Residual or zero-unit coverage differs")
    check(preparation["recognition_requests"] == read(AREA / "protocol.json")["unique_wavs"],
          "Source population differs")
    source = preparation["recognition_nusd"] + preparation["caller_synthesis_nusd"]
    check(0 < source <= outcomes["limits"]["source_preparation_reserved_nusd"], "Preparation cost exceeds its allowance")
    expected = source + conversation["ledger_model_settled_or_held_nusd"] + conversation["observed_speech_debit_nusd"]
    check(expected == report["observed_cost_or_conservative_model_bound_nusd"], "Combined cost/bound differs")
    check(source + conversation["all_attempt_model_reservations_nusd"] +
          conversation["all_attempt_speech_reservations_nusd"] <= TOTAL_LIMIT, "Study exceeds the authorized envelope")
    check(conversation["speech_status"] in {"posted", "deferred_to_first_measured_wave"},
          "A successful settlement or an approved retained reservation is required")


def project(owner, outcomes):
    folder = owner / "results"
    local = folder / "local"
    out = local / "matched-input-pilot"
    preparation = read(local / "matched-input-speech/settlement.json")
    opening = read(out / "opening.json")
    observation = read(out / "acoustic-billing-observation.json")
    result = read(out / "billing-decision.json")
    usage = observation["usage"]
    check(preparation["status"] == "posted" and usage["status"] == "complete", "Official observations are incomplete")
    check(opening["project_fingerprint"] == observation["closing"]["project_fingerprint"] == usage["project_fingerprint"],
          "Official observations belong to different projects")
    debit = balance_amount(opening)[0] - balance_amount(observation["closing"])[0]
    check(debit == result["console_drop_nusd"], "Observed debit differs from settlement")
    with closing(sqlite3.connect((out / ".run.sqlite").resolve(strict=True).as_uri()+"?mode=ro", uri=True)) as journal:
        (name,) = journal.execute("SELECT id FROM run").fetchone()
    with closing(sqlite3.connect((folder / ".spend.sqlite").resolve(strict=True).as_uri()+"?mode=ro", uri=True)) as db:
        money = db.execute("""SELECT count(*), sum(reserved_llm), sum(reserved_dg), sum(llm),
                                  sum(CASE WHEN state = 'reserved' THEN 1 ELSE 0 END)
                              FROM spend WHERE batch=?""", ("calibration/" + name,)).fetchone()
    attempts, reserved_model, reserved_speech, ledger_model, held_tickets = money
    arms = outcomes["arms"].values()
    observed_model = sum(row["attributed_terminal_model_nusd"] for row in arms)
    prep = {"recognition_requests": preparation["requests"], "processed_seconds": preparation["processed_seconds"],
            "caller_synthesis_nusd": preparation["caller_synthesis_nusd"], "recognition_nusd": preparation["asr_nusd"],
            "provider_query_padding_seconds": preparation["provider_query_padding_seconds"]}
    check(Decimal(usage["actual_processed_seconds"]) > 0 and usage["tts_characters"] > 0,
          "Official conversation speech units are incomplete")
    return {
        "schema": 1, "plan_sha256": outcomes["plan_sha256"], "assignments": 78,
        "experiment_limit_nusd": TOTAL_LIMIT, "unit": "one billion nanodollars per US dollar",
        "caller_preparation": prep,
        "conversation": {"attempts": attempts, "all_attempt_model_reservations_nusd": reserved_model,
                         "all_attempt_speech_reservations_nusd": reserved_speech,
                         "terminal_model_nusd": observed_model, "ledger_model_settled_or_held_nusd": ledger_model,
                         "calls_with_terminal_model_receipts": sum(r["calls_with_attributed_terminal_model_receipts"] for r in arms),
                         "remaining_full_tickets": held_tickets, "observed_speech_debit_nusd": debit,
                         "speech_status": result["status"], "official_requests": usage["requests"],
                         "identity_matched_requests": result["identity_matched_requests"],
                         "counter_only_requests": result["counter_only_requests"],
                         **{k: result.get(k, 0) for k in ("counter_only_stt_requests", "counter_only_tts_requests",
                                                         "unreported_zero_character_tts", "unreported_zero_sample_stt",
                                                         "known_ids_without_official_zero_unit_request")},
                         "provider_query_padding_seconds": usage.get("provider_query_padding_seconds", 0),
                         "processed_seconds": usage["actual_processed_seconds"],
                         "synthesized_characters": usage["tts_characters"]},
        "observed_cost_or_conservative_model_bound_nusd": prep["recognition_nusd"] + prep["caller_synthesis_nusd"]
                                                        + ledger_model + debit,
        "scope": "All per-attempt admissions are counted once. The model total retains full amounts where the owner ledger "
                 "still holds a ticket. The speech debit comes from isolated official readings. Public data reproduce "
                 "the grade and arithmetic. The private ledger retains original provider evidence."
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--write-from", type=Path, help="Installed credit ledger with the completed isolated pilot")
    args = parser.parse_args()
    outcomes = read(AREA / "results.json")
    report = project(args.write_from, outcomes) if args.write_from else read(REPORT)
    verify(report, outcomes)
    if args.write_from:
        REPORT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"Reconciled {report['assignments']} assignments within the approved prepaid ceiling.")


if __name__ == "__main__":
    main()
