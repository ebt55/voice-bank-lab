"""Admission for the owner-approved fresh study on the canonical credit-only ledger."""

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from agent.model import ModelError
from battery.audio.cache import NUSD_PER_CHARACTER, SpeechAsset, _json_bytes
from runner import deepgram_billing as billing
from runner.budget import Bound, BudgetExceeded, Caps, Ledger, MeteredAudioFailure, attempt_ticket, ceiling, dollars
from runner.paired_profile import PROFILE, READBACK, file_sha
from runner.paired_qualification import model_amount
from runner.speech_lease import project_lock, provider_lease
from runner.waves import _api_tolerance, _billing_difference, _settle_records, _utc, balance_amount, check_isolation, json_text
from tools.fresh_study_design import PACK_COUNTS, wave_plan
from tools.live_receipt_funding import luna_responses_profile, plan_sha256


ROOT = Path(__file__).resolve().parents[1]
CANONICAL_ROOT = Path.home() / "workspace/voice-agent-battery"
EVIDENCE = ROOT / "docs/evidence/release-qualification"
APPROVAL_SHA256 = "786217f86a57cf2e301e873438636ed3c06141b0a742e5e8907fc4bc2ef72b23"
HEX = re.compile(r"[0-9a-f]{64}\Z")


class _StudyLedger(Ledger):
    @staticmethod
    def _speech_tariff():
        # Keep the same tariff and calculation, while requiring this study's socket checks at settlement.
        return json_text({"tariff": json.loads(Ledger._speech_tariff()), "settlement_policy": "fresh-study-sockets-v1"})


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _hash(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def _approval():
    decision = json.loads((EVIDENCE / "fresh-study-funding-approval.json").read_bytes())
    _require(plan_sha256(decision) == APPROVAL_SHA256, "The fresh-study owner decision differs from its approved version")
    proposal = (EVIDENCE / "common-cap-proposal.json").read_bytes().replace(b"\r\n", b"\n")
    _require(sha256(proposal).hexdigest() == decision["proposal_sha256_lf"], "The approved common cap proposal changed")
    review = json.loads(proposal)["direct_only_cap_review"]
    table = {kind: row["common_reservation_floor"] for kind, row in review.items()}
    _require(table.keys() == PACK_COUNTS.keys() and plan_sha256(table) == decision["cap_table_sha256"],
             "The approved common cap table changed")
    return decision, {kind: Caps(**fields) for kind, fields in table.items()}


def _limits(root, decision):
    path = root / "results/local/limits.json"
    _require(path.is_file() and path.resolve() == path, "The canonical credit-only decision is required")
    try:
        data = json.loads(path.read_bytes())
        _require(isinstance(data, dict) and data.pop("credit_only", None) is True
                 and {"openai_cap", "dg_source_cap"} <= data.keys()
                 and data.keys() <= {"openai_cap", "dg_source_cap", "llm_cap", "dg_cap", "caller_cap"},
                 "The installed credit-only decision is incomplete")
        limits = {key: dollars(value) for key, value in data.items()}
    except (TypeError, ArithmeticError, json.JSONDecodeError):
        raise ValueError("The installed credit-only decision is invalid") from None
    sources, battery = decision["gross_credit_only_nusd"], decision["ordinary_battery_nusd"]
    _require(0 < limits["openai_cap"] <= sources["openai"] and 0 < limits["dg_source_cap"] <= sources["deepgram"]
             and all(amount >= 0 for amount in limits.values()), "The installed limits exceed the owner-approved sources")
    return {**limits, "llm_cap": min(limits.get("llm_cap", battery["llm"]), battery["llm"]),
            "dg_cap": min(limits.get("dg_cap", battery["deepgram"]), battery["deepgram"])}


def open_funding(receipt, *, operator_root=None):
    """Verify a custody receipt and open a read-only handle until a reservation is requested."""
    from fresh_study.custody import CustodyReceipt

    _require(type(receipt) is CustodyReceipt, "A verified fresh-study custody receipt is required")
    receipt.verify()
    decision, caps = _approval()
    _require(receipt.purpose in {"caller_synthesis", "conversations"}
             and receipt.cap_proposal_sha256 == decision["proposal_sha256_lf"]
             and all(_hash(getattr(receipt, f)) for f in ("study_sha256", "seal_sha256", "restart_sha256")),
             "Custody does not bind the approved proposal and restart")
    root = Path(operator_root or CANONICAL_ROOT).resolve()
    _require(root == CANONICAL_ROOT.resolve(), "Fresh-study funding requires the designated installed ledger")
    path = root / "results/.spend.sqlite"
    _require(path.is_file() and path.resolve() == path, "An existing canonical credit-only ledger is required")
    _limits(root, decision)
    gate = _Funding(root, receipt, decision, caps)
    with gate._read() as db:
        gate._checked_binding(db)
    return gate


@dataclass(frozen=True)
class WaveAdmission:
    number: int
    first_slot: int
    count: int


@dataclass(frozen=True)
class CallerGrant:
    ticket: str
    bound: Bound
    key: str


@dataclass(frozen=True)
class CallGrant:
    wave: WaveAdmission
    slot: int
    attempt: int
    ticket: str
    bound: Bound
    ledger_path: Path
    metadata: dict


class _Funding:
    def __init__(self, root, receipt, decision, caps):
        self._root, self._receipt, self._decision, self._caps = root, receipt, decision, caps
        self._path = root / "results/.spend.sqlite"
        self._scope = decision["scope"]
        self._caller_batch = self._scope + "-caller"
        self._assets = {key: (index, chars) for index, (key, chars) in enumerate(receipt.caller_assets)}
        _require(len(self._assets) == receipt.caller_asset_count > 0 and all(
            _hash(key) and type(chars) is int and 0 < chars <= 4096 for key, (_, chars) in self._assets.items()),
            "The validated caller asset plan is incomplete")
        _require(sum(chars for _, chars in self._assets.values()) == receipt.caller_input_characters
                 and decision["caller_tts"]["nusd_per_normalized_character"] == NUSD_PER_CHARACTER,
                 "Caller synthesis units differ from the approved plan")
        self._asset_digest = plan_sha256(receipt.caller_assets)

    def _ledger(self):
        return _StudyLedger(self._path.parent, **_limits(self._root, self._decision))

    def _read(self):
        return closing(sqlite3.connect(self._path.as_uri() + "?mode=ro", uri=True))

    @staticmethod
    def _schema(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS fresh_funding_scope(
                scope TEXT PRIMARY KEY, study TEXT NOT NULL, approval TEXT NOT NULL, assets TEXT NOT NULL,
                synthesis_seal TEXT NOT NULL, final_seal TEXT, final_audio TEXT);
            CREATE TABLE IF NOT EXISTS fresh_funding_wave(
                batch TEXT PRIMARY KEY, window TEXT UNIQUE NOT NULL, seal TEXT NOT NULL,
                settlement TEXT);
            CREATE TABLE IF NOT EXISTS fresh_funding_attempt(
                ticket TEXT PRIMARY KEY, batch TEXT NOT NULL, position INTEGER NOT NULL, attempt INTEGER NOT NULL,
                state TEXT NOT NULL, evidence TEXT, verified INTEGER NOT NULL DEFAULT 0,
                UNIQUE(batch, position, attempt));
            CREATE TABLE IF NOT EXISTS fresh_funding_receipt(
                fingerprint TEXT PRIMARY KEY, ticket TEXT NOT NULL, provider TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS fresh_funding_caller(
                ticket TEXT PRIMARY KEY, asset TEXT NOT NULL, wav TEXT NOT NULL, receipt TEXT NOT NULL);
        """)

    def _checked_binding(self, db):
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fresh_funding_scope'").fetchone()
        row = db.execute("SELECT study,approval,assets,synthesis_seal,final_seal,final_audio FROM fresh_funding_scope WHERE scope=?",
                         (self._scope,)).fetchone() if exists else None
        if row is None:
            _require(self._receipt.purpose == "caller_synthesis" and not db.execute(
                "SELECT 1 FROM spend WHERE batch GLOB ?", (self._scope + "-*",)).fetchone(),
                "Start with the verified synthesis proof and its original funding ledger")
            return None
        _require(row[:3] == (self._receipt.study_sha256, APPROVAL_SHA256, self._asset_digest),
                 "The funding allowance is already bound to a different study")
        if self._receipt.purpose == "caller_synthesis":
            _require(row[3] == self._receipt.seal_sha256, "Resume using the original synthesis restart proof")
        else:
            _require(_hash(self._receipt.audio_sha256), "The measured study requires its final paid-audio proof")
            paid = tuple(db.execute("""SELECT c.asset,c.wav FROM fresh_funding_caller c
                JOIN fresh_funding_attempt a USING(ticket) JOIN spend s USING(ticket)
                WHERE a.batch=? AND a.state='settled' AND s.state='settled' ORDER BY c.asset""", (self._caller_batch,)))
            _require(len(paid) == len(self._assets) and paid == self._receipt.caller_wav_sha256,
                     "The final custody WAVs must match their settled study receipts")
            final = self._receipt.seal_sha256, self._receipt.audio_sha256
            _require(row[4:] in ((None, None), final), "Resume using the original final-audio restart proof")
        return row

    def _bind(self, db):
        row = self._checked_binding(db)
        if row is None:
            db.execute("INSERT INTO fresh_funding_scope VALUES (?,?,?,?,?,NULL,NULL)", (self._scope, self._receipt.study_sha256,
                       APPROVAL_SHA256, self._asset_digest, self._receipt.seal_sha256))
        elif self._receipt.purpose == "conversations" and row[4] is None:
            db.execute("UPDATE fresh_funding_scope SET final_seal=?,final_audio=? WHERE scope=?",
                       (self._receipt.seal_sha256, self._receipt.audio_sha256, self._scope))

    def _reserve(self, ledger, db, batch, entries):
        tickets = [(ticket, bound) for ticket, _, _, bound in entries]
        ledger._reserve(db, batch, tickets)
        for ticket, position, attempt, _ in entries:
            db.execute("INSERT OR IGNORE INTO fresh_funding_attempt(ticket,batch,position,attempt,state) VALUES (?,?,?,?,'reserved')",
                       (ticket, batch, position, attempt))
            _require(db.execute("SELECT batch,position,attempt FROM fresh_funding_attempt WHERE ticket=?", (ticket,)).fetchone()
                     == (batch, position, attempt), "A fresh-study reservation changed on restart")
        self._check_headroom(ledger, db)

    def _check_headroom(self, ledger, db):
        total = db.execute("SELECT coalesce(sum(llm+dg+tts),0) FROM spend WHERE batch GLOB ?", (self._scope + "-*",)).fetchone()[0]
        if total > self._decision["combined_limit_nusd"]:
            raise BudgetExceeded("The fresh-study combined allowance cannot fund the full reservation")
        balances = ledger._balances(db)
        if any(balances[key] is not None and balances[key] < 0 for key in ("openai", "deepgram_source", "llm", "deepgram", "caller_tts")):
            raise BudgetExceeded("Installed credit-only or ordinary battery headroom is insufficient")

    @staticmethod
    def _check_speech_credit(db, batch, available):
        wave = db.execute("SELECT coalesce(sum(reserved_dg),0) FROM spend WHERE batch=?", (batch,)).fetchone()[0]
        other_holds = db.execute("SELECT coalesce(sum(max(reserved_dg,dg)),0) FROM spend WHERE batch<>? AND state<>'settled'",
                                 (batch,)).fetchone()[0]
        if wave + other_holds > available:
            raise BudgetExceeded("The official available speech credit cannot fund the full wave and outstanding holds")

    def _caller_entry(self, key):
        _require(key in self._assets, "Caller synthesis asset is outside the custody proof")
        position, chars = self._assets[key]
        return attempt_ticket(self._caller_batch, position, 1), position, 1, Bound(caller_tts=chars * NUSD_PER_CHARACTER)

    def caller_asset_ticket(self, key):
        return self._caller_entry(key)[0]

    def caller_asset_state(self, key):
        ticket = self.caller_asset_ticket(key)
        with self._read() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fresh_funding_attempt'").fetchone()
            row = db.execute("SELECT state FROM fresh_funding_attempt WHERE ticket=?", (ticket,)).fetchone() if exists else None
        return row[0] if row else "unreserved"

    def reserve_caller_assets(self):
        _require(self._receipt.purpose == "caller_synthesis", "Reserve fresh speech only after the surrogate-audio restart")
        ledger = self._ledger()
        with closing(ledger._db()) as db:
            self._schema(db)
            db.execute("BEGIN IMMEDIATE")
            self._bind(db)
            self._reserve(ledger, db, self._caller_batch, [self._caller_entry(key) for key in self._assets])
            db.commit()
        ledger.export()

    @contextmanager
    def claim_caller_asset(self, key):
        _require(self._receipt.purpose == "caller_synthesis", "Caller synthesis requires its own verified restart")
        ticket, _, _, bound = self._caller_entry(key)
        self._claim(ticket)
        # A missing paid WAV leaves the originally started liability in place.
        yield CallerGrant(ticket, bound, key)

    @staticmethod
    def _caller_provider(ticket, provider):
        request_id, native_ticket = provider.get("request_id"), provider.get("reservation_ticket")
        _require(provider.get("fresh_study_ticket") == ticket and provider.get("returned_model") in (None, "tts-1")
                 and all(isinstance(value, str) and bool(value) for value in (request_id, native_ticket)),
                 "The paid caller provider receipt is unbound")
        fingerprints = {sha256(f"tts/{kind}/{value}".encode()).hexdigest()
                        for kind, value in (("request", request_id), ("reservation", native_ticket))}
        return plan_sha256(provider), fingerprints

    def record_caller_wav(self, grant, wav_sha256, provider_receipt):
        _require(self._receipt.purpose == "caller_synthesis" and type(grant) is CallerGrant and _hash(wav_sha256),
                 "Expected an active caller synthesis grant and valid WAV digest")
        ticket, _, _, bound = self._caller_entry(grant.key)
        _require((ticket, bound) == (grant.ticket, grant.bound), "The caller synthesis grant differs from admission")
        receipt, fingerprints = self._caller_provider(ticket, provider_receipt)
        proof = (grant.key, wav_sha256, receipt)
        with closing(self._ledger()._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._bind(db)
            _require(db.execute("SELECT state FROM fresh_funding_attempt WHERE ticket=?", (ticket,)).fetchone() in
                     (("started",), ("settled",)), "The caller synthesis attempt was never claimed")
            self._register_receipts(db, ticket, "tts", fingerprints)
            db.execute("INSERT OR IGNORE INTO fresh_funding_caller VALUES (?,?,?,?)", (ticket, *proof))
            _require(db.execute("SELECT asset,wav,receipt FROM fresh_funding_caller WHERE ticket=?", (ticket,)).fetchone() == proof,
                     "The recorded paid caller response differs from its original receipt")
            db.commit()

    def _caller_evidence(self, asset):
        _require(type(asset) is SpeechAsset and asset.key in self._assets, "Expected a validated paid caller asset")
        manifest = asset.manifest
        request, provider = manifest.get("request", {}), manifest.get("provider_receipt", {})
        ticket, _, _, bound = self._caller_entry(asset.key)
        wav = sha256(asset.original_wav).hexdigest()
        _require(manifest.get("key") == asset.key and manifest.get("wav_sha256") == wav
                 and request.get("provider") == "openai" and request.get("model") == "tts-1"
                 and len(request.get("input", "")) == self._assets[asset.key][1]
                 and sha256(_json_bytes(request)).hexdigest() == asset.key, "The paid caller receipt differs from its enrolled request")
        receipt, _ = self._caller_provider(ticket, provider)
        return ticket, bound, plan_sha256([wav, receipt]), wav, receipt

    def verify_caller_asset(self, asset):
        ticket, bound, evidence, wav, receipt = self._caller_evidence(asset)
        with self._read() as db:
            _require(self._attempt(db, ticket) is not None, "The caller WAV has no claimed fresh-study reservation")
            row = db.execute("""SELECT a.state,a.evidence,s.state,s.reserved_tts,s.tts
                                FROM fresh_funding_attempt a JOIN spend s USING(ticket) WHERE ticket=?""", (ticket,)).fetchone()
            proof = db.execute("SELECT asset,wav,receipt FROM fresh_funding_caller WHERE ticket=?", (ticket,)).fetchone()
        _require(row in (("started", None, "reserved", bound.caller_tts, bound.caller_tts),
                         ("settled", evidence, "settled", bound.caller_tts, bound.caller_tts))
                 and proof == (asset.key, wav, receipt),
                 "The caller WAV does not match a claimed funded attempt")
        return row[0]

    def settle_caller_asset(self, asset):
        _require(self._receipt.purpose == "caller_synthesis", "Use the original synthesis proof when settling caller assets")
        ticket, bound, evidence, _, _ = self._caller_evidence(asset)
        self.verify_caller_asset(asset)
        ledger = self._ledger()
        with closing(ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._bind(db)
            state, previous = db.execute("SELECT state,evidence FROM fresh_funding_attempt WHERE ticket=?", (ticket,)).fetchone()
            if state == "settled":
                _require(previous == evidence, "A settled caller receipt changed on restart")
                return
            _require(state == "started", "The caller synthesis attempt must be claimed before settlement")
            db.execute("UPDATE spend SET state='settled' WHERE ticket=? AND tts=? AND state='reserved'", (ticket, bound.caller_tts))
            _require(db.execute("SELECT changes()").fetchone() == (1,), "The caller expenditure differs from its reservation")
            db.execute("UPDATE fresh_funding_attempt SET state='settled',evidence=?,verified=1 WHERE ticket=?", (evidence, ticket))
            db.commit()
        ledger.export()

    @staticmethod
    def _register_receipts(db, ticket, provider, fingerprints):
        for fingerprint in fingerprints:
            db.execute("INSERT OR IGNORE INTO fresh_funding_receipt VALUES (?,?,?)", (fingerprint, ticket, provider))
            _require(db.execute("SELECT ticket,provider FROM fresh_funding_receipt WHERE fingerprint=?", (fingerprint,)).fetchone()
                     == (ticket, provider), "A provider receipt is already assigned to a different study attempt")

    def _claim(self, ticket):
        ledger = self._ledger()
        with closing(ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._bind(db)
            self._check_headroom(ledger, db)
            _require(db.execute("SELECT state FROM spend WHERE ticket=?", (ticket,)).fetchone() == ("reserved",),
                     "The attempt has no canonical funding reservation")
            claim = db.execute("UPDATE fresh_funding_attempt SET state='started' WHERE ticket=? AND state='reserved'", (ticket,))
            _require(claim.rowcount == 1, "The funded attempt has already started or reached a terminal disposition")
            db.commit()

    def _wave(self, number):
        _require(self._receipt.purpose == "conversations", "Measured calls require the separate final-audio restart proof")
        waves = _DESIGN_WAVES
        _require(type(number) is int and 1 <= number <= len(waves), "Choose a complete wave from the fixed study design")
        return WaveAdmission(number, 1 + sum(len(row) for row in waves[:number - 1]), len(waves[number - 1]))

    def _batch(self, wave):
        _require(type(wave) is WaveAdmission and wave == self._wave(wave.number), "The measured wave differs from the enrolled design")
        return f"{self._scope}-wave-{wave.number:02d}"

    def _window(self, db, batch):
        row = db.execute("""SELECT w.id,w.state,w.slots,w.opening,w.precision,w.opening_evidence,w.closed_at,f.settlement
                            FROM fresh_funding_wave f JOIN owner_windows w ON w.id=f.window
                            WHERE f.batch=? AND f.seal=? AND w.batch=f.batch AND w.profile=f.seal""",
                         (batch, self._receipt.seal_sha256)).fetchone()
        return row

    def wave_status(self, wave):
        """Read the bound window state without touching provider credentials or observations."""
        batch = self._batch(wave)
        with self._read() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fresh_funding_wave'").fetchone():
                return "unreserved"
            known = db.execute("SELECT 1 FROM fresh_funding_wave WHERE batch=?", (batch,)).fetchone()
            if known is None:
                return "unreserved"
            window = self._window(db, batch)
            booked = {position: (ticket, llm, speech, tts) for position, ticket, llm, speech, tts in db.execute("""
                SELECT a.position,a.ticket,s.reserved_llm,s.reserved_dg,s.reserved_tts
                FROM fresh_funding_attempt a JOIN spend s USING(ticket)
                WHERE a.batch=? AND s.batch=a.batch AND a.attempt=1""", (batch,))}
        slots = self._receipt.wave(wave.first_slot, wave.count)
        _require(window and window[1] in {"open", "ready", "posted", "retained"}
                 and (window[1] != "posted" or window[7])
                 and tuple(map(tuple, json.loads(window[2]))) == tuple((slot.slot - 1, slot.condition) for slot in slots),
                 "The canonical window differs from the bound measured wave")
        expected = {}
        for slot in slots:
            bound = ceiling(True, caps=self._caps[slot.type], model_id=self._decision["model_id"])
            expected[slot.slot] = (attempt_ticket(batch, slot.slot - 1, 1), bound.llm, bound.deepgram, 0)
        _require(booked == expected, "The canonical window lacks its exact whole-wave reservation")
        return window[1]

    def _previous_resolved(self, db, batch):
        window = self._window(db, batch)
        if not window:
            return False
        if window[1] == "posted":
            return bool(window[7])
        if window[1] != "retained":
            return False
        owner = db.execute("SELECT decision FROM owner_resolutions WHERE window_id=?", (window[0],)).fetchone()
        decision = json.loads(owner[0]) if owner else {}
        return (decision.get("window") == window[0] and decision.get("action") == "retain_full_reservations"
                and decision.get("owner_authorized") is True and not db.execute("""SELECT 1 FROM spend WHERE batch=?
                    AND (state<>'reserved' OR llm<>reserved_llm OR dg<>reserved_dg OR tts<>reserved_tts)""", (batch,)).fetchone())

    def _grant(self, wave, slot_number, attempt):
        batch = self._batch(wave)
        _require(type(slot_number) is int and wave.first_slot <= slot_number < wave.first_slot + wave.count
                 and type(attempt) is int and attempt in (1, 2), "Call attempt is outside its fixed measured assignment")
        slot = self._receipt.slots[slot_number - 1]
        _require(slot.slot == slot_number, "The custody slot differs from its assigned ordinal")
        caps = self._caps[slot.type]
        profile = luna_responses_profile()
        _require(profile["model_id"] == self._decision["model_id"], "The Responses model differs from the owner decision")
        fields = ("model_id", "provider_api", "reasoning_effort", "store", "prompt_cache_options", "nUSD_per_token")
        meta = {key: profile[key] for key in fields}
        meta.update(call_id=f"{batch}-{slot_number}", attempt=attempt, caps=asdict(caps), condition=slot.condition,
                    repeat=slot.repeat, agent_version={"v0": "v0", "v2.2": "v2"}[slot.arm], paired_model_profile=PROFILE,
                    cap_table_sha256=self._decision["cap_table_sha256"], fresh_study_sha256=self._receipt.study_sha256,
                    fresh_seal_sha256=self._receipt.seal_sha256, wiring_diagnostic_only=True,
                    readback_decision={"code_spoken": True, "policy_lf_sha256": file_sha(ROOT / READBACK)})
        return CallGrant(wave, slot_number, attempt, attempt_ticket(batch, slot_number - 1, attempt),
                         ceiling(True, caps=caps, model_id=meta["model_id"]), self._path, meta)

    @staticmethod
    def _entry(grant):
        return grant.ticket, grant.slot, grant.attempt, grant.bound

    def reserve_wave(self, number):
        """Atomically prepay the exact next wave before any provider session is opened."""
        wave = self._wave(number)
        batch = self._batch(wave)
        slots = self._receipt.wave(wave.first_slot, wave.count)
        _require(len(slots) == wave.count and all(
            (slot.slot, slot.repeat, slot.pack, slot.scenario, slot.condition, slot.arm) == (index, *position)
            for index, (slot, position) in enumerate(zip(slots, _DESIGN_WAVES[number - 1], strict=True), wave.first_slot)),
            "The custody assignments differ from the counterbalanced study wave")
        grants = [self._grant(wave, slot.slot, 1) for slot in slots]
        ledger = self._ledger()
        with project_lock(ledger, exclusive=True), closing(ledger._db()) as db:
            self._schema(db)
            db.execute("BEGIN IMMEDIATE")
            self._bind(db)
            prior = self._window(db, batch)
            if prior:
                _require(tuple(map(tuple, json.loads(prior[2]))) == tuple((s.slot - 1, s.condition) for s in slots),
                         "The original wave assignments changed on restart")
                _require(all(db.execute("SELECT 1 FROM spend WHERE ticket=? AND batch=?", (grant.ticket, batch)).fetchone()
                             for grant in grants), "The original whole-wave reservation is incomplete")
                return wave
            if number > 1:
                _require(self._previous_resolved(db, self._batch(self._wave(number - 1))),
                         "Resolve the preceding measured wave in the canonical ledger first")
            _require(not db.execute("SELECT 1 FROM owner_windows WHERE state IN ('open','ready')").fetchone(),
                     "Resolve the open project speech window before admitting another wave")
            # All budget checks run before a management observation or any paid call.
            self._reserve(ledger, db, batch, [self._entry(grant) for grant in grants])
            opening = billing.observe_balance(self._root)
            available, precision = balance_amount(opening)
            self._check_speech_credit(db, batch, available)
            window = uuid4().hex
            references = [(slot.slot - 1, slot.condition) for slot in slots]
            db.execute("""INSERT INTO owner_windows(id,batch,profile,lane,opening,precision,slots,state,opening_evidence)
                          VALUES(?,?,?,?,?,?,?,'open',?)""", (window, batch, self._receipt.seal_sha256, "fresh-study",
                           available, precision, json_text(references), json_text(opening)))
            db.execute("INSERT OR IGNORE INTO owner_policy VALUES(?)", (self._receipt.seal_sha256,))
            db.execute("INSERT INTO fresh_funding_wave VALUES (?,?,?,NULL)", (batch, window, self._receipt.seal_sha256))
            db.executemany("INSERT INTO owner_tickets VALUES (?,?)", [(attempt_ticket(batch, slot.slot - 1, n), window)
                           for slot in slots for n in (1, 2)])
            db.commit()
        ledger.export()
        return wave

    def call_status(self, wave, slot, attempt=1):
        grant = self._grant(wave, slot, attempt)
        with self._read() as db:
            row = self._attempt(db, grant.ticket)
        return row[0] if row else "unreserved"

    @staticmethod
    def _attempt(db, ticket):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fresh_funding_attempt'").fetchone():
            return None
        return db.execute("SELECT state,evidence,verified FROM fresh_funding_attempt WHERE ticket=?", (ticket,)).fetchone()

    @contextmanager
    def claim_call(self, wave, slot, attempt=1):
        grant = self._grant(wave, slot, attempt)
        with provider_lease(self._path, grant.ticket):
            self._claim(grant.ticket)
            try:
                yield grant
            except Exception as error:
                if _transient_provider_failure(error):
                    with closing(self._ledger()._db()) as db:
                        db.execute("UPDATE fresh_funding_attempt SET state='infrastructure' WHERE ticket=? AND state='started'",
                                   (grant.ticket,))
                raise

    def reserve_retry(self, wave, slot):
        first, retry = self._grant(wave, slot, 1), self._grant(wave, slot, 2)
        batch = self._batch(wave)
        ledger = self._ledger()
        with project_lock(ledger), closing(ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._bind(db)
            row = self._window(db, batch)
            original = self._attempt(db, first.ticket)
            _require(row and row[1] == "open" and original and original[0] == "infrastructure",
                     "A retry requires a recorded transient provider failure in the active wave")
            check_isolation(db, batch, [(retry.ticket, retry.bound)], row[0])
            self._reserve(ledger, db, batch, [self._entry(retry)])
            self._check_speech_credit(db, batch, row[3])
            db.commit()
        ledger.export()

    def record_saved_call(self, wave, slot, attempt, record):
        """Replay a terminal record from the custodian's private journal without opening a provider."""
        grant = self._grant(wave, slot, attempt)
        if record.get("termination") != "infrastructure":
            self.record_call(grant, record)
            return
        _require(all(record.get(key) == value for key, value in grant.metadata.items())
                 and record.get("grade", {}).get("passed", False) is None,
                 "An infrastructure record differs from its admitted attempt")
        digest = plan_sha256(record)
        with closing(self._ledger()._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = self._attempt(db, grant.ticket)
            if prior and prior[:2] == ("recorded", digest):
                return
            _require(prior and prior[0] == "infrastructure" and prior[1] in (None, digest),
                     "The recorded infrastructure exit lacks its witnessed provider failure")
            db.execute("UPDATE fresh_funding_attempt SET evidence=? WHERE ticket=?", (digest, grant.ticket))
            db.commit()

    def verify_saved_call(self, wave, slot, attempt, record):
        grant = self._grant(wave, slot, attempt)
        with self._read() as db:
            prior = self._attempt(db, grant.ticket)
        return bool(prior and prior[1] == plan_sha256(record) and (prior[0] == "recorded"
                    or prior[0] == "infrastructure" and record.get("termination") == "infrastructure"))

    def record_call(self, grant, record):
        _require(type(grant) is CallGrant and grant == self._grant(grant.wave, grant.slot, grant.attempt),
                 "The terminal call grant differs from its fixed admission")
        slot = self._receipt.slots[grant.slot - 1]
        metadata = grant.metadata
        _require(all(record.get(key) == value for key, value in metadata.items()) and record.get("type") == slot.type
                 and record.get("transport") == "direct_pcm" and record.get("origin") == "synthetic"
                 and record.get("termination") in _TERMINATIONS, "The terminal call record differs from its funded assignment")
        digest = plan_sha256(record)
        with self._read() as db:
            current = self._attempt(db, grant.ticket)
        if current and current[:2] == ("recorded", digest):
            return
        _require(current and current[0] == "started", "Only the originally claimed attempt can record a terminal call")
        model_ids = set()
        paid = model_amount(record, model_ids)
        _require(paid is None or paid == record.get("llm_nusd") and paid <= grant.bound.llm,
                 "The model receipt exceeds or differs from the reservation")
        speech_ids = _speech_ids(record.get("speech_billing", {}))
        ledger = self._ledger()
        if speech_ids and paid is not None:
            ledger.audio_estimate(grant.ticket, {**record, "llm_nusd": paid})
        with closing(ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._bind(db)
            current = self._attempt(db, grant.ticket)
            if current and current[:2] == ("recorded", digest):
                return
            _require(current and current[0] == "started", "An alternative terminal record already exists")
            self._register_receipts(db, grant.ticket, "model", {sha256(("model/" + item).encode()).hexdigest() for item in model_ids})
            self._register_receipts(db, grant.ticket, "deepgram", speech_ids)
            complete = bool(speech_ids and paid is not None and db.execute(
                "SELECT 1 FROM speech_submissions WHERE ticket=? AND llm=? AND tariff=?",
                (grant.ticket, paid, ledger._speech_tariff())).fetchone())
            db.execute("UPDATE fresh_funding_attempt SET state='recorded',evidence=?,verified=? WHERE ticket=?",
                       (digest, complete, grant.ticket))
            db.commit()

    def finish_wave(self, wave):
        """Drain the wave after every admitted slot has a terminal call or observed infrastructure exit."""
        batch = self._batch(wave)
        ledger = self._ledger()
        with project_lock(ledger, exclusive=True), closing(ledger._db()) as db:
            db.execute("BEGIN IMMEDIATE")
            window = self._window(db, batch)
            _require(window, "The measured wave has no canonical reservation")
            if window[1] != "open":
                return
            attempts = db.execute("SELECT position,attempt,state FROM fresh_funding_attempt WHERE batch=? ORDER BY attempt", (batch,))
            states = {position: state for position, _, state in attempts}
            _require(len(states) == wave.count and all(s in ("recorded", "infrastructure") for s in states.values()),
                     "The wave still contains unclaimed or ambiguous admitted attempts")
            db.execute("UPDATE owner_windows SET state='ready',closed_at=? WHERE id=?", (_now(), window[0]))
            db.commit()

    def settle_wave(self, wave):
        """Reconcile the canonical provider window once. Disagreement releases no reservation."""
        batch = self._batch(wave)
        ledger = self._ledger()
        with project_lock(ledger, exclusive=True), closing(ledger._db()) as db:
            window = self._window(db, batch)
            _require(window and window[1] in ("ready", "posted", "retained"), "Drain the fixed wave before settlement")
            wid, state, _, before, precision, opening, ended, settled = window
            if state == "posted":
                _require(settled, "The wave lacks its verified fresh-study settlement")
                return json.loads(settled)
            if state == "retained":
                return {"status": "retained"}
            opening = json.loads(opening)
            try:
                closing_read = billing.observe_balance(self._root)
                after, closing_precision = balance_amount(closing_read)
            except (OSError, ValueError, RuntimeError, ArithmeticError):
                return {"status": "retained", "reason": "closing_credit_unavailable"}
            try:
                usage = billing.observe_usage(self._root, opening["utc"], ended, include_request_meters=True)
            except (OSError, ValueError, RuntimeError):
                usage = {"status": "unavailable"}
            db.execute("BEGIN IMMEDIATE")
            _require(self._window(db, batch) == window, "The wave changed during settlement")
            db.execute("INSERT OR IGNORE INTO owner_readings VALUES (?,?,?)", (wid, json_text(closing_read), json_text(usage)))
            db.execute("UPDATE owner_windows SET closing=?,closing_evidence=?,usage_evidence=? WHERE id=?",
                       (after, json_text(closing_read), json_text(usage), wid))
            verified = self._verified_wave(db, batch, opening, closing_read, usage, ended, precision, closing_precision, before - after)
            if verified is None:
                db.commit()
                return {"status": "retained", "reason": "unverified_provider_settlement"}
            records, regular = verified
            _settle_records(db, records, before - after, regular)
            result = {"status": "posted", "speech_nusd": before - after, "model_nusd": sum(row[5] for row in records)}
            db.execute("UPDATE owner_windows SET state='posted',settled=? WHERE id=?", (before - after, wid))
            db.execute("UPDATE fresh_funding_wave SET settlement=? WHERE batch=?", (json_text(result), batch))
            db.commit()
        ledger.export()
        return result

    @staticmethod
    def _verified_wave(db, batch, opening, closing_read, usage, ended, precision, closing_precision, drop):
        planned = db.execute("""SELECT s.ticket,s.reserved_dg,e.regular,e.seconds,e.characters,e.llm,e.samples,a.verified
                              FROM spend s JOIN fresh_funding_attempt a USING(ticket)
                              LEFT JOIN speech_submissions e ON e.ticket=s.ticket AND e.tariff=?
                              WHERE a.batch=? AND s.batch=a.batch ORDER BY s.ticket""",
                             (_StudyLedger._speech_tariff(), batch)).fetchall()
        if not planned or any(row[-1] != 1 or row[5] is None or not row[6] for row in planned):
            return None
        records = [row[:-1] for row in planned]
        ids = {row[0] for row in db.execute("""SELECT r.fingerprint FROM fresh_funding_receipt r
              JOIN fresh_funding_attempt a USING(ticket) WHERE a.batch=? AND r.provider='deepgram'""", (batch,))}
        official = [item.get("fingerprint") for item in usage.get("request_meters", [])]
        try:
            same_window = (closing_precision == precision and opening["project_fingerprint"] == closing_read["project_fingerprint"]
                           == usage.get("project_fingerprint") and _utc(usage["start_utc"]) == _utc(opening["utc"])
                           and _utc(usage["end_utc"]) == _utc(ended) and _utc(opening["utc"]) < _utc(ended) <= _utc(closing_read["utc"]))
            regular, seconds, chars, maximum = (sum(row[i] for row in records) for i in (2, 3, 4, 1))
            endpoints = usage.get("requests_by_endpoint", {})
            tolerance = _api_tolerance(usage, opening, closing_read)
            if (same_window and usage.get("status") == "complete" and usage.get("provider_cost_usd") is not None
                    and usage.get("requests") == len(ids) == len(official) and ids == set(official)
                    and endpoints.get("listen") == sum(len(json.loads(row[6])) for row in records)
                    and endpoints.get("speak") == len(records) and usage.get("stt_connection_seconds") is not None
                    and usage.get("tts_connection_characters") is not None
                    and (drop > 0 or dollars(usage["provider_cost_usd"]) == 0)
                    and not _billing_difference(usage, drop, regular, tolerance, seconds, chars, maximum, records)):
                return records, regular
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return None
        return None

    def slot_billing(self, slot_number):
        _require(self._receipt.purpose == "conversations" and type(slot_number) is int
                 and 1 <= slot_number <= len(self._receipt.slots), "Expected an enrolled conversation slot")
        result = dict.fromkeys(("openai_settled", "openai_held", "deepgram_settled", "deepgram_held"), 0)
        with self._read() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='fresh_funding_wave'").fetchone():
                return result
            rows = db.execute("""SELECT s.llm,s.dg,s.state,w.state,f.settlement FROM spend s JOIN fresh_funding_attempt a USING(ticket)
                JOIN fresh_funding_wave f ON f.batch=a.batch JOIN owner_windows w ON w.id=f.window
                WHERE a.position=? AND f.seal=?""", (slot_number, self._receipt.seal_sha256))
            for model, speech, state, wave, settlement in rows:
                _require(wave != "posted" or settlement, "The wave lacks its verified fresh-study settlement")
                label = "settled" if state == "settled" and wave == "posted" else "held"
                result[f"openai_{label}"] += model
                result[f"deepgram_{label}"] += speech
        return result


_DESIGN_WAVES = wave_plan()
_TERMINATIONS = {"completed", "desync", "cost_envelope", "agent_timeout", "missing_transcript", "barge_missed", "infrastructure"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _transient_provider_failure(error):
    if isinstance(error, MeteredAudioFailure):
        error = error.__cause__
    if isinstance(error, (ConnectionError, TimeoutError)):
        return True
    if isinstance(error, ModelError):
        detail = error.diagnostic
        return (detail.get("kind") in {"connection", "incomplete_stream"}
                or detail.get("http_status") in {408, 500, 502, 503, 504}
                or detail.get("http_status") == 429 and detail.get("code") == "rate_limit_exceeded")
    return False


def _speech_ids(speech):
    if not isinstance(speech, dict) or speech.get("complete") is not True:
        return set()
    meters = speech.get("request_meters", {})
    stt, tts = meters.get("stt", ()), meters.get("tts", ())
    fingerprints = [item.get("fingerprint") for item in (*stt, *tts)]
    samples = speech.get("samples_per_connection")
    if (not fingerprints or any(not _hash(value) for value in fingerprints) or len(set(fingerprints)) != len(fingerprints)
            or not isinstance(samples, list) or not stt or len(tts) != 1
            or any(type(samples_count) is not int or samples_count < 0 for samples_count in samples)
            or any(type(item.get("samples")) is not int for item in stt)
            or sorted(item["samples"] for item in stt) != sorted(samples)
            or tts[0].get("characters") != speech.get("submitted_tts_characters")):
        return set()
    return set(fingerprints)
