"""Measured speech windows backed by project balance and usage observations."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import json
from pathlib import Path
import re
from time import sleep
import uuid

from runner.budget import BudgetExceeded, atomic_lines, attempt_ticket, dollars, speech_cost_nusd


POLICY = "posted_audio_waves_v1"
ROOT = Path(__file__).resolve().parents[1]


def check_isolation(db, batch, tickets, window):
    if not any(b.deepgram for _, b in tickets):
        return
    active = db.execute("SELECT id,batch FROM owner_windows WHERE state IN ('open','ready')").fetchone()
    if window is None:
        if active:
            raise ValueError("An isolated measured speech wave is open")
        return
    if active != (window, batch):
        raise ValueError("The speech window and reservation batch disagree")
    if any(not db.execute("SELECT 1 FROM owner_tickets WHERE ticket=? AND window_id=?", (ticket,window)).fetchone()
           for ticket, _ in tickets):
        raise ValueError("Attempt is outside this speech window")
    opening, booked = db.execute("""SELECT w.opening,COALESCE(sum(s.reserved_dg),0) FROM owner_windows w
        JOIN owner_tickets t ON t.window_id=w.id LEFT JOIN spend s USING(ticket) WHERE w.id=? GROUP BY w.id""",
        (window,)).fetchone()
    additional = sum(bound.deepgram for ticket,bound in tickets
                     if not db.execute("SELECT 1 FROM spend WHERE ticket=?",(ticket,)).fetchone())
    if booked+additional>opening:
        raise BudgetExceeded("Retry crosses the posted opening balance for its speech window")


def balance_amount(observation):
    value = Decimal(str(observation["total_usd"]))
    precision = Decimal(str(observation.get("precision_usd", "0.01")))
    if (not value.is_finite() or not precision.is_finite() or value < 0 or precision <= 0
            or precision.as_tuple().exponent < -9 or value.as_tuple().exponent < -9
            or not observation.get("project_fingerprint") or not observation.get("utc")):
        raise ValueError("Invalid project balance observation")
    return dollars(value), dollars(precision)


def json_text(data):
    return json.dumps(data, sort_keys=True, separators=(",",":"), allow_nan=False)


def _utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Billing observations require an explicit UTC offset")
    return stamp.astimezone(timezone.utc)


def _lane(config):
    if config.get("protocol"):
        return "paired"
    purpose = config.get("purpose")
    return ("dev" if purpose=="battery" else purpose) + "-" + config["agent_version"]


def _rank(condition):
    return {"noise_codec":0,"clean":1,"noise":2,"codec":2}[condition]


def _completed(db, profile):
    counts = {}
    for lane, slots in db.execute("SELECT lane,slots FROM owner_windows WHERE profile=? AND state IN ('posted','retained')",(profile,)):
        for _, condition in json.loads(slots):
            key = lane, _rank(condition)
            counts[key] = counts.get(key,0) + 1
    return counts


def _available(lane, rank, counts):
    if lane == "serial-v0":
        return sum(counts.get(("dev-v0",r),0) for r in range(3)) >= 924
    if lane == "serial-v1":
        return all(sum(counts.get((name,r),0) for r in range(3)) >= n
                   for name,n in (("dev-v1",924),("paired",792)))
    if lane == "paired":
        if rank <= 1:
            return True
        return all(counts.get(("paired",r),0) >= 360 for r in (0,1))
    if lane == "dev-v1" and rank > 0:
        return all(counts.get((name,r),0) >= n for r in range(rank)
                   for name,n in (("dev-v1",420),("paired",360)))
    return True


class WaveRun:
    def __init__(self, ledger, config, reader=None):
        if (ledger.calibration or not ledger.dg_source_cap or ledger.dg_source_cap > dollars(190)
                or not 0 < ledger.caps[2] <= dollars(72)):
            raise ValueError("Measured waves require the credit-only battery ledger with a verified speech source")
        self.ledger, self.profile, self.lane = ledger, config["profile_sha256"], _lane(config)
        self.pilot = config.get("type_cap_policy",{}).get("pilot_batch")
        if config.get("paired_model_profile") == "paired-luna-responses-v1":
            self.pilot = config["paired_luna_acoustic_pilot"]
        if reader is None:
            from runner import deepgram_billing as reader
        self.reader = reader
        self.id = None
        self.more = False

    def choose(self, batch, ready, jobs, bound_at):
        self.more = False
        with closing(self.ledger._db()) as db:
            active = db.execute("SELECT id,batch,state,slots FROM owner_windows WHERE state IN ('open','ready')").fetchone()
            if active:
                if active[1] != batch:
                    raise ValueError("Finish the existing measured wave before starting another audio batch")
                self.id = active[0]
                if active[2]=="ready":
                    close_wave(self.ledger,self.id,self.reader)
                    self.more = True
                    return []
                pending = dict(ready)
                return [(i,pending[i]) for i,_ in json.loads(active[3]) if i in pending]
            self.id = None
            audio = [(i,n) for i,n in ready if jobs[i][1] != "text"]
            if not audio:
                return list(ready)
            if not self.lane.startswith("human-") and db.execute("SELECT 1 FROM owner_windows WHERE profile=? AND lane=? AND batch<>?",
                          (self.profile,self.lane,batch)).fetchone():
                raise ValueError("Resume the original study journal for this cohort")
            counts = _completed(db, self.profile)
            group = sorted((x for x in audio if _available(self.lane,_rank(jobs[x[0]][1]),counts)),
                           key=lambda x: _rank(jobs[x[0]][1]))
            if not group:
                return [(i,n) for i,n in ready if jobs[i][1]=="text"]
            dev_windows, = db.execute("SELECT count(*) FROM owner_windows WHERE profile=? AND lane='dev-v0'",(self.profile,)).fetchone()
            fixed = self.lane=="dev-v0" and dev_windows<2
            target = [150,500][dev_windows] if fixed else len(group)
            if self.lane=="paired":
                # Stable slot order keeps each counterbalanced version pair together.
                if len(group)%2 or any(group[k][0]//2 != group[k+1][0]//2 for k in range(0,len(group),2)):
                    raise ValueError("Cannot split an external version pair")
            group = group[:target]
        from runner.speech_lease import project_lock
        with project_lock(self.ledger,exclusive=True):
            # Prevent any previously reserved or newly admitted speech crossing the opening snapshot.
            return self._open(batch,group,jobs,bound_at,fixed)

    def _open(self,batch,group,jobs,bound_at,fixed):
        with closing(self.ledger._db()) as db:
            if db.execute("SELECT 1 FROM owner_windows WHERE state IN ('open','ready')").fetchone():
                raise ValueError("Another measured speech wave opened before the balance observation")
        opening = self.reader.observe_balance(ROOT)
        before, precision = balance_amount(opening)
        with closing(self.ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM owner_windows WHERE state IN ('open','ready')").fetchone():
                raise ValueError("Another measured speech wave opened during the balance observation")
            balances = self.ledger._balances(db)
            speech = min(before,balances["deepgram"],balances["deepgram_source"])
            model = min(balances["llm"],balances["openai"])
            width = 2 if self.lane=="paired" else 1
            affordable = 0
            for start in range(0,len(group),width):
                quotes = [bound_at(i) for i,_ in group[start:start+width]]
                dg = sum(b.deepgram for b in quotes)
                llm = sum(b.llm for b in quotes)
                if dg>speech or llm>model:
                    break
                affordable += len(quotes)
                speech -= dg
                model -= llm
            if affordable<len(group) and (fixed or affordable<1):
                raise BudgetExceeded("Cannot fully reserve the next measured wave within posted and authorized credit")
            group = group[:affordable]
            wid = uuid.uuid4().hex
            slots = [(i,jobs[i][1]) for i,_ in group]
            db.execute("""INSERT INTO owner_windows(id,batch,profile,lane,opening,precision,slots,state,opening_evidence)
                          VALUES(?,?,?,?,?,?,?,'open',?)""",
                       (wid,batch,self.profile,self.lane,before,precision,json_text(slots),json_text(opening)))
            db.execute("INSERT OR IGNORE INTO owner_policy VALUES(?)",(self.profile,))
            if self.pilot:
                db.execute("INSERT OR IGNORE INTO owner_profile_pilots VALUES(?,?)",(self.profile,self.pilot))
            db.executemany("INSERT INTO owner_tickets VALUES(?,?)",
                           [(attempt_ticket(batch,i,k),wid) for i,_ in group for k in (1,2)])
            self.ledger._reserve(db,batch,[(attempt_ticket(batch,i,n+1),bound_at(i)) for i,n in group])
            db.commit()
            self.id = wid
        self.ledger.export()
        return group

    def finish(self, done):
        if not self.id:
            return
        with closing(self.ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            slots,state = db.execute("SELECT slots,state FROM owner_windows WHERE id=?",(self.id,)).fetchone()
            if state != "open" or not all(i in done for i,_ in json.loads(slots)):
                return
            db.execute("UPDATE owner_windows SET state='ready',closed_at=? WHERE id=?",
                       (datetime.now(timezone.utc).isoformat(),self.id))
            db.commit()
        close_wave(self.ledger,self.id,self.reader)
        self.more = True

    def archive(self, directory, batch, jobs):
        with closing(self.ledger._db()) as db:
            rows = _archive_rows(db,batch,self.profile)
        verify_archive(rows,batch,self.profile,[(i,c) for i,(_,c,_) in enumerate(jobs) if c!="text"])
        atomic_lines(Path(directory)/"speech-waves.jsonl",rows)


def _archive_rows(db,batch,profile):
    result=[]
    for wid,state,slots,op,cl,us,posted,end,decision in db.execute("""SELECT w.id,state,slots,opening_evidence,
            closing_evidence,usage_evidence,settled,closed_at,r.decision FROM owner_windows w
            LEFT JOIN owner_resolutions r ON w.id=r.window_id WHERE batch=? AND profile=? ORDER BY w.rowid""",(batch,profile)):
        meters=[{"bound":cap,"regular":regular,"seconds":sec,"characters":chars,"samples":json.loads(samp) if samp else None}
                for cap,regular,sec,chars,samp in db.execute("""SELECT s.reserved_dg,e.regular,e.seconds,e.characters,e.samples
                    FROM owner_tickets t JOIN spend s USING(ticket) LEFT JOIN speech_submissions e USING(ticket)
                    WHERE window_id=? ORDER BY t.ticket""",(wid,))]
        row={"window":wid,"batch":batch,"profile":profile,"state":state,"slots":json.loads(slots),"meters":meters,
             "opening":json.loads(op),"closing":json.loads(cl) if cl else None,"closed_at":end,
             "usage":json.loads(us) if us else None,"posted_nusd":posted,"resolution":json.loads(decision) if decision else None}
        row["receipt_sha256"]=sha256(json_text(row).encode()).hexdigest()
        result.append(row)
    return result


def _api_tolerance(usage,opening,closing_read):
    endpoints = usage.get("requests_by_endpoint")
    count = usage.get("requests",sum((endpoints or {}).values()))
    cost_quantum = dollars(usage.get("provider_cost_resolution_usd","0.00001"))
    balance_quanta = sum(dollars(r.get("balance_resolution_usd","0.000000001")) for r in (opening,closing_read))
    return max(1,(count*cost_quantum+balance_quanta+1)//2+1)


def verify_archive(rows,batch,profile,expected_slots,*,ledger_path=None):
    actual = []
    if len({r["window"] for r in rows}) != len(rows):
        raise ValueError("Duplicate billing window")
    for r in rows:
        if (r["batch"] != batch or r["profile"] != profile or r["state"] not in ("posted","retained")
                or not isinstance(r.get("usage"),dict) or not isinstance(r.get("closing"),dict)):
            raise ValueError("Missing terminal speech-wave billing evidence")
        if r["state"]=="posted":
            before,_ = balance_amount(r["opening"])
            after,_ = balance_amount(r["closing"])
            if (type(r["posted_nusd"]) is not int or not 0<=r["posted_nusd"]==before-after
                    or r["opening"]["project_fingerprint"]!=r["closing"]["project_fingerprint"]):
                raise ValueError("Wave totals differ from the two project readings")
            op,cl,us=r["opening"],r["closing"],r["usage"]
            meters=r.get("meters",[])
            if (us.get("status")!="complete" or us.get("project_fingerprint")!=op["project_fingerprint"]
                    or not _utc(op["utc"])==_utc(us["start_utc"])<_utc(us["end_utc"])==_utc(r["closed_at"])<=_utc(cl["utc"])
                    or not us.get("utc") or _utc(us["utc"])<_utc(r["closed_at"])
                    or r.get("resolution") is not None or not len(r["slots"])<=len(meters)<=2*len(r["slots"])):
                raise ValueError("Invalid posted speech interval, project, meter count or usage status")
            for m in meters:
                if (not isinstance(m["samples"],list) or not m["samples"] or any(type(s)!=int or s<0 for s in m["samples"])
                        or m["seconds"]!=sum((s+15999)//16000 for s in m["samples"])
                        or m["regular"]!=speech_cost_nusd(m["seconds"],m["characters"]) or m["bound"]<m["regular"]):
                    raise ValueError("Invalid archived speech meter")
            endpoints=us.get("requests_by_endpoint",{})
            records=[(None,m["bound"],m["regular"],m["seconds"],m["characters"],None,json_text(m["samples"])) for m in meters]
            tol=_api_tolerance(us,op,cl)
            drop=before-after
            if (endpoints.get("listen")!=sum(len(m["samples"]) for m in meters) or endpoints.get("speak")!=len(meters)
                    or us.get("requests",sum(endpoints.values()))!=sum(endpoints.values())
                    or us.get("provider_cost_usd") is None or (dollars(us["provider_cost_usd"])>0 and drop<=0)
                    or _billing_difference(us,drop,sum(m["regular"] for m in meters),tol,sum(m["seconds"] for m in meters),
                                           sum(m["characters"] for m in meters),sum(m["bound"] for m in meters),records)):
                raise ValueError("Posted archive does not substantiate its sockets, units or provider debit")
        else:
            resolution=r.get("resolution") or {}
            if (resolution.get("action")!="retain_full_reservations" or resolution.get("window")!=r["window"]
                    or resolution.get("owner_authorized") is not True or r.get("posted_nusd") is not None
                    or _utc(resolution["utc"])<_utc(r["closing"]["utc"])):
                raise ValueError("Retained wave lacks a recorded owner decision")
        if r.get("receipt_sha256")!=sha256(json_text({k:v for k,v in r.items() if k!="receipt_sha256"}).encode()).hexdigest():
            raise ValueError("Billing receipt digest differs")
        actual.extend(map(tuple,r["slots"]))
    if sorted(actual)!=sorted(expected_slots):
        raise ValueError("Billing evidence must cover each frozen audio slot exactly once")
    if ledger_path is not None:
        import sqlite3
        with closing(sqlite3.connect(Path(ledger_path).resolve(strict=True).as_uri()+"?mode=ro",uri=True)) as db:
            if rows!=_archive_rows(db,batch,profile):
                raise ValueError("Billing archive differs from the independently recorded project ledger")


def _billing_difference(usage, drop, regular, precision, seconds, chars, limit, records):
    if usage.get("status") not in ("complete","unavailable"):
        return "provider usage is still pending"
    if usage.get("unexpected_endpoints"):
        return "unexpected provider traffic in the isolated window"
    official = usage.get("provider_cost_usd")
    cost_matches = official is not None and abs(drop-dollars(official))<precision
    stt_raw = usage.get("stt_connection_seconds")
    tts_raw = usage.get("tts_connection_characters")
    processed_proven = False
    if tts_raw is not None and (
            not isinstance(tts_raw,list) or len(tts_raw)!=len(records)
            or any(type(n) is not int or n<0 for n in tts_raw)
            or sorted(tts_raw)!=sorted(r[4] for r in records)
            or usage.get("requests_by_endpoint",{}).get("speak")!=len(records)):
        return "provider per-socket TTS usage differs from the wave submissions"
    if stt_raw is not None:
        if any(not r[6] for r in records):
            return "per-connection submitted PCM evidence is missing"
        submitted = sorted(n for r in records for n in json.loads(r[6]))
        try:
            processed = sorted(Decimal(str(value)) for value in stt_raw)
            valid = (isinstance(stt_raw,list) and len(processed)==len(submitted)
                     and usage.get("requests_by_endpoint",{}).get("listen")==len(submitted)
                     and all(n.is_finite() and 0<=n<=Decimal(samples)/16000+Decimal(".001")
                             for n,samples in zip(processed,submitted))
                     and (usage.get("stt_seconds") is None or usage["stt_seconds"]==
                          sum(n.to_integral_value(rounding=ROUND_CEILING) for n in processed))
                     and (usage.get("actual_processed_seconds") is None or sum(processed)==
                          Decimal(str(usage["actual_processed_seconds"]))))
        except (ArithmeticError,TypeError,ValueError):
            valid = False
        if not valid:
            return "provider STT sockets or durations exceed the submitted PCM evidence"
        if tts_raw is not None:
            processed_proven = cost_matches and usage["status"]=="complete"
    if ((usage.get("stt_seconds") is not None and usage["stt_seconds"] != seconds and not processed_proven)
            or (usage.get("tts_characters") is not None and usage["tts_characters"] != chars)):
        return "provider usage units differ from the wave submissions"
    has_units = usage.get("stt_seconds") is not None or usage.get("tts_characters") is not None
    attributable = abs(drop-regular)<precision or (has_units and cost_matches and usage["status"]=="complete")
    if (regular<=0 or drop<0 or drop>limit or (official is not None and not cost_matches) or not attributable):
        return "posted balance or usage differs from the wave submissions"
    return None


def _settle_records(db, records, drop, regular):
    cumulative = allocated = 0
    for ticket,limit,weight,_,_,model,_ in records:
        cumulative += weight
        target = drop*cumulative//regular
        charge = target-allocated
        if charge>limit:
            raise ValueError("Posted allocation exceeds a ticket bound; reservations retained")
        db.execute("UPDATE spend SET dg=?,llm=COALESCE(?,reserved_llm),state=? WHERE ticket=?",
                   (charge,model,"reserved" if model is None else "settled",ticket))
        allocated = target


def posted_pilot(ledger,batch,opening,closing_read,usage,*,journal,window_start_utc=None,window_end_utc=None):
    from runner.journal import calibration_audio_tickets
    expected = calibration_audio_tickets(journal,batch)
    return _posted_pilot(ledger,batch,opening,closing_read,usage,expected=expected,
                         window_start_utc=window_start_utc,window_end_utc=window_end_utc)


def _posted_pilot(ledger,batch,opening,closing_read,usage,*,expected,window_start_utc=None,window_end_utc=None,
                  api_sources=False):
    before,precision = balance_amount(opening)
    after,closing_precision = balance_amount(closing_read)
    fingerprint = opening["project_fingerprint"]
    start = _utc(window_start_utc or opening["utc"])
    end = _utc(window_end_utc or closing_read["utc"])
    if (closing_precision != precision or fingerprint!=closing_read["project_fingerprint"]
            or fingerprint!=usage.get("project_fingerprint") or _utc(usage["start_utc"])!=start
            or _utc(usage["end_utc"])!=end or not _utc(opening["utc"])<=start<end<=_utc(closing_read["utc"])):
        raise ValueError("Pilot observations disagree on project, precision or interval")
    evidence = json_text({"opening":opening,"closing":closing_read,"usage":usage})
    with closing(ledger._db()) as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT evidence,result FROM posted_pilots WHERE batch=?",(batch,)).fetchone()
        if prior:
            if evidence!=prior[0]:
                raise ValueError("Original posted pilot evidence differs")
            return json.loads(prior[1])
        if db.execute("SELECT 1 FROM speech_matches WHERE batch=?",(batch,)).fetchone():
            raise ValueError("Pilot has a prior billing match; preserve it for review")
        records = list(db.execute("""SELECT s.ticket,s.reserved_dg,e.regular,e.seconds,e.characters,e.llm,e.samples
            FROM spend s LEFT JOIN speech_submissions e ON s.ticket=e.ticket AND e.tariff=?
            WHERE s.batch=? AND s.reserved_dg>0 ORDER BY s.ticket""",(ledger._speech_tariff(),batch)))
        if {r[0] for r in records}!=expected or any(r[2] is None for r in records):
            raise ValueError("All pilot attempts and retries require certain speech meters")
        regular,seconds,chars=(sum(r[i] for r in records) for i in (2,3,4))
        limit=sum(r[1] for r in records)
        drop=before-after
        tolerance = _api_tolerance(usage, opening, closing_read) if api_sources else precision
        reason = _billing_difference(usage,drop,regular,tolerance,seconds,chars,limit,records)
        if api_sources:
            endpoints = usage.get("requests_by_endpoint", {})
            if (usage.get("status") != "complete" or usage.get("provider_cost_usd") is None
                    or usage.get("stt_connection_seconds") is None or usage.get("tts_connection_characters") is None
                    or any(not r[6] for r in records)
                    or endpoints.get("listen") != sum(len(json.loads(r[6])) for r in records)
                    or endpoints.get("speak") != len(records) or usage.get("requests") != sum(endpoints.values())
                    or (dollars(usage["provider_cost_usd"]) > 0 and drop <= 0)):
                reason = reason or "Complete official socket meters, request dollars and positive posted debit required"
        result={"batch":batch,"console_drop_nusd":drop,"regular_nusd":regular,"reserved_deepgram_nusd":limit,
                "rounded_seconds":seconds,"submitted_tts_characters":chars,"complete_attempts":len(records),
                "provider_rounded_stt_seconds":usage.get("stt_seconds"),
                "provider_processed_seconds":usage.get("actual_processed_seconds")}
        if reason:
            return {**result,"status":"decision_required","reason":reason,"retained_holds":True}
        small = min(regular,drop)<max(dollars(".25"),25*precision)
        result.update(status="deferred_to_first_measured_wave" if small else "posted",
                      retained_holds=small,actual_vs_model_nusd=drop-regular)
        if not small:
            _settle_records(db,records,drop,regular)
        db.execute("INSERT OR IGNORE INTO owner_policy VALUES('posted-pilot')")
        db.execute("INSERT INTO posted_pilots VALUES(?,?,?)",(batch,evidence,json_text(result)))
        db.commit()
    ledger.export()
    return result


def close_wave(ledger, window, reader=None):
    from runner.speech_lease import project_lock
    with project_lock(ledger,exclusive=True):
        return _close_drained_wave(ledger,window,reader)


def _close_drained_wave(ledger, window, reader):
    if reader is None:
        from runner import deepgram_billing as reader
    with closing(ledger._db()) as db:
        row = db.execute("""SELECT state,opening,precision,opening_evidence,closed_at,settled
                            FROM owner_windows WHERE id=?""",(window,)).fetchone()
        records = list(db.execute("""SELECT s.ticket,s.reserved_dg,e.regular,e.seconds,e.characters,e.llm,e.samples
            FROM owner_tickets w JOIN spend s USING(ticket) LEFT JOIN speech_submissions e
            ON s.ticket=e.ticket AND e.tariff=? WHERE w.window_id=? ORDER BY s.ticket""",(ledger._speech_tariff(),window)))
    if not row or row[0] not in ("ready","posted"):
        raise ValueError("The entire wave must drain before its closing reading")
    if row[0]=="posted":
        return {"window":window,"state":"posted","speech_nusd":row[5]}
    _,before,precision,opening,end,_ = row
    opening = json.loads(opening)
    complete_meters = bool(records) and all(r[2] is not None and r[6] for r in records)
    if complete_meters:
        regular,seconds,characters = (sum(r[i] for r in records) for i in (2,3,4))
        sockets = sum(len(json.loads(r[6])) for r in records)
        limit = sum(r[1] for r in records)
    # A finished worker may precede posting. Poll the fixed interval, never dispatching a second wave meanwhile.
    for attempt in range(11):
        closing_read = reader.observe_balance(ROOT)
        after, closing_precision = balance_amount(closing_read)
        try:
            usage = reader.observe_usage(ROOT,opening["utc"],end)
        except (OSError,RuntimeError,ValueError) as exc:
            usage = {"status":"unavailable","error":type(exc).__name__,"start_utc":opening["utc"],"end_utc":end}
            with closing(ledger._db()) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR IGNORE INTO owner_readings VALUES(?,?,?)",
                           (window,json_text(closing_read),json_text(usage)))
                db.execute("""UPDATE owner_windows SET closing=?,closing_evidence=?,usage_evidence=?
                              WHERE id=? AND state='ready'""",(after,json_text(closing_read),json_text(usage),window))
                db.commit()
            raise
        with closing(ledger._db()) as db:
            db.execute("INSERT OR IGNORE INTO owner_readings VALUES(?,?,?)",
                       (window,json_text(closing_read),json_text(usage)))
        if not complete_meters:
            reason = "missing or uncertain speech submissions"
            break
        if (closing_read["project_fingerprint"] != opening["project_fingerprint"] or closing_precision != precision
                or usage.get("project_fingerprint") != opening["project_fingerprint"]
                or _utc(usage["start_utc"])!=_utc(opening["utc"]) or _utc(usage["end_utc"])!=_utc(end)
                or not _utc(opening["utc"])<_utc(end)<=_utc(closing_read["utc"])):
            reason = "billing observations disagree on project, precision or interval"
            break
        drop = before-after
        endpoints = usage.get("requests_by_endpoint")
        official = usage.get("provider_cost_usd")
        # API observations retain fractional dollars. The request-log total can differ by
        # half a reported price increment per request plus rounding of the two balances.
        tolerance = _api_tolerance(usage,opening,closing_read)
        reason = _billing_difference(usage,drop,regular,tolerance,seconds,characters,limit,records)
        if not reason and (not isinstance(endpoints,dict) or endpoints.get("listen",0)!=sockets
                           or endpoints.get("speak",0)!=len(records)
                           or usage.get("requests",sum(endpoints.values()))!=sum(endpoints.values())
                           or not usage.get("utc") or _utc(usage["utc"])<_utc(end)):
            reason = "provider request coverage differs from the local STT and TTS sockets"
        if not reason and (usage.get("status")!="complete" or official is None
                           or abs(dollars(official)-drop)>=tolerance or (dollars(official)>0 and drop<=0)
                           or (endpoints is None and (usage.get("stt_seconds") is None or usage.get("tts_characters") is None))):
            reason = "complete provider coverage and posted cost are still pending"
        if not reason:
            break
        if attempt < 10:
            sleep(30)
    drop = before-after
    with closing(ledger._db()) as db:
        db.execute("BEGIN IMMEDIATE")
        state,previous = db.execute("SELECT state,settled FROM owner_windows WHERE id=?",(window,)).fetchone()
        if state=="posted":
            return {"window":window,"state":"posted","speech_nusd":previous}
        if state!="ready":
            raise ValueError("Window disposition changed during posting; preserve its recorded liability")
        def hold(reason):
            # Persist the observed mismatch without changing a cent of liability.
            db.execute("UPDATE owner_windows SET closing=?,closing_evidence=?,usage_evidence=? WHERE id=?",
                       (after,json_text(closing_read),json_text(usage),window))
            db.commit()
            raise ValueError(f"Speech wave {window} held: {reason}. Retry the posted reading or review the window.")
        if reason:
            hold(reason)
        prior = db.execute("""SELECT 1 FROM owner_windows WHERE state='posted'
                              AND profile=(SELECT profile FROM owner_windows WHERE id=?)""",(window,)).fetchone()
        pilot = db.execute("""SELECT p.result FROM owner_windows w JOIN owner_profile_pilots f USING(profile)
                              JOIN posted_pilots p ON p.batch=f.batch WHERE w.id=?""",(window,)).fetchone()
        pilot_matches = pilot and json.loads(pilot[0])["status"]=="posted"
        if not prior and not pilot_matches and min(regular,drop) < max(dollars(".25"),25*precision):
            hold("first measured tariff sample is too small")
        # Allocate the exact posted drop by regular-rate weights. The sum equals the actual charge.
        _settle_records(db,records,drop,regular)
        db.execute("""UPDATE owner_windows SET state='posted',closing=?,settled=?,closing_evidence=?,usage_evidence=?
                      WHERE id=?""",(after,drop,json_text(closing_read),json_text(usage),window))
        db.commit()
    ledger.export()
    return {"window":window,"state":"posted","speech_nusd":drop}


def main():
    from runner.__main__ import project_ledger
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("plan","status","close","retain"))
    parser.add_argument("window", nargs="?")
    parser.add_argument("--owner-authorized",action="store_true",help="Owner reviewed a failed window and accepts retaining every liability")
    args = parser.parse_args()
    ledger = project_ledger()
    if args.action in ("close","retain"):
        if not args.window or not re.fullmatch("[0-9a-f]{32}",args.window):
            parser.error("Supply the window ID from status")
        with closing(ledger._db()) as db:
            meta = db.execute("SELECT batch,profile,lane,state FROM owner_windows WHERE id=?",(args.window,)).fetchone()
        if not meta:
            raise ValueError("Unknown measured speech window")
        human = re.fullmatch(r"interactive-voice-([0-9a-f]{32})",meta[0]) if meta[2].startswith("human-") else None
        if human and meta[3]=="open" and args.action=="close":
            from runner.journal import run_lock
            # Only an exited microphone worker can relinquish this lifetime lock before closure.
            with run_lock(ledger.directory/"local/human-wave-locks"/meta[0]), closing(ledger._db()) as db:
                db.execute("UPDATE owner_windows SET state='ready',closed_at=? WHERE id=? AND state='open'",
                           (datetime.now(timezone.utc).isoformat(),args.window))
        if args.action=="close":
            result = close_wave(ledger,args.window)
        else:
            if not args.owner_authorized:
                parser.error("Retaining a failed wave requires the owner's explicit decision")
            with closing(ledger._db()) as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT state,closing_evidence FROM owner_windows WHERE id=?",(args.window,)).fetchone()
                if not row or row[0] not in ("ready","retained") or not row[1]:
                    raise ValueError("Only a drained wave with a recorded closing observation can be retained")
                db.execute("UPDATE owner_windows SET state='retained' WHERE id=?",(args.window,))
                db.execute("INSERT OR IGNORE INTO owner_resolutions VALUES(?,?)",(args.window,json_text({
                    "window":args.window,"action":"retain_full_reservations","owner_authorized":True,
                    "utc":datetime.now(timezone.utc).isoformat()})))
                db.commit()
            result = {"window":args.window,"state":"retained","released_nusd":0}
        if human:
            engine = WaveRun(ledger,{"profile_sha256":meta[1],"purpose":"human","agent_version":"v1"})
            engine.archive(ledger.directory/"local/human"/human[1],meta[0],[(None,"clean",1)])
    elif args.action=="plan":
        from runner.budget import Caps, ceiling
        from runner.calibration import study_profile
        profile=study_profile(ROOT)
        if profile.get("speech_policy")!=POLICY:
            raise ValueError("Pin the owner-read wave policy before planning measured reservations")
        from runner.cap_policy import for_type, untyped_canary
        bound=ceiling(True,caps=untyped_canary(profile),model_id=profile["model_id"])
        remaining=ledger.balances()
        affordable=min(remaining["llm"]//bound.llm,remaining["openai"]//bound.llm,
                       remaining["deepgram"]//bound.deepgram,remaining["deepgram_source"]//bound.deepgram)
        with closing(ledger._db()) as db:
            n,=db.execute("SELECT count(*) FROM owner_windows WHERE profile=? AND lane='dev-v0'",(profile["profile_sha256"],)).fetchone()
        result={"target_audio_calls":(150,500)[n] if n<2 else None,"remaining_affordable_audio_calls":max(0,affordable),
                "conversation_llm_nusd":bound.llm,"conversation_speech_nusd":bound.deepgram,
                "remaining_nusd":remaining,"opening_balance_required_at_dispatch":True}
        if "type_cap_policy" in profile:
            from dataclasses import asdict
            from runner.type_caps import wave_bounds
            typed = {t:{"caps":asdict(for_type(profile,t))} for t in profile["type_cap_policy"]["caps_by_type"]}
            result.update(cap_table_sha256=profile["type_cap_policy"]["table_sha256"],
                          costs_by_type_and_dev_wave_ranges=wave_bounds(typed),
                          single_conversation_basis="component-wise maximum for an untyped canary")
    else:
        with closing(ledger._db()) as db:
            result = [{"window":w,"lane":lane,"state":state,"slots":len(json.loads(slots)),"speech_nusd":spend}
                      for w,lane,state,slots,spend in db.execute(
                          "SELECT id,lane,state,slots,settled FROM owner_windows ORDER BY rowid")]
    print(json.dumps(result,indent=2))


if __name__=="__main__":
    main()
