"""Prepay one production browser Aura adapter and reconcile its private project window."""

import argparse
from contextlib import ExitStack, closing
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from runner import __main__ as cli
from runner import deepgram_billing as billing
from runner.budget import Bound, Caps, USD, atomic_lines, speech_cost_nusd
from runner.speech_lease import check_ticket, project_lock
from runner.waves import balance_amount


CAPS = Caps(agent_chars=512)
BOUND = Bound(deepgram=speech_cost_nusd(0, CAPS.agent_chars, margin=True))
PREFIX = "browser-aura-check-"


def _save(directory, name, data):
    atomic_lines(directory/name, [data])


def _read(directory, name):
    return json.loads((directory/name).read_bytes())


def _context():
    root=Path(os.environ.get("VOICE_BATTERY_BILLING_ROOT",cli.ROOT)).resolve(strict=True)
    limits=root/"results/local/limits.json"
    if not (root/"results/.spend.sqlite").is_file() or not limits.is_file():
        raise ValueError("An existing credit-only project ledger is required")
    spec=json.loads(limits.read_bytes())
    if spec.get("credit_only") is not True or Decimal(str(spec.get("dg_source_cap",0)))<=0:
        raise ValueError("The project needs a verified credit-only Deepgram source")
    cli.ROOT=root  # The dedicated diagnostic process must use the same canonical ledger.
    return root,cli.project_ledger(calibration=True)


def _speech_key(root):
    # Match the management reader's file-first rotation policy in this dedicated process.
    path=root/".env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name,sep,value=line.partition("=")
            if sep and name.strip()=="DEEPGRAM_API_KEY":
                key=value.strip().strip("'\"")
                if key:
                    return key
                raise ValueError("Empty local Deepgram key")
    key=os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        raise ValueError("Missing Deepgram key")
    return key


def _ticket(ledger, plan):
    batch=plan["batch"]
    if not re.fullmatch(PREFIX+r"[0-9a-f]{32}",batch) or plan["ticket"]!=batch+"/aura/1":
        raise ValueError("Invalid browser Aura reservation identity")
    with closing(sqlite3.connect(ledger.path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        check_ticket(db,plan["ticket"])
        row=db.execute("SELECT batch,reserved_llm,reserved_dg,reserved_tts,state,dg FROM spend WHERE ticket=?",
                       (plan["ticket"],)).fetchone()
    if not row or row[:4]!=("calibration/"+batch,0,BOUND.deepgram,0):
        raise ValueError("The canonical calibration reservation does not match this diagnostic")
    return row[4:]


def _local(tts):
    from agent.voice.providers import _request_fingerprint
    meters=[{"fingerprint":_request_fingerprint(socket),"characters":n}
            for socket,n in tts.characters_per_connection.items()]
    return {"tts":meters,"characters":tts.submitted_characters,"connected_once":tts.connected_once,
            "uncertain":tts.uncertain,"stt_seconds":0,"end_utc":billing._now()}


def _settle(directory,ledger,plan,result):
    _save(directory,"decision.json",result)
    ledger.settle(plan["ticket"],Bound(deepgram=result["settled_nusd"]))
    ledger.export()
    result={**result,"charges_settled":True}
    _save(directory,"billing.json",result)
    return result


def _compare(opening, local, closing_read, usage):
    """Require the exact official TTS sockets and a positive debit attributable to their reported cost."""
    def retain(reason):
        return {"status":"retained","reason":reason,"held_nusd":BOUND.deepgram}
    before,precision=balance_amount(opening)
    after,other_precision=balance_amount(closing_read)
    if not (opening["project_fingerprint"]==usage.get("project_fingerprint")==closing_read["project_fingerprint"]
            and precision==other_precision and billing._time(opening["utc"])==billing._time(usage["start_utc"])
            and billing._time(local["end_utc"])==billing._time(usage["end_utc"])
            and billing._time(opening["utc"])<billing._time(local["end_utc"])<=billing._time(closing_read["utc"])):
        return retain("project_or_interval_mismatch")
    sockets=local["tts"]
    if (local["uncertain"] or not local["connected_once"] or local["stt_seconds"]!=0 or not sockets
            or any(not re.fullmatch(r"[0-9a-f]{64}",str(s["fingerprint"])) or type(s["characters"]) is not int
                   or s["characters"]<0 for s in sockets)):
        return retain("missing_or_uncertain_local_meter")
    expected={s["fingerprint"]:s["characters"] for s in sockets}
    chars=local["characters"]
    if len(expected)!=len(sockets) or not 0<chars==sum(expected.values())<=CAPS.agent_chars:
        return retain("local_character_or_cap_mismatch")
    seen={}
    cost=Decimal(0)
    for m in usage.get("request_meters",[]):
        key=m["fingerprint"]
        if m.get("endpoint")!="speak" or key not in expected or key in seen:
            return retain("unexpected_request")
        if m.get("characters") is None or m.get("provider_cost_usd") is None:
            return retain("posting_pending")
        amount=billing._amount(m["provider_cost_usd"])
        if expected[key]!=m["characters"] or amount is None:
            return retain("provider_meter_mismatch")
        seen[key]=m["characters"]
        cost+=amount
    if (usage.get("status")!="complete" or set(seen)!=set(expected) or usage.get("missing_fields")):
        return retain("posting_pending")
    request_hash=sha256("\n".join(sorted(expected)).encode()).hexdigest()
    if (usage.get("request_set_sha256")!=request_hash or usage.get("requests")!=len(seen)
            or usage.get("requests_by_endpoint")!={"speak":len(seen)} or usage.get("unexpected_endpoints")!=0
            or usage.get("stt_seconds")!=0 or billing._amount(usage.get("actual_processed_seconds"))!=0
            or usage.get("tts_characters")!=chars or billing._amount(usage.get("provider_cost_usd"))!=cost or cost<=0):
        return retain("provider_totals_mismatch")
    drop=before-after
    tolerance=Decimal(len(seen))*Decimal(".00001")+Decimal(".00000002")
    if drop<=0 or Decimal(drop)/USD<cost-tolerance:
        return retain("posted_debit_pending")
    if drop>BOUND.deepgram or abs(Decimal(drop)/USD-cost)>tolerance:
        return retain("posted_balance_mismatch")
    return {"status":"matched","settled_nusd":drop,"provider_cost_usd":str(cost),
            "balance_tolerance_usd":str(tolerance),"request_set_sha256":request_hash,"characters":chars,
            "list_nusd":speech_cost_nusd(0,chars)}


def _observe(directory, root, ledger, plan, *, recovery):
    state,charged=_ticket(ledger,plan)
    if state=="settled":
        result=_read(directory,"decision.json")
        if charged!=result.get("settled_nusd") or result["status"] not in ("matched","unused"):
            raise ValueError("Existing settlement differs from the saved evidence")
        return _settle(directory,ledger,plan,result)
    if state!="reserved":
        raise ValueError("Expected an unsettled calibration reservation")
    prior_path=directory/"billing.json"
    if recovery and prior_path.is_file():
        prior=_read(directory,"billing.json")
        if prior.get("reason") in {"unexpected_request","activity_after_original_window",
                                   "missing_or_uncertain_local_meter","local_character_or_cap_mismatch",
                                   "project_or_interval_mismatch","provider_meter_mismatch","provider_totals_mismatch",
                                   "posted_balance_mismatch"}:
            return prior
    opening=_read(directory,"opening.json")
    local=_read(directory,"meter.json")
    seq=len(list(directory.glob("*-closing.json")))+1
    tag=f"{seq:03d}"
    closing_read=billing.observe_balance(root)
    _save(directory,tag+"-closing.json",closing_read)
    usage=billing.observe_usage(root,opening["utc"],local["end_utc"],include_request_meters=True)
    _save(directory,tag+"-usage.json",usage)
    result=_compare(opening,local,closing_read,usage)
    # Once the original lock was released, a later project debit could include other activity.
    if result["status"]=="matched" and recovery:
        tail=billing.observe_usage(root,local["end_utc"],closing_read["utc"],include_request_meters=True)
        _save(directory,tag+"-tail.json",tail)
        if not (tail.get("project_fingerprint")==opening["project_fingerprint"] and tail.get("requests")==0
                and tail.get("requests_by_endpoint")=={} and tail.get("request_meters")==[] and not tail.get("unexpected_endpoints")
                and not tail.get("missing_fields") and tail.get("request_set_sha256")==sha256(b"").hexdigest()
                and tail.get("stt_seconds")==tail.get("tts_characters")==0 and billing._amount(tail.get("provider_cost_usd"))==0
                and billing._time(tail["start_utc"])==billing._time(local["end_utc"])
                and billing._time(tail["end_utc"])==billing._time(closing_read["utc"])):
            result={"status":"retained","reason":"activity_after_original_window","held_nusd":BOUND.deepgram}
    result.update(ticket=plan["ticket"],observation=tag,exact_interval=[opening["utc"],local["end_utc"]])
    if result["status"]=="matched":
        return _settle(directory,ledger,plan,result)
    _save(directory,"billing.json",result)
    return result


class Session:
    def __init__(self, directory, root, ledger, plan, locks):
        self.directory,self.root,self.ledger,self.plan,self._locks=directory,root,ledger,plan,locks
        self._tts=None
        self._offered=False
        self._closed=False

    def tts_factory(self):
        if self._offered or self._closed:
            raise ValueError("A funded diagnostic exposes exactly one fresh Aura adapter")
        try:
            if _ticket(self.ledger,self.plan)!=("reserved",BOUND.deepgram):
                raise ValueError("Aura is not prepaid")
            from agent.voice.providers import deepgram_services
            _unused,self._tts=deepgram_services(_speech_key(self.root),CAPS,capture_source_evidence=True)
            self._offered=True
            _save(self.directory,"factory.json",{"factory_offered":True,"utc":billing._now()})
            return self._tts
        except BaseException:
            try:
                self.close()
            finally:
                raise

    def close(self):
        if self._closed:
            return _read(self.directory,"billing.json")
        self._closed=True
        try:
            if not self._offered:
                result={"status":"unused","reason":"no_provider_adapter_exposed","settled_nusd":0,"ticket":self.plan["ticket"]}
                return _settle(self.directory,self.ledger,self.plan,result)
            _save(self.directory,"meter.json",_local(self._tts))
            return _observe(self.directory,self.root,self.ledger,self.plan,recovery=False)
        except Exception as error:
            result={"status":"retained","reason":"close_error","error":type(error).__name__,"ticket":self.plan["ticket"],
                    "held_nusd":BOUND.deepgram}
            _save(self.directory,"billing.json",result)
            return result
        finally:
            self._locks.close()


def open_session(out: Path):
    root,ledger=_context()
    directory=Path(out).resolve()/"funding"
    directory.mkdir(parents=True,exist_ok=False)
    batch=PREFIX+uuid4().hex
    plan={"schema":1,"batch":batch,"ticket":batch+"/aura/1","cap_characters":CAPS.agent_chars,
          "reserved_nusd":BOUND.deepgram,"created_utc":billing._now(),"source":"calibration"}
    _save(directory,"plan.json",plan)
    ledger.reserve(batch,[(plan["ticket"],BOUND)])
    locks=ExitStack()
    try:
        locks.enter_context(project_lock(ledger,exclusive=True))
        if _ticket(ledger,plan)!=("reserved",BOUND.deepgram):
            raise ValueError("No matching project reservation")
        opening=billing.observe_balance(root)
        _save(directory,"opening.json",opening)
        if balance_amount(opening)[0]<BOUND.deepgram:
            raise ValueError("Posted credit is below the diagnostic bound")
        return Session(directory,root,ledger,plan,locks)
    except BaseException:
        try:
            result={"status":"unused","reason":"opening_failed_before_factory","ticket":plan["ticket"],"settled_nusd":0}
            _settle(directory,ledger,plan,result)
        finally:
            locks.close()
        raise


def recover(out):
    root,ledger=_context()
    directory=Path(out).resolve()/"funding"
    plan=_read(directory,"plan.json")
    with project_lock(ledger,exclusive=True):
        return _observe(directory,root,ledger,plan,recovery=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description="Management-only reconciliation of a completed browser Aura diagnostic")
    parser.add_argument("--recover",type=Path,required=True,metavar="OUT")
    print(json.dumps(recover(parser.parse_args().recover),sort_keys=True))
