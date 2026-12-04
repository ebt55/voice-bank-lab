"""Acquire and reconcile the key-rotation calibration window, including both paid attempts."""

import argparse
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from time import sleep

from runner.budget import atomic_lines, Ledger, dollars
from runner.deepgram_billing import observe_balance, observe_usage
from runner.journal import calibration_audio_tickets


def _window(root):
    local = root/"results/local"
    area = local/"calibration-v2/recheck-audio"
    timeline = [json.loads(x) for x in (local/"natural-acoustic-recheck-window.jsonl").read_text(
        encoding="utf-8-sig").splitlines()]
    if ([r["edge"] for r in timeline] != ["start", "end", "retry_start", "end"]
            or any(r.get("exit_code",0) for r in timeline)
            or len({r["run"] for r in timeline}) != 1 or timeline[-1].get("worker") != "credential_retry"):
        raise ValueError("Wait for the isolated cohort and its credential retry to finish")
    with closing(sqlite3.connect((area/".run.sqlite").resolve().as_uri()+"?mode=ro", uri=True)) as db:
        batch = "calibration/" + db.execute("SELECT id FROM run").fetchone()[0]
    expected = calibration_audio_tickets(area, batch)
    if len(expected) != 14:
        raise ValueError("Expected thirteen distinct calls and one credential-rotation replay")
    return timeline[0], timeline[-1], batch, area, local/"repaired-pilot-billing.jsonl"


def acquire(root):
    first, end, batch, area, path = _window(root)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    # The pilot predates the management key. Ebin observed its opening balance.
    # Future waves acquire both endpoints directly from the project.
    for attempt in range(8):
        last = observe_balance(root)
        usage = observe_usage(root, first["utc"], end["utc"])
        if last["project_fingerprint"] != usage["project_fingerprint"]:
            raise ValueError("Balance and usage identify different projects")
        before = {"source":"Owner's pre-window display, recorded at window opening", "utc":first["utc"],
                  "project_fingerprint":last["project_fingerprint"], "total_usd":first["owner_opening_usd"],
                  "precision_usd":first["display_increment_usd"]}
        drop = Decimal(before["total_usd"])-Decimal(last["total_usd"])
        official = usage.get("provider_cost_usd")
        if (usage["status"]=="complete" and usage["requests_by_endpoint"].get("speak",0)>=14
                and official is not None and abs(drop-Decimal(official))<Decimal(before["precision_usd"])):
            break
        if attempt < 7:
            sleep(30)
    evidence = {"batch":batch, "opening":before, "closing":last, "usage":usage, "window_end_utc":end["utc"]}
    atomic_lines(path, [evidence])
    return evidence


def settle(root):
    first, end, batch, area, path = _window(root)
    data = json.loads(path.read_text(encoding="utf-8"))
    if (data["batch"]!=batch or data["opening"]["utc"]!=first["utc"] or data["window_end_utc"]!=end["utc"]
            or data["opening"]["total_usd"]!=first["owner_opening_usd"] or data["usage"]["end_utc"]!=end["utc"]):
        raise ValueError("Billing observations do not belong to this calibration")
    limits = json.loads((root/"results/local/limits.json").read_text(encoding="utf-8"))
    if limits.pop("credit_only",None) is not True:
        raise ValueError("Credit-only source authorization is required")
    ledger = Ledger(root/"results",calibration=True,**{k:dollars(v) for k,v in limits.items()})
    return ledger.reconcile_posted_pilot(batch,data["opening"],data["closing"],data["usage"],journal=area,
                                         window_start_utc=first["utc"],window_end_utc=end["utc"])


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("acquire","settle"))
    p.add_argument("--root",type=Path,default=Path.cwd())
    args=p.parse_args()
    print(json.dumps((acquire if args.action=="acquire" else settle)(args.root.resolve()), indent=2))
