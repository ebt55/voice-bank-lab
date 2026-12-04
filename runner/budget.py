"""Durable project-wide reservations. All monetary values are integer USD billionths."""

from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic

from agent.model import MODEL_ID, COMPARISON_MODEL, DUPLEX_MODEL, CompletionLimit, WallTimeLimit, validated_reasoning_effort


USD = 1_000_000_000
G1_LIFETIME_ATTEMPTS = 12
INPUT_TOKENS = 48_000
OUTPUT_TOKENS = 2_500
AUDIO_SECONDS = 135
AGENT_CHARS = 1_000


class BudgetExceeded(ValueError):
    def __init__(self, message, *, reason="guard"):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Caps:
    input_tokens: int = INPUT_TOKENS
    output_tokens: int = OUTPUT_TOKENS
    audio_seconds: int = AUDIO_SECONDS
    agent_chars: int = AGENT_CHARS
    wall_seconds: int = AUDIO_SECONDS
    request_output: int = 1024

    def __post_init__(self):
        if any(type(v) is not int or v <= 0 for v in asdict(self).values()):
            raise ValueError("Each study cap must be a positive integer")


MODEL_RATES = {MODEL_ID: (50, 400), COMPARISON_MODEL: (200, 1250), DUPLEX_MODEL: (100, 500)}  # nUSD/token
CALIBRATION_CAP = 20 * USD
STANDARD_SPEECH_CAP = 150 * USD
MAX_SPEECH_CAP = 190 * USD
SPEECH_TARIFF = {"stt_model":"nova-3","tts_model":"aura-2-thalia-en","endpoint":"api.in.deepgram.com",
                 "stt_language":"multi","channels":1,"sample_rate":16000,
                 "stt_nusd_per_minute":9_200_000,"tts_nusd_per_character":30_000}
SPEECH_METER = "deepgram-submissions-v2"


def speech_cost_nusd(seconds, characters, *, margin=False):
    """PAYG mono Nova-3 multilingual + Aura-2, upward integer rounding."""
    if any(type(v) is not int or v < 0 for v in (seconds, characters)):
        raise ValueError("Whole rounded speech units required")
    cost = ((seconds * SPEECH_TARIFF["stt_nusd_per_minute"] + 59) // 60
            + characters * SPEECH_TARIFF["tts_nusd_per_character"])
    return (cost * 5 + 3) // 4 if margin else cost


@dataclass(frozen=True)
class Bound:
    llm: int = 0
    deepgram: int = 0
    caller_tts: int = 0

    def __post_init__(self):
        if any(type(v) is not int or v < 0 for v in asdict(self).values()):
            raise ValueError("Invalid monetary bound")


class MeteredAudioFailure(RuntimeError):
    """Preserve speech submissions for a failed attempt while the journal handles its retry."""

    def __init__(self, billing, *, diagnostic=None):
        super().__init__("Audio attempt failed")
        self.billing = billing
        self.diagnostic = diagnostic or {}


def ceiling(audio=False, *, caps=Caps(), model_id=MODEL_ID):
    ri, ro = MODEL_RATES[model_id]
    return Bound(llm=ri * caps.input_tokens + ro * caps.output_tokens,
                 deepgram=speech_cost_nusd(caps.audio_seconds, caps.agent_chars, margin=True) if audio else 0)


def dollars(number):
    return int(Decimal(str(number)) * USD)


def attempt_ticket(run_id, job, attempt):
    return sha256(f"{run_id}/{job}/{attempt}".encode()).hexdigest()


def prepaid_ticket(meta):
    batch, job = meta["call_id"].rsplit("-",1)
    return attempt_ticket(batch, int(job)-1, meta["attempt"])


def require_prepaid(ledger, meta, *, audio, reasoning_effort=None):
    """Verify the exact journal attempt before constructing any live conversation adapters."""
    if ledger is None or not meta.get("call_id") or not meta.get("attempt"):
        raise ValueError("A live conversation requires a prepaid journal attempt")
    if "reasoning_effort" in meta and meta["reasoning_effort"] != validated_reasoning_effort(meta["model_id"], reasoning_effort):
        raise ValueError("Journal reasoning effort does not match the selected model configuration")
    batch = meta["call_id"].rsplit("-",1)[0]
    ticket = prepaid_ticket(meta)
    path = Path(getattr(ledger,"path",ledger)).resolve(strict=True)
    scope = "calibration/" if getattr(ledger,"calibration",False) else ""
    from runner.speech_lease import check_ticket, project_lock
    with (project_lock(path) if audio else nullcontext()), closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        if audio:
            check_ticket(db,ticket)
        row = db.execute("SELECT state,reserved_llm,reserved_dg FROM spend WHERE batch=? AND ticket=?",
                         (scope+batch,ticket)).fetchone()
    bound = ceiling(audio,caps=Caps(**meta.get("caps",{})),model_id=meta["model_id"])
    if row != ("reserved",bound.llm,bound.deepgram):
        raise ValueError("The shared ledger has no matching live reservation")
    return path


def atomic_lines(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", newline="\n", delete=False, dir=path.parent) as tmp:
            name = tmp.name
            for row in rows:
                tmp.write(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(name, path)
    finally:
        if name:
            Path(name).unlink(missing_ok=True)


class Ledger:
    def __init__(self, directory, *, llm_cap=60 * USD, dg_cap=STANDARD_SPEECH_CAP,
                 openai_cap=73_630_000_000, caller_cap=None, calibration=False, dg_source_cap=None):
        self.calibration = calibration
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / ".spend.sqlite"
        self.caps = min(60 * USD, llm_cap), min(MAX_SPEECH_CAP, dg_cap), min(73_630_000_000, openai_cap), caller_cap
        self.dg_source_cap = dg_source_cap
        with closing(self._db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS spend (
                ticket TEXT PRIMARY KEY, batch TEXT NOT NULL, llm INTEGER NOT NULL, dg INTEGER NOT NULL,
                tts INTEGER NOT NULL, state TEXT NOT NULL, reserved_llm INTEGER NOT NULL,
                reserved_dg INTEGER NOT NULL, reserved_tts INTEGER NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in db.execute("PRAGMA table_info(spend)")}
            if "attempt_count" not in columns:
                db.execute("ALTER TABLE spend ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 1")
            db.execute("""CREATE TABLE IF NOT EXISTS speech_submissions
                (ticket TEXT PRIMARY KEY, tariff TEXT NOT NULL, seconds INTEGER NOT NULL, characters INTEGER NOT NULL,
                 regular INTEGER NOT NULL, buffered INTEGER NOT NULL, llm INTEGER, samples TEXT NOT NULL)""")
            if "samples" not in {r[1] for r in db.execute("PRAGMA table_info(speech_submissions)")}:
                db.execute("ALTER TABLE speech_submissions ADD COLUMN samples TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS speech_matches
                (batch TEXT PRIMARY KEY, tariff TEXT NOT NULL, before_nusd INTEGER, after_nusd INTEGER,
                 precision_nusd INTEGER, regular_nusd INTEGER, buffered_nusd INTEGER,
                 usage_seconds INTEGER, usage_characters INTEGER)""")
            db.execute("CREATE TABLE IF NOT EXISTS ledger_version (version INTEGER PRIMARY KEY)")
            db.executescript("""CREATE TABLE IF NOT EXISTS owner_windows (
                id TEXT PRIMARY KEY, batch TEXT NOT NULL, profile TEXT NOT NULL, lane TEXT NOT NULL,
                opening INTEGER NOT NULL, precision INTEGER NOT NULL, slots TEXT NOT NULL, state TEXT NOT NULL,
                closing INTEGER, settled INTEGER, closed_at TEXT, opening_evidence TEXT NOT NULL,
                closing_evidence TEXT, usage_evidence TEXT);
                CREATE TABLE IF NOT EXISTS owner_tickets (ticket TEXT PRIMARY KEY, window_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS owner_readings (window_id TEXT NOT NULL, balance TEXT NOT NULL,
                    usage TEXT NOT NULL, PRIMARY KEY(window_id,balance,usage));
                CREATE TABLE IF NOT EXISTS owner_policy (profile TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS owner_profile_pilots (profile TEXT PRIMARY KEY,batch TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS owner_resolutions (window_id TEXT PRIMARY KEY,decision TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS posted_pilots (batch TEXT PRIMARY KEY, evidence TEXT NOT NULL, result TEXT NOT NULL);""")
            if not db.execute("SELECT 1 FROM ledger_version").fetchone():
                prior = self.directory / "spend.jsonl"
                if prior.exists() and not db.execute("SELECT 1 FROM spend").fetchone():
                    # A new checkout can retain an aggregate liability without access to private call records.
                    for i, line in enumerate(prior.read_text(encoding="utf-8").splitlines()):
                        item = json.loads(line)
                        cost = Bound(item["llm_nusd"], item["deepgram_nusd"], item["caller_tts_nusd"])
                        amounts = (cost.llm, cost.deepgram, cost.caller_tts)
                        reserved = tuple(item.get(f"reserved_{name}_nusd", amount) for name, amount in
                                         zip(("llm", "deepgram", "caller_tts"), amounts, strict=True))
                        db.execute("INSERT INTO spend VALUES (?,?,?,?,?,?,?,?,?,?)",
                                   (f"opening-{i}", item["batch"], *amounts, item.get("state", "carried"),
                                    *reserved, item.get("attempts", 1)))
                db.execute("INSERT INTO ledger_version VALUES (1)")
            if not db.execute("SELECT 1 FROM ledger_version WHERE version=2").fetchone():
                # Older matches could use a single G1 call. Restore their full exposure
                # until the current tariff has passed the calibration audio comparison.
                db.execute("""UPDATE spend SET llm=reserved_llm,dg=reserved_dg,state='reserved'
                              WHERE state='estimated'""")
                db.execute("INSERT INTO ledger_version VALUES (2)")
            db.commit()

    def _db(self):
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def reserve(self, batch, tickets, *, window=None):
        """Reserve an entire plan atomically before launching a worker. Duplicate tickets are idempotent."""
        if not isinstance(batch,str) or not batch or batch.casefold().startswith("calibration/"):
            raise ValueError("Reserve a batch in the ledger's configured scope")
        if self.calibration:
            batch = "calibration/" + batch
        from runner.speech_lease import project_lock
        tickets = list(tickets)
        with (project_lock(self) if any(b.deepgram for _,b in tickets) else nullcontext()), closing(self._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            from runner.waves import check_isolation
            check_isolation(db, batch, tickets, window)
            self._reserve(db, batch, tickets)
            db.commit()
        self.export()

    def _reserve(self, db, batch, tickets):
        """Inside the caller's IMMEDIATE transaction."""
        limits_to_check = set()
        for ticket, bound in tickets:
            args = (bound.llm, bound.deepgram, bound.caller_tts)
            if bound.llm or bound.caller_tts:
                limits_to_check.add("openai")
            if bound.caller_tts:
                limits_to_check.add("caller_tts")
            if bound.deepgram:
                limits_to_check.add("deepgram_source")
            if self.calibration and any(args):
                limits_to_check.add("calibration")
            elif not self.calibration:
                if bound.llm:
                    limits_to_check.add("llm")
                if bound.deepgram:
                    limits_to_check.add("deepgram")
            previous = db.execute("SELECT batch,reserved_llm,reserved_dg,reserved_tts FROM spend WHERE ticket=?",
                                  (ticket,)).fetchone()
            if previous and previous != (batch, *args):
                raise ValueError("Reservation ticket changed on resume")
            if not previous:
                db.execute("INSERT INTO spend VALUES (?,?,?,?,?,'reserved',?,?,?,1)", (ticket, batch, *args, *args))
        remaining = self._balances(db)
        for name in sorted(limits_to_check):
            if remaining[name] is not None and remaining[name] < 0:
                raise BudgetExceeded(f"Worst-case run cost crosses the remaining {name} cap")
        if batch.startswith("g1-voice-"):
            if self._g1_attempts(db) > G1_LIFETIME_ATTEMPTS:
                raise BudgetExceeded(f"The {G1_LIFETIME_ATTEMPTS} G1 interactive attempt slots have been used")

    @staticmethod
    def _g1_attempts(db):
        return db.execute("SELECT coalesce(sum(attempt_count),0) FROM spend WHERE batch LIKE 'g1-voice-%'").fetchone()[0]

    def g1_attempts(self):
        with closing(self._db()) as db:
            return self._g1_attempts(db)

    def balances(self):
        with closing(self._db()) as db:
            return self._balances(db)

    def exposure(self):
        with closing(self._db()) as db:
            return [{"scope":"calibration" if pilot else "battery", "state":state, "llm_nusd":llm,
                     "deepgram_nusd":dg, "caller_tts_nusd":tts} for pilot,state,llm,dg,tts in db.execute("""
                     SELECT batch LIKE 'calibration/%',state,sum(llm),sum(dg),sum(tts)
                     FROM spend GROUP BY batch LIKE 'calibration/%',state""")]

    def _balances(self, db):
        rows = {bool(cal): (llm,dg,tts) for cal,llm,dg,tts in db.execute("""SELECT
            batch LIKE 'calibration/%' AS calibration, sum(llm),sum(dg),sum(tts) FROM spend GROUP BY calibration""")}
        llm,dg,tts = rows.get(False,(0,0,0))
        pilot_llm,pilot_dg,pilot_tts = rows.get(True,(0,0,0))
        lc, dc, oc, tc = self.caps
        return {"llm":lc-llm, "deepgram":dc-dg, "openai":oc-llm-tts-pilot_llm-pilot_tts,
                "deepgram_source":None if self.dg_source_cap is None else self.dg_source_cap-dg-pilot_dg,
                "caller_tts":None if tc is None else tc-tts-pilot_tts,
                "calibration":CALIBRATION_CAP-pilot_llm-pilot_dg-pilot_tts}

    def verified_speech_tariff(self):
        with closing(self._db()) as db:
            evidence = db.execute("""SELECT batch,regular_nusd,buffered_nusd,before_nusd-after_nusd,precision_nusd,
                usage_seconds,usage_characters FROM speech_matches WHERE tariff=? ORDER BY rowid LIMIT 1""",
                (self._speech_tariff(),)).fetchone()
        return dict(zip(("batch","regular_nusd","buffered_nusd","drop_nusd","display_increment_nusd",
                         "usage_seconds","usage_characters"),evidence)) if evidence else None

    def posted_pilot(self,batch):
        with closing(self._db()) as db:
            row=db.execute("SELECT result FROM posted_pilots WHERE batch=?",(batch,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _speech_tariff():
        return json.dumps({"meter": SPEECH_METER, **SPEECH_TARIFF}, sort_keys=True)

    def settle(self, ticket, actual):
        """A missing receipt retains its full reservation. A settled receipt cannot change on retry."""
        if actual is None:
            return
        with closing(self._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT llm,dg,tts,state FROM spend WHERE ticket=?", (ticket,)).fetchone()
            if db.execute("SELECT 1 FROM owner_tickets WHERE ticket=?", (ticket,)).fetchone():
                raise ValueError("A measured speech ticket settles only against its posted wave reading")
            spent = (actual.llm, actual.deepgram, actual.caller_tts)
            if row is None or any(v > limit for v, limit in zip(spent, row[:3], strict=True)):
                raise BudgetExceeded("Receipt exceeds the reserved maximum")
            if row[3] == "settled" and spent != row[:3]:
                raise ValueError("Receipt changed after settlement")
            db.execute("UPDATE spend SET llm=?,dg=?,tts=?,state='settled' WHERE ticket=?", (*spent, ticket))
            db.commit()

    def audio_estimate(self, ticket, record):
        """Keep the full reservation until a console reconciliation unlocks this tariff."""
        units = record.get("speech_billing", {})
        model_cost = record.get("llm_nusd")
        if not isinstance(units,dict) or units.get("complete") is not True or units.get("meter") != SPEECH_METER:
            return
        samples = units.get("samples_per_connection")
        chars = units.get("submitted_tts_characters")
        seconds = units.get("rounded_seconds")
        if (any(type(units.get(k)) is not type(v) or units[k]!=v for k,v in SPEECH_TARIFF.items())
                or not isinstance(samples,list) or not samples or any(type(n) is not int or n<0 for n in samples)
                or type(chars) is not int or chars < 0 or type(seconds) is not int
                or seconds != sum((n+15999)//16000 for n in samples)
                or (model_cost is not None and (type(model_cost) is not int or model_cost < 0))):
            return
        regular = speech_cost_nusd(seconds, chars)
        buffered = (regular * 5 + 3) // 4
        if (type(units.get("regular_nusd")) is not int or regular!=units["regular_nusd"]
                or type(units.get("buffered_nusd")) is not int or buffered!=units["buffered_nusd"]):
            return
        tariff = self._speech_tariff()
        values = (tariff, seconds, chars, regular, buffered, model_cost, json.dumps(samples))
        with closing(self._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            bounds = db.execute("SELECT reserved_llm,reserved_dg FROM spend WHERE ticket=?", (ticket,)).fetchone()
            if not bounds or not bounds[1] or (model_cost is not None and model_cost > bounds[0]) or buffered > bounds[1]:
                raise BudgetExceeded("Speech estimate exceeds reserved bounds")
            prior = db.execute("SELECT tariff,seconds,characters,regular,buffered,llm,samples FROM speech_submissions WHERE ticket=?",
                               (ticket,)).fetchone()
            if prior and prior != values:
                raise ValueError("Speech estimate changed on resume")
            db.execute("INSERT OR IGNORE INTO speech_submissions VALUES (?,?,?,?,?,?,?,?)", (ticket,*values))
            if (not db.execute("SELECT 1 FROM owner_policy").fetchone()
                    and db.execute("SELECT 1 FROM speech_matches WHERE tariff=?", (tariff,)).fetchone()):
                db.execute("UPDATE spend SET llm=COALESCE(?,reserved_llm),dg=?,state='estimated' WHERE ticket=?",
                           (model_cost,buffered,ticket))
            db.commit()

    def reconcile_audio(self, batch, before, after, precision, *, journal, usage_seconds=None, usage_characters=None,
                        defer_small=False):
        """Owner attests no concurrent/unrelated spend and both console readings at this precision."""
        from runner.journal import calibration_audio_tickets

        if before < after or (before == after and not defer_small) or after < 0 or precision < 1 or before % precision or after % precision:
            raise ValueError("Supply two decreasing balances at their displayed precision")
        expected = calibration_audio_tickets(journal, batch)
        tariff = self._speech_tariff()
        with closing(self._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM posted_pilots WHERE batch=?",(batch,)).fetchone():
                raise ValueError("The pilot already has a posted observation; preserve its original accounting")
            rows = db.execute("""SELECT s.ticket,e.regular,e.buffered,e.seconds,e.characters FROM spend s
                LEFT JOIN speech_submissions e ON s.ticket=e.ticket AND e.tariff=?
                WHERE s.batch=? AND s.reserved_dg>0""", (tariff,batch)).fetchall()
            if {row[0] for row in rows} != expected or any(row[1] is None for row in rows):
                raise ValueError("Every calibration audio attempt and retry needs attributable speech units")
            regular,buffered,seconds,chars = (sum(row[i] for row in rows) for i in range(1,5))
            if defer_small and regular < dollars(".25") and seconds and chars:
                return {"batch":batch,"status":"deferred_to_first_measured_wave","regular_nusd":regular,
                        "rounded_seconds":seconds,"submitted_tts_characters":chars,"retained_holds":True}
            if regular < 25 * precision or not seconds or not chars:
                raise ValueError("Calibration requires both speech services and at least 25 display increments of modeled cost")
            if abs(before-after-regular) >= precision:
                raise ValueError("Console drop disagrees with modeled units")
            if (usage_seconds is not None or usage_characters is not None) and (usage_seconds,usage_characters)!=(seconds,chars):
                raise ValueError("Usage page seconds and characters must both match submitted units")
            evidence = (batch, tariff, before, after, precision, regular, buffered, usage_seconds, usage_characters)
            old = db.execute("SELECT * FROM speech_matches WHERE batch=?", (batch,)).fetchone()
            if old and old != evidence:
                raise ValueError("Reconciliation evidence differs from previous record")
            db.execute("INSERT OR IGNORE INTO speech_matches VALUES (?,?,?,?,?,?,?,?,?)", evidence)
            db.execute("""UPDATE spend SET llm=COALESCE(e.llm,spend.reserved_llm),dg=e.buffered,state='estimated'
                          FROM speech_submissions e WHERE spend.ticket=e.ticket AND e.tariff=?
                          AND spend.batch=? AND spend.ticket NOT IN (SELECT ticket FROM owner_tickets)""", (tariff,batch))
            db.commit()
        self.export()
        return {"batch":batch,"complete_attempts":len(rows),"console_drop_nusd":before-after,
                "rounded_seconds":seconds,"submitted_tts_characters":chars,"regular_nusd":regular,"buffered_nusd":buffered}

    def reconcile_posted_pilot(self, batch, opening, closing_read, usage, *, journal, window_start_utc=None, window_end_utc=None):
        from runner.waves import posted_pilot
        return posted_pilot(self,batch,opening,closing_read,usage,journal=journal,
                            window_start_utc=window_start_utc,window_end_utc=window_end_utc)

    def export(self):
        # Serialize snapshot and replace with SQLite's writer lock to avoid reverting a newer export.
        with closing(self._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT batch,state,sum(attempt_count),sum(llm),sum(dg),sum(tts),
                sum(reserved_llm),sum(reserved_dg),sum(reserved_tts)
                FROM spend GROUP BY batch,state ORDER BY batch,state""")
            keys = ("batch", "state", "attempts", "llm_nusd", "deepgram_nusd", "caller_tts_nusd",
                    "reserved_llm_nusd", "reserved_deepgram_nusd", "reserved_caller_tts_nusd")
            atomic_lines(self.directory / "spend.jsonl", (dict(zip(keys, row, strict=True)) for row in rows))
            db.commit()


class MeteredModel:
    """Preflight every remote tool round and stop on missing or drifting provider receipts."""

    def __init__(self, provider, caps=Caps()):
        self.provider = provider
        self.model_id = provider.model_id
        if self.model_id not in MODEL_RATES:
            raise ValueError("No approved token rates for this snapshot")
        self.reasoning_effort = getattr(provider, "reasoning_effort", None)
        self.caps = caps
        self.deadline = monotonic() + caps.wall_seconds
        self.lock = Lock()
        self.pending_input = self.pending_output = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.request_output_max = 0
        self.input_preflight_max = 0
        self.first_delta_ms = []

    def complete(self, messages, tools, *, on_token=None):
        # UTF-8 byte length bounds BPE tokens. Include serialized tools, JSON syntax and
        # a conservative allowance for Chat Completions' hidden message/function framing.
        encoded = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False).encode()
        max_input = len(encoded) + 2048 + 64 * (len(messages) + len(tools))
        with self.lock:
            required = self.input_tokens + self.pending_input + max_input
            self.input_preflight_max = max(self.input_preflight_max, required)
            if required > self.caps.input_tokens:
                raise BudgetExceeded("Per-call input token envelope exhausted", reason="input_tokens")
            remaining = self.caps.output_tokens - self.output_tokens - self.pending_output
            if remaining < 1:
                raise BudgetExceeded("Per-call output token envelope exhausted", reason="output_tokens")
            max_output = min(self.caps.request_output, remaining)
            self.pending_input += max_input
            self.pending_output += max_output
        started = monotonic()
        def first_delta():
            with self.lock:
                self.first_delta_ms.append(round(1000*(monotonic()-started),3))
        try:
            result = self.provider.complete(messages, tools, on_token=on_token, max_completion_tokens=max_output,
                                            deadline=self.deadline, on_first_delta=first_delta)
        except (CompletionLimit, WallTimeLimit) as error:
            self._accept(error, max_input, max_output, required=False)
            raise
        self._accept(result, max_input, max_output, required=True)
        return result

    def _accept(self, result, max_input, max_output, *, required):
        if result.model_id != self.model_id or result.usage is None:
            if not required:
                return  # Missing receipt retains this outstanding request's full liability.
            raise RuntimeError("Missing model identity/receipt or unexpected snapshot")
        ti, to = result.usage.input_tokens, result.usage.output_tokens
        if type(ti) is not int or type(to) is not int or not 0 <= ti <= max_input or not 0 <= to <= max_output:
            raise RuntimeError("Provider receipt outside the request envelope")
        with self.lock:
            self.pending_input -= max_input
            self.pending_output -= max_output
            self.input_tokens += ti
            self.output_tokens += to
            self.request_output_max = max(self.request_output_max, to)

    def measurements(self):
        with self.lock:
            return dict(input_tokens=self.input_tokens, output_tokens=self.output_tokens,
                        request_output=self.request_output_max, input_preflight=self.input_preflight_max,
                        request_first_delta_ms=list(self.first_delta_ms),
                        complete=not (self.pending_input or self.pending_output))

    def receipt(self):
        ri, ro = MODEL_RATES[self.model_id]
        with self.lock:
            if self.pending_input or self.pending_output:
                return None
            return Bound(llm=self.input_tokens * ri + self.output_tokens * ro)
