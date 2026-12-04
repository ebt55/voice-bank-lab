"""One prepaid call in the selected frozen checkout. The coordinator owns all settlement."""
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep

from agent.model import CompletionLimit, ModelError, WallTimeLimit
from runner.budget import BudgetExceeded, MeteredAudioFailure, require_prepaid
from runner.calls import text_call
from runner.plan import frozen_code
from runner.journal import run_lock


def prepaid(payload):
    meta = payload["meta"]
    return require_prepaid(payload["ledger"],meta,audio=meta["condition"]!="text")


@contextmanager
def worker_slot(ledger, wait_seconds):
    """An orphaned process keeps its slot and charge reservation until its call exits."""
    directory = ledger.parent / "local/paired-worker-slots"
    deadline = monotonic() + wait_seconds
    with ExitStack() as stack:
        while True:
            for index in range(4):
                try:
                    stack.enter_context(run_lock(directory / str(index)))
                except ValueError:
                    continue
                yield
                return
            if monotonic() >= deadline:
                raise TimeoutError("The four paid worker slots are still occupied")
            sleep(0.1)


def perform(payload):
    case, meta = payload["scenario"], payload["meta"]
    if meta.get("paired_model_profile"):
        from runner.paired_frozen import perform as supported_call
        return supported_call(payload)
    root = Path(__file__).resolve().parents[1]
    if root != Path.cwd().resolve() or frozen_code(root, meta["agent_version"], exact_head=True) != meta["frozen_commit"]:
        raise ValueError("Frozen checkout mismatch")
    from runner.calibration import study_profile
    profile = study_profile(root)
    from runner.cap_policy import for_type
    if (any(meta.get(k)!=profile[k] for k in ("profile_sha256","readback_decision","model_id","reasoning_effort"))
            or meta.get("caps")!=asdict(for_type(profile,case.get("type")))
            or meta.get("cap_table_sha256")!=profile.get("type_cap_policy",{}).get("table_sha256")):
        raise ValueError("Worker configuration differs from its frozen calibration profile")
    ledger = prepaid(payload)
    with worker_slot(ledger, meta["caps"]["wall_seconds"] + 5):
        began = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        if meta["condition"] == "text":
            record, receipt = text_call(case, meta, "live", os.environ["OPENAI_API_KEY"], ledger=ledger)
        else:
            from agent.voice.battery import audio_call
            record, receipt = audio_call(case, meta, live=True, openai_key=os.environ["OPENAI_API_KEY"],
                                        deepgram_key=os.environ["DEEPGRAM_API_KEY"], ledger=ledger,
                                        cache_dir=payload["cache"], output_dir=payload["out"])
        record["paired_started_utc"] = began
        record["paired_finished_utc"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        return record, receipt


def main():
    try:
        record, receipt = perform(json.load(sys.stdin))
        print(json.dumps({"record": record, "receipt": asdict(receipt) if receipt is not None else None}))
    except (CompletionLimit, WallTimeLimit, BudgetExceeded) as error:
        print(json.dumps({"cap_reason": error.reason}))
    except MeteredAudioFailure as error:
        print(json.dumps({"failed_attempt_billing": error.billing, "provider_diagnostic":error.diagnostic}))
    except ModelError as error:
        print(json.dumps({"provider_diagnostic":error.diagnostic}))
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
