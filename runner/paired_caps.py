"""Apply the approved per-type estimator to the independently receipted Luna sizing rows."""

from math import isfinite

from battery.schema import TYPES
from runner.type_caps import AUDIO, FIELDS, TEXT, estimate
from tools.live_receipt_funding import check, plan_sha256


METHOD = "luna-observed-type-caps-v1"


def proposal(details, pilot_batch, sizing_hash):
    fields = (*FIELDS, "input_preflight")
    eligible = [{k: r[k] for k in ("id", "type", "mode", *fields)} for r in details if r["termination"] == "completed"]
    check(eligible and len({r["id"] for r in eligible}) == len(eligible) and
          all(r["type"] in TYPES and r["mode"] in (AUDIO, TEXT) and
              all(type(r[k]) in (int, float) and isfinite(r[k]) and r[k] >= 0 for k in fields) for r in eligible),
          "Invalid eligible Luna sizing measurements")
    estimates = estimate(eligible)
    caps = {k: v["caps"] for k, v in estimates.items()}
    return {"method": METHOD, "model_id": "gpt-6-luna", "pilot_batch": pilot_batch, "sizing_rows_sha256": sizing_hash,
            "eligible_rows": eligible, "eligible_sha256": plan_sha256(eligible), "estimates": estimates,
            "caps_by_type": caps, "table_sha256": plan_sha256(caps)}


def validate(policy):
    rows = policy.get("eligible_rows")
    check(isinstance(rows, list) and 0 < len(rows) <= 26 and
          isinstance(policy.get("sizing_rows_sha256"), str) and len(policy["sizing_rows_sha256"]) == 64,
          "Invalid on-model sizing cohort")
    rebuilt = proposal([{**row, "termination": "completed"} for row in rows], policy["pilot_batch"], policy["sizing_rows_sha256"])
    check(rebuilt == policy, "Measured Luna observations do not reproduce the seven approved cap rows")
