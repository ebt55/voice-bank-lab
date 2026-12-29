"""Read-only audit of speech evidence before the original acoustic recheck window."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from zipfile import ZipFile


RATE = 16_000
NUSD_PER_MINUTE = 9_200_000
NUSD_PER_CHAR = 30_000
REGION = "api.in.deepgram.com"
ORIGINAL = "067f35affa6840cbb39bc988d7121a76"
REPAIRED = "f097e1292c194b62b07a847e5e0939c9"
CUTOFF = "2026-11-20T08:59:37.3741758+00:00"
F4_OLD = "voice-calibration-01"
F4_NEW = "voice-calibration-v2-01"
WARM = f"{F4_OLD}/diagnostics/warm-caller-replay"
MOBILE = f"{F4_OLD}/diagnostics/mobile-no-smart-format/replay.jsonl"
WAVES = [*(f"name-stt-v2/wave-{i:02d}" for i in range(1,5)),*(f"otp-stt-v2/wave-{i:02d}" for i in (1,2))]
DIAGNOSTICS = [F4_OLD, WARM, *WAVES, F4_NEW, "dob-format-ab-01"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def rounded(samples):
    require(type(samples) is int and samples>=0,"Invalid sample meter")
    return (samples + RATE-1)//RATE


def list_nusd(seconds, chars):
    return (seconds*NUSD_PER_MINUTE+59)//60 + chars*NUSD_PER_CHAR


def digest(data):
    return sha256(data).hexdigest()


def readonly(path):
    connection = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return closing(connection)


class Audit:
    def __init__(self, root):
        self.root = root
        self.digests = {}
        self.tickets = {}
        self.groups = defaultdict(Counter)
        self.sockets = {}
        self.batches = set()
        self.gaps = []
        self.non_speech_failures = []

    def read(self, relative):
        data = (self.root / relative).read_bytes()
        self.digests[relative] = digest(data)
        return [json.loads(line) for line in data.splitlines()]

    def local(self, relative):
        return self.read(f"results/local/{relative}")

    def socket(self, group, channel, identity, units):
        key = (channel, identity)
        if key in self.sockets:
            require(self.sockets[key]==units, f"Inconsistent repeated {channel} submission {identity}")
            self.groups[group]["duplicate_socket_observations"] += 1
            return
        self.sockets[key] = units
        totals = self.groups[group]
        if channel=="stt":
            totals["connections"] += 1
            totals["samples"] += units
            totals["rounded_stt_seconds"] += rounded(units)
        else:
            totals["submitted_tts_characters"] += units

    def diagnostic(self, group, row, raw_chars=None):
        ticket, result, meter = row["ticket"],row["result"],row["meter"]
        require(ticket and ticket not in self.tickets, "Duplicate ticket in canonical journal")
        require(not meter["uncertain"] and not result.get("meter_uncertain"), f"Uncertain meter {ticket}")
        self.tickets[ticket] = row.get("batch",ticket.split("/")[0])
        totals=self.groups[group]
        totals["metered_tickets"] += 1
        samples=result.get("stt_connection_samples",[])
        ids=result.get("stt_request_ids",[])
        # Same connection before and after keepalive. Only the last cumulative sample count represents usage.
        if "later_input" in result:
            first, last = result["first_input"], result["later_input"]
            require(first["stt_request_ids"]==last["stt_request_ids"] and samples==last["stt_connection_samples"]
                    and all(x<=y for x,y in zip(first["stt_connection_samples"],samples,strict=True)), "Inconsistent keepalive")
            ids=last["stt_request_ids"]
        require(len(samples)==len(ids) and all(ids),f"Missing STT receipt {ticket}")
        seconds=sum(rounded(n) for n in samples)
        chars=result.get("submitted_characters",0)
        require(isinstance(chars,int) and chars>=0 and (seconds,chars,list_nusd(seconds,chars))==
                (meter["rounded_stt_seconds"],meter["submitted_tts_characters"],meter["modeled_nusd"]), f"Meter mismatch {ticket}")
        totals["journal_regular_nusd"] += meter["modeled_nusd"]
        for req,n in zip(ids,samples,strict=True):
            self.socket(group,"stt",req,n)
        if chars:
            require(raw_chars==chars and bool(result.get("tts_request_id")), f"Aura character/receipt mismatch {ticket}")
            self.socket(group,"tts",result["tts_request_id"],chars)
            totals["tts_socket_receipts"] += 1

    def diagnostic_directory(self, group):
        plan,=self.local(group+"/plan.jsonl")
        require(plan["mode"]=="live" and plan["stt_model"]=="nova-3" and plan["region"]==REGION, "Unexpected diagnostic")
        self.batches.add("calibration/"+plan["batch"])
        chars={}
        if group in (F4_OLD,F4_NEW):
            for row in self.local(group+"/checks.jsonl"):
                if "tts" in row:
                    chars[row["check"]]=len(row["expected_text"])+1
                elif "later_tts" in row:
                    # Both archived soaks signaled a completed second reply. The probe sent the literal "Okay.".
                    require(row["later_tts"]["outcome"]=="audio_end", "Incomplete soak follow-up")
                    chars["keepalive"]=len(row["expected_text"])+1+len(row["later_tts"].get("spoken_text","Okay."))+1
        for row in self.local(group+"/attempts.jsonl"):
            if row.get("meter"):
                require(row["state"]=="completed", "Incomplete billed operation")
                self.diagnostic(group,row,chars.get(row["step"]))
            elif row.get("state")!="completed":
                require(group==F4_OLD and row["step"]=="affirmative-11" and row["error"]=="SpeechError",
                        "Review this failed attempt for unmetered Deepgram traffic")
                self.non_speech_failures.append(row["ticket"])
            else:
                received=row["result"]
                manifest=received.get("caller_speech") or received.get("manifest",{})
                require(manifest.get("request",{}).get("provider")=="openai","Review an operation without a meter")

    def mobile(self):
        row,=self.local(MOBILE)
        require(row["mode"]=="live" and row["state"]=="completed" and row["region"]==REGION,"Unexpected mobile replay")
        # source_stt_request_ids refer to the earlier formatted run. Its new request lives in result.
        require(set(row["result"]["stt_request_ids"]).isdisjoint(row["source_stt_request_ids"]),"Reused mobile receipt")
        self.diagnostic("mobile-format-off",{**row,"meter":{"rounded_stt_seconds":row["rounded_stt_seconds"],
                        "submitted_tts_characters":0,"modeled_nusd":row["modeled_deepgram_nusd"],"uncertain":False}})

    def original_audio(self, spend):
        group="original-13"
        batch="calibration/"+ORIGINAL
        self.batches.add(batch)
        rows={r["call_id"]:r for r in self.local("calibration-v2/audio/calls.jsonl") if r.get("condition")=="clean"}
        require(len(rows)==13,"Expected the original thirteen")
        with readonly(self.root/"results/local/calibration-v2/audio/.run.sqlite") as journal:
            require(journal.execute("SELECT id FROM run").fetchone()==(ORIGINAL,),"Unexpected audio cohort")
            require(journal.execute("SELECT count(*) FROM faults").fetchone()==(0,),"Review failed original audio jobs")
            for index,attempt,raw in journal.execute("SELECT id,attempt,record FROM jobs WHERE record IS NOT NULL"):
                r=json.loads(raw)
                if r.get("condition")!="clean":
                    continue
                require(rows.pop(r["call_id"])==r and r["call_id"]==f"{ORIGINAL}-{index+1}","Inconsistent projection")
                ticket=digest(f"{ORIGINAL}/{index}/{attempt}".encode())
                self.tickets[ticket]=ORIGINAL
                b=r["speech_billing"]
                seconds,chars,cost,encoded,tariff=spend.execute(
                    "SELECT seconds,characters,regular,samples,tariff FROM speech_submissions WHERE ticket=?",(ticket,)).fetchone()
                t=json.loads(tariff)
                require(b["complete"] and b["endpoint"]==t["endpoint"]==REGION and b["sample_rate"]==t["sample_rate"]==RATE
                        and t["stt_nusd_per_minute"]==NUSD_PER_MINUTE and t["tts_nusd_per_character"]==NUSD_PER_CHAR
                        and b["stt_model"]==t["stt_model"]=="nova-3" and b["tts_model"]==t["tts_model"]=="aura-2-thalia-en",
                        "Unexpected submission tariff or incomplete call")
                samples=json.loads(encoded)
                require(samples==b["samples_per_connection"] and sum(map(rounded,samples))==seconds==b["rounded_seconds"]
                        and cost==b["regular_nusd"]==list_nusd(seconds,chars),"Audio ledger mismatch")
                delivered=[turn for turn in r["transcript"] if turn["role"]=="agent"]
                require(sum(len(turn["text"])+1 for turn in delivered)==chars==b["submitted_tts_characters"]
                        ==r["voice_usage"]["reserved_tts_characters"],"Submitted original-call characters differ")
                for i,n in enumerate(samples):
                    self.socket(group,"stt",f"ticket:{ticket}/{i}",n)
                self.socket(group,"tts","ticket:"+ticket,chars)
                self.groups[group].update(metered_tickets=1,journal_regular_nusd=cost,
                                          generated_text_characters=sum(len(turn["text"]) for turn in delivered),
                                          agent_replies=len(delivered))
        require(not rows,"Some original calls have no journal rows")

    def archived_copies(self):
        """Verify that archived sources overlap the original journals; do not re-add their units."""
        evidence = self.root/"docs/evidence"
        local = self.root/"results/local"
        for origin, archive in [(F4_OLD+"/checks.jsonl","sitting1/voice-probe-original.jsonl"),
                                (WARM+"/checks.jsonl","sitting1/voice-probe-warm.jsonl"),
                                (MOBILE,"sitting1/mobile-no-smart-format.jsonl")]:
            require((local/origin).read_bytes()==(evidence/archive).read_bytes(),f"Archived evidence differs: {archive}")
        for group in WAVES:
            family="names" if group.startswith("name") else "otp"
            archive=evidence/"natural-callers"/family/Path(group).name/"attempts.jsonl"
            require((local/group/"attempts.jsonl").read_bytes()==archive.read_bytes(),f"Archived wave differs: {group}")
        for group, archive in [(F4_NEW,"voice-probe/voice-calibration-v2-01.zip"),("dob-format-ab-01","dob-format-ab/dob-format-ab-01.zip")]:
            with ZipFile(evidence/"natural-callers"/archive) as data:
                for f in ("plan.jsonl","checks.jsonl","attempts.jsonl"):
                    require((local/group/f).read_bytes()==data.read(f),f"Archived journal differs: {archive}/{f}")
        clean=[r for r in self.local("calibration-v2/audio/calls.jsonl") if r.get("condition")=="clean"]
        require(clean==self.read("docs/evidence/natural-callers/acoustic-calls.jsonl"),"Archived original calls differ")

    def report(self):
        opening,=self.local("natural-acoustic-recheck-window.jsonl")[:1]
        # The archived report holds this record's digest. The public copy withholds it with the account readings.
        archived = json.loads((self.root/"docs/evidence/natural-callers/deepgram-lifetime-opening.json").read_bytes())
        opening_digest = digest(json.dumps(opening, sort_keys=True).encode())
        require(opening["edge"] == "start" and opening["utc"] == CUTOFF and
                opening_digest == archived["opening_object_sha256"], "Unexpected account opening checkpoint")
        self.digests.pop("results/local/natural-acoustic-recheck-window.jsonl")
        boundary = {"opening": opening, "opening_object_sha256": opening_digest}
        for group in DIAGNOSTICS:
            self.diagnostic_directory(group)
        self.mobile()
        with readonly(self.root/"results/.spend.sqlite") as spend:
            self.original_audio(spend)
            # Ledger states and reservation dollars are not actual consumption. Verify ticket coverage only.
            reservations={ticket:batch for ticket,batch in spend.execute(
                "SELECT ticket,batch FROM spend WHERE reserved_dg>0") if batch in self.batches}
            require(reservations=={t:"calibration/"+b for t,b in self.tickets.items()},"Pre-opening DG reservations differ from journals")
            require(not any(b in self.batches for (b,) in spend.execute(
                "SELECT batch FROM spend WHERE reserved_dg>0 AND attempt_count!=1")),"Review a reused ledger ticket")
            unknown=sorted({batch for (batch,) in spend.execute("SELECT DISTINCT batch FROM spend WHERE reserved_dg>0")}
                           - self.batches - {"calibration/"+REPAIRED})
            if unknown:
                self.gaps.append({"undated_other_batches":unknown,"reason":"Ledger lacks creation timestamps. Establish dates before including."})
        preflight,=self.read("docs/evidence/sitting1/g1-start-preflight.json")
        require(preflight["g1_slots_before"]==preflight["g1_slots_after"]==0,"Unexpected historical G1 slots")
        self.archived_copies()
        totals=sum((g for g in self.groups.values()),Counter())
        exact=Decimal(totals["rounded_stt_seconds"])*Decimal("0.0092")/60 + Decimal(totals["submitted_tts_characters"])*Decimal("0.000030")
        drop=Decimal(opening["opening_project_credit_usd"])-Decimal(opening["owner_opening_usd"])
        return {**boundary,"tariff":{"regional_endpoint":REGION,"mono_hz":RATE,"nova3_multilingual_usd_per_minute":"0.0092",
                                     "aura2_usd_per_character":"0.000030","round_stt":"ceil(samples/16000) per connection"},
                "sources":dict(sorted(self.digests.items())),
                "groups":{k:{**g,"list_nusd":list_nusd(g["rounded_stt_seconds"],g["submitted_tts_characters"])}
                          for k,g in self.groups.items()},"total":dict(totals),"diagnostic_request_ids":
                sum(not identity.startswith("ticket:") for _,identity in self.sockets),
                "ledger_ticket_set_sha256":digest(("\n".join(sorted(self.tickets))+"\n").encode()),
                "submission_set_sha256":digest(json.dumps(sorted((channel,id_,n) for (channel,id_),n in self.sockets.items()),
                                                            separators=(",",":")).encode()),
                "nova_usd":str((Decimal(totals["rounded_stt_seconds"])*Decimal("0.0092")/60).quantize(Decimal("0.000000001"))),
                "aura_usd":str((Decimal(totals["submitted_tts_characters"])*Decimal("0.000030")).quantize(Decimal("0.000000001"))),
                "regular_usd":str(exact.quantize(Decimal("0.000000001"))),"displayed_drop_usd":str(drop),
                "excess_usd":str((exact-drop).quantize(Decimal("0.000000001"))),
                "supports_owner_list_tariff_bound":exact>=drop, "openai_only_failed_before_stt":self.non_speech_failures,
                "unclassified_evidence":self.gaps}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,required=True,help="Project checkout containing the original local evidence and ledger")
    args=parser.parse_args()
    sys.stdout.buffer.write((json.dumps(Audit(args.root.resolve()).report(),indent=2,ensure_ascii=True)+"\n").encode("utf-8"))
