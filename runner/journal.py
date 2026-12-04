"""Crash-safe local job journal. One writer per output folder; independent runs share a spend ledger."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import asdict
from itertools import groupby
import json
import os
from pathlib import Path
import sqlite3
import uuid

from agent.model import MODEL_ID, COMPARISON_MODEL, ModelError, CompletionLimit, WallTimeLimit, provider_diagnostic
from runner.budget import MODEL_RATES, Bound, BudgetExceeded, MeteredAudioFailure, atomic_lines, attempt_ticket
from runner.trial_stages import assignment_fields


@contextmanager
def run_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".run.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("This run already has an active writer") from None
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("This run already has an active writer") from None
        yield


def _line(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _provider_fault(db, job, attempt, detail):
    """Save safe metadata and return the rejection that should stop further dispatch."""
    safe = provider_diagnostic(detail.get("kind"),status=detail.get("http_status"),details=detail)
    if not safe:
        return None
    encoded = _line(safe)
    db.execute("INSERT OR REPLACE INTO fault_details VALUES (?,?,?)",(job,attempt,encoded))
    status, code = safe.get("http_status"), safe.get("code")
    if status in (401,403,404) or code in ("model_not_found","invalid_api_key","insufficient_quota","billing_hard_limit_reached"):
        return safe
    unsupported = code in ("unsupported","unsupported_parameter","unsupported_value","unknown_parameter")
    request_rejected = safe.get("type")=="invalid_request_error" and code in (None,"other","invalid_request_error")
    if status in (400,422) and (unsupported or request_rejected):
        count, = db.execute("SELECT count(*) FROM fault_details WHERE diagnostic=?",(encoded,)).fetchone()
        if count >= 2:
            return safe
    return None


def calibration_audio_tickets(directory, batch):
    """Identify every speech attempt of the completed 10-smoke + 3-dev calibration audio run."""
    path = Path(directory) / ".run.sqlite"
    if not path.is_file():
        raise ValueError("Completed calibration audio journal required")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        saved = db.execute("SELECT id,config FROM run").fetchone()
        if not saved or batch != "calibration/" + saved[0]:
            raise ValueError("Batch does not match the calibration audio journal")
        config = json.loads(saved[1])
        stage = config.get("calibration_stage")
        model = {"audio": MODEL_ID, "recheck-audio": MODEL_ID, "fallback-audio": COMPARISON_MODEL}.get(stage)
        if (not model or config.get("origin") != "synthetic" or config.get("purpose") != "prefreeze_calibration"
                or config.get("model_id") != model or config.get("model_nusd_per_token") != list(MODEL_RATES[model])):
            raise ValueError("Expected live calibration audio journal and matching model rates")
        cases = []
        tickets = set()
        for job, plan, state, count in db.execute("SELECT id,plan,state,attempt FROM jobs"):
            scenario, condition, repeat = json.loads(plan)
            if state != "done" or count not in (1,2):
                raise ValueError("Calibration audio journal still has unfinished jobs")
            if condition == "clean" and repeat == 1:
                cases.append((scenario["split"], scenario["id"]))
                tickets.update(attempt_ticket(saved[0], job, n) for n in range(1, count+1))
            elif not (condition.startswith("asset-") and scenario.get("type") == "asset"):
                raise ValueError("Unexpected job in calibration audio journal")
        if len(set(cases)) != 13 or sorted(split for split, _ in cases) != ["dev"]*3 + ["smoke"]*10:
            raise ValueError("Expected all thirteen distinct calibration audio calls")
    return tickets


def run_batch(directory, jobs, config, ledger, worker, bound_for, *, workers=1, progress=None, stop_requested=None,
              job_meta=None, billing_reader=None):
    from runner.waves import POLICY, WaveRun
    typed = {}
    if "type_cap_policy" in config:
        from runner.cap_policy import for_type, validate
        from runner.budget import ceiling
        validate(config["type_cap_policy"])
        typed = {s.get("type"):for_type(config,s.get("type")) for s,_,_ in jobs}
        quotes = [ceiling(c!="text",caps=typed[s["type"]],model_id=config["model_id"]) for s,c,_ in jobs]
        bound_at = quotes.__getitem__
    else:
        bound_at = lambda i:bound_for(jobs[i][1])
    wave = (WaveRun(ledger,config,billing_reader) if config.get("speech_policy")==POLICY
            and any(c!="text" for _,c,_ in jobs) else None)
    while True:
        count = _run_batch(directory,jobs,config,ledger,worker,bound_at,workers=workers,progress=progress,
                           stop_requested=stop_requested,job_meta=job_meta,wave=wave,typed=typed)
        if not wave or not wave.more or count==len(jobs) or (stop_requested and stop_requested()):
            return count


def _run_batch(directory, jobs, config, ledger, worker, bound_at, *, workers, progress, stop_requested, job_meta, wave, typed):
    if not 1 <= workers <= 12:
        raise ValueError("Worker count is out of range")
    directory = Path(directory)
    with run_lock(directory), closing(sqlite3.connect(directory / ".run.sqlite", timeout=30)) as db:
        db.executescript("""CREATE TABLE IF NOT EXISTS run (id TEXT PRIMARY KEY, config TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, plan TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'planned', record TEXT, receipt TEXT);
            CREATE TABLE IF NOT EXISTS faults (id INTEGER NOT NULL, attempt INTEGER NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY(id,attempt));
            CREATE TABLE IF NOT EXISTS fault_details (id INTEGER NOT NULL, attempt INTEGER NOT NULL,
            diagnostic TEXT NOT NULL, PRIMARY KEY(id,attempt));""")
        saved = db.execute("SELECT id,config FROM run").fetchone()
        encoded = [_line([s, c, r]) for s, c, r in jobs]
        if not saved:
            run_id = uuid.uuid4().hex
            with db:
                db.execute("INSERT INTO run VALUES (?,?)", (run_id, _line(config)))
                db.executemany("INSERT INTO jobs(id,plan) VALUES (?,?)", enumerate(encoded))
        else:
            run_id, prior_config = saved
            old = [r[0] for r in db.execute("SELECT plan FROM jobs ORDER BY id")]
            if prior_config != _line(config) or old != encoded:
                raise ValueError("Resume parameters or scenario documents changed; use a fresh output folder")
        def ticket(i, attempt):
            return attempt_ticket(run_id, i, attempt)
        def dispatch(i,n,metadata):
            if bound_at(i).deepgram:
                from runner.speech_lease import provider_lease
                with provider_lease(ledger,ticket(i,n)):
                    return worker(jobs[i][0],metadata)
            return worker(jobs[i][0],metadata)
        def project():
            atomic_lines(directory / "calls.jsonl", (json.loads(r[0]) for r in db.execute(
                "SELECT record FROM jobs WHERE record IS NOT NULL ORDER BY id")))
            atomic_lines(directory / "attempts.jsonl",
                         ({"job":job, "attempt":attempt, "reason":reason,
                           **({"provider_diagnostic":json.loads(detail)} if detail else {})}
                          for job,attempt,reason,detail in db.execute("""SELECT id,attempt,reason,diagnostic
                              FROM faults LEFT JOIN fault_details USING(id,attempt) ORDER BY id,attempt""")))
        project()
        # A finished record may have been committed just before settlement. Replay receipts idempotently.
        for i, n, receipt in db.execute("SELECT id,attempt,receipt FROM jobs WHERE receipt IS NOT NULL"):
            ledger.settle(ticket(i, n), Bound(**json.loads(receipt)))
        for i, n, record in db.execute("SELECT id,attempt,record FROM jobs WHERE receipt IS NULL AND record IS NOT NULL"):
            row = json.loads(record)
            if row.get("speech_billing"):
                ledger.audio_estimate(ticket(i,n), row)
        # Never erase liability for a process that died between opening the connection and recording the receipt.
        with db:
            db.execute("INSERT OR IGNORE INTO faults SELECT id,attempt,'process_interrupted' FROM jobs WHERE state='running'")
            db.execute("UPDATE jobs SET state='retry' WHERE state='running'")
        ready = list(db.execute("SELECT id,attempt FROM jobs WHERE state IN ('planned','retry') ORDER BY id"))
        public_config = {key:value for key,value in config.items() if key!="type_cap_policy"}
        def meta(i, n):
            s, c, r = jobs[i]
            resource = ({"caps":asdict(typed[s["type"]]),"cap_table_sha256":config["type_cap_policy"]["table_sha256"]}
                        if typed else {})
            return {**public_config, **assignment_fields(s), **(job_meta(s) if job_meta else {}), **resource, "call_id": f"{run_id}-{i + 1}", "condition": c, "repeat": r,
                    "attempt": n, "scenario_id": s["id"], "split": s["split"]}
        def excluded(i, n, reason, *, capped=False):
            s, c, r = jobs[i]
            from runner.calls import outcome_group
            transport = ("browser" if config.get("purpose")=="serial" else "text" if c=="text"
                         else "direct_pcm" if c in {"clean","noise","codec","noise_codec"} else "asset")
            record = {**meta(i, n), "schema": 1, "type": s["type"], "subject": s["subject"], "transport":transport,
                      "group":outcome_group(s) if "expected" in s else s["type"],
                      "termination": "cost_envelope" if capped else "infrastructure", "transcript": [], "tool_calls": [], "audit": [],
                      "db_diff": {}, "latencies": [], "model_events": [], "model_id": config.get("model_id"),
                      "grade": {"passed": False if capped else None, "reason": reason, "failures": [{"check": reason}]}}
            if capped:
                record["cap_reason"] = reason
            detail = db.execute("SELECT diagnostic FROM fault_details WHERE id=? AND attempt=?", (i,n)).fetchone()
            if detail:
                record["provider_diagnostic"] = json.loads(detail[0])
            db.execute("UPDATE jobs SET state='done',record=? WHERE id=?", (_line(record), i))
        refused_retries = 0
        def reserve(tickets):
            if wave and wave.id:
                ledger.reserve(run_id,tickets,window=wave.id)
            else:
                ledger.reserve(run_id,tickets)
        def reserve_retry(i, n):
            nonlocal refused_retries
            try:
                reserve([(ticket(i, n + 1), bound_at(i))])
            except BudgetExceeded:
                # The earlier attempt remains liable. Only this unreserved retry is excluded.
                with db:
                    excluded(i, n, "retry_budget_exceeded")
                refused_retries += 1
                return False
            return True
        with db:
            for i, n in ready:
                if n >= 2:
                    excluded(i, n, "retry_exhausted")
        if wave:
            ready = [item for item in ready if item[1]<2]
            if not stop_requested or not stop_requested():
                ready = wave.choose(run_id,ready,jobs,bound_at)
            else:
                wave.more = False
                ready = []
        width = config.get("reservation_wave_size") or max(1,len(jobs))
        if type(width) is not int or width < 1:
            raise ValueError("Invalid predeclared reservation wave size")
        waves = iter([list(group) for _,group in groupby(((i,n) for i,n in ready if n<2),
                                                        key=lambda item:item[0]//width)])
        ready = []
        wave_refused = False
        systemic = None
        completed = db.execute("SELECT count(*) FROM jobs WHERE state='done'").fetchone()[0]
        # Canonical rows live in SQLite. Append an immediate JSONL projection and repair a torn final line on resume.
        with (directory / "calls.jsonl").open("a", encoding="utf-8", newline="\n") as journal, ThreadPoolExecutor(workers) as executor:
            running = {}
            while True:
                if systemic and not running:
                    break
                if not ready and not running:
                    group = next(waves,None)
                    if not group or (stop_requested and stop_requested()) or refused_retries:
                        break
                    initial = [(i,1) for i,n in group if n==0]
                    try:
                        reserve([(ticket(i,n),bound_at(i)) for i,n in initial])
                    except BudgetExceeded:
                        wave_refused = True
                        break
                    ready = initial + [(i,n+1) for i,n in group if n==1 and reserve_retry(i,n)]
                    if not ready:
                        continue
                while ready and not systemic and len(running) < workers and not (stop_requested and stop_requested()):
                    i, n = ready.pop(0)
                    with db:
                        db.execute("UPDATE jobs SET state='running',attempt=? WHERE id=?", (n, i))
                    future = executor.submit(dispatch,i,n,meta(i,n))
                    running[future] = (i, n)
                if not running:
                    break
                for future in wait(running, return_when=FIRST_COMPLETED).done:
                    i, n = running.pop(future)
                    try:
                        record, receipt = future.result()
                    except (OSError, TimeoutError, ModelError, BudgetExceeded, RuntimeError) as error:
                        if isinstance(error, MeteredAudioFailure):
                            # Persist the failed attempt's independent receipt before the
                            # journal can schedule a new ticket or overwrite the job row.
                            ledger.audio_estimate(ticket(i, n), error.billing)
                        capped = isinstance(error, (CompletionLimit, WallTimeLimit, BudgetExceeded))
                        # Log a low-cardinality reason. Exception messages may contain provider inputs.
                        reason = type(error).__name__
                        with db:
                            if not capped:
                                db.execute("INSERT OR REPLACE INTO faults VALUES (?,?,?)", (i, n, reason))
                                db.execute("UPDATE jobs SET state='retry' WHERE id=?", (i,))
                                rejection = _provider_fault(db,i,n,getattr(error,"diagnostic",{}))
                                systemic = systemic or rejection
                            else:
                                excluded(i, n, error.reason, capped=True)
                        if n < 2 and not capped:
                            if systemic:
                                # This attempt remains spent. Explicit resume reserves its normal retry.
                                continue
                            if reserve_retry(i, n):
                                ready.insert(0, (i, n + 1))
                                continue
                        elif not capped:
                            with db:
                                excluded(i, n, "retry_exhausted")
                        record = json.loads(db.execute("SELECT record FROM jobs WHERE id=?", (i,)).fetchone()[0])
                    else:
                        with db:
                            db.execute("UPDATE jobs SET state='done',record=?,receipt=? WHERE id=?",
                                       (_line(record), _line(asdict(receipt)) if receipt is not None else None, i))
                        ledger.settle(ticket(i, n), receipt)
                        if record.get("speech_billing"):
                            ledger.audio_estimate(ticket(i,n), record)
                    journal.write(_line(record) + "\n")
                    journal.flush()
                    os.fsync(journal.fileno())
                    completed += 1
                    if progress:
                        progress(completed, len(jobs))
        project()
        ledger.export()
        completed = db.execute("SELECT count(*) FROM jobs WHERE state='done'").fetchone()[0]
        if wave and wave.id:
            wave.finish({i for i, in db.execute("SELECT id FROM jobs WHERE state='done'")})
        if wave and completed==len(jobs):
            wave.archive(directory,run_id,jobs)
        if systemic:
            raise ValueError(f"Provider rejected the batch; dispatch stopped; diagnostic={_line(systemic)}; "
                             f"terminal={completed}/{len(jobs)}. Resume after resolving the provider rejection.")
        if wave_refused:
            raise BudgetExceeded(f"Next complete reservation refused; terminal={completed}/{len(jobs)}")
        if refused_retries:
            raise BudgetExceeded(f"retry_budget_exceeded={refused_retries}; saved {completed}/{len(jobs)} records")
        return completed
