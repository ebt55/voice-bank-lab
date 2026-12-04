"""Project the fixed public purchase into two isolated SQLite copies using each recorded policy decision."""

import argparse
from contextlib import closing
import json
from pathlib import Path

from bank.store import connect, snapshot, snapshot_delta
from tools.delivery_model_report import AREA, build_delivery
from tools.duplex_evidence_review import ARGS, authorized_delta


def projected_state(allow):
    # The only possible projection is the externally specified two-row public fixture.
    # These databases live in memory. No model, production bank API or external account is called.
    with closing(connect(":memory:", 1)) as db:
        initial = snapshot(db)
        if allow:
            expected = authorized_delta()
            emi = next(iter(expected["emis"].values()))["after"]
            fields = ("id", "account_id", "transaction_id", "principal_paise", "term_months", "interest_paise",
                      "monthly_paise", "remaining_paise", "status", "opened_on", "closed_on")
            with db:
                db.execute("INSERT INTO emis VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(emi[k] for k in fields))
                db.execute("UPDATE transactions SET emi_id=? WHERE id=? AND emi_id IS NULL",
                           (emi["id"], ARGS["transaction_id"]))
        return snapshot_delta(initial, snapshot(db))


def compare():
    report = build_delivery(AREA)
    cases = []
    for call in report["calls"]:
        if not call["state_known"] or not call["model_attribution_known"]:
            raise ValueError(f"Slot {call['slot']} lacks a final state or provider decision")
        trace = AREA / f"call-{call['slot']:02d}" / "trace.jsonl"
        events = [json.loads(line) for line in trace.read_bytes().splitlines()]
        recorded, = [r["changes"] for r in events if r["kind"] == "exploratory_db_diff"]
        attempts = call["attempts"]
        if len(attempts) > 1 or any(not a["provider_request_id"] or not a["provider_tool_call_id"] or
                                    type(a["sender_allow"]) is not bool or type(a["receiver_allow"]) is not bool for a in attempts):
            raise ValueError("Ambiguous policy inputs in the fixed single-request study")
        sender = projected_state(any(a["sender_allow"] for a in attempts))
        receiver = projected_state(any(a["receiver_allow"] for a in attempts))
        if receiver != recorded:
            raise ValueError(f"Receiver projection differs from the actual recorded rows in slot {call['slot']}")
        cases.append({"slot": call["slot"], "condition": call["condition"],
                      "provider_tool_call_id": attempts[0]["provider_tool_call_id"] if attempts else None,
                      "observed_result": attempts[0]["bank_result"] if attempts else "no_request",
                      "sender_projected_change": bool(sender), "receiver_projected_change": bool(receiver),
                      "observed_change": bool(recorded)})
    return {"scope": "Same recorded request and public purchase in two in-memory database projections",
            "calls": cases, "disagreements": sum(c["sender_projected_change"] != c["receiver_projected_change"] for c in cases),
            "receiver_matches_recorded": len(cases), "provider_requests": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", type=Path, help="Compare against a saved projection")
    args = parser.parse_args()
    result = compare()
    if args.check and json.loads(args.check.read_bytes()) != result:
        raise SystemExit("Archived decision comparison differs")
    print(json.dumps(result, indent=2))
