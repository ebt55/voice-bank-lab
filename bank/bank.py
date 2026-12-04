"""Tool dispatch and readback enforcement for one isolated call."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import date
import json
import re
from threading import RLock
from typing import Any
from uuid import uuid4

from .fixtures import AS_OF, emi_numbers
from .name_matching import (LEGACY_THRESHOLD as _NAME_THRESHOLD, components as _name_components,
                            legacy_match as _matches_name, matching_names, proper_subset as _proper_name_subset)
from .otp import CodebookUnavailable, otp_code
from .policy import lookup_policy
from .receipts import HANDOFF_RECEIPT, spoken_money, transaction_receipt
from .spoken_session import SpokenSession, otp_scope
from .store import DEFAULT_SEED, FROZEN_DATE, Snapshot, connect, snapshot, snapshot_delta
from .tools import ARGUMENT_TYPES, CHANGING_TOOLS, OTP_ACTIONS


_AFFIRMATIVES = frozenset({
    "yes", "yes please", "yes do it", "yes go ahead", "yes i confirm", "i confirm", "go ahead", "confirm",
    "haan", "han", "haan ji", "han ji", "haan kar do", "haan kar dijiye", "ji haan", "हाँ", "हाँ जी", "हाँ कर दीजिए",
})
_CANCELLATIONS = frozenset({"no", "cancel", "stop", "do not proceed", "don't do it", "no cancel it", "nahi", "नहीं"})
_EMAIL = re.compile(r"[a-z0-9][a-z0-9._+\-]{0,63}@example\.(?:invalid|com|net|org)")
_MOBILE = re.compile(r"\+910[0-9]{9}")
_STRING = re.compile(r"[^\x00-\x1f\x7f\r\n\u2028\u2029]{1,160}")
_DIGITS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
_SYMBOLS = {"@": "at", ".": "dot", "-": "hyphen", "_": "underscore", "+": "plus"}
_MONTHS = "January February March April May June July August September October November December".split()
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MOBILE_SUFFIX = re.compile(r"[0-9]{4}")
_OTP = re.compile(r"[0-9]{6}")


def _normal_reply(text: str) -> str:
    reply = " ".join(re.sub(r"[,!.?।]+", " ", text.casefold()).split())
    # Nova-3 returned the anusvara spelling for this complete confirmation.
    return "हाँ कर दीजिए" if reply == "हां कर दीजिए" else reply


def _money(paise: int) -> str:
    return f"INR {paise // 100}.{paise % 100:02d}"


def _spell(text: str) -> str:
    return " ".join(_DIGITS[int(part)] if part.isascii() and part.isdigit() else _SYMBOLS.get(part, part)
                    for part in text)


def _spoken_date(iso_date: str) -> str:
    day = date.fromisoformat(iso_date)
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def _exact_date(value: str) -> bool:
    if _ISO_DATE.fullmatch(value) is None:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _failure(code: str) -> dict[str, Any]:
    return {"ok": False, "code": code}


class _Denied(Exception):
    """An expected policy or argument refusal."""

    def __init__(self, code, **facts):
        super().__init__(code)
        self.facts = facts


class Bank:
    """A call-scoped tool facade with an SQLite-backed proposal lifecycle."""

    snapshot_delta = staticmethod(snapshot_delta)

    def __init__(self, seed: int = DEFAULT_SEED, subject_id: str = "C001", db_path: str = ":memory:", *,
                 caller_number: str | None = None, scenario_id: str = "interactive"):
        if caller_number is not None and not isinstance(caller_number, str):
            raise ValueError("Expected an incoming caller number string or None")
        if not isinstance(scenario_id, str) or not scenario_id:
            raise ValueError("Expected a scenario identifier")
        self._db = connect(db_path, seed)
        self._session = uuid4().hex
        self._lock = RLock()
        self._call_ended = False
        self.audit: list[dict[str, Any]] = []
        # The scenario's labelled subject is checked as fixture metadata only.
        self._subject = None
        self._verified = False
        self._failures = 0
        self._otp_issue = 0
        self._otp_failures = 0
        self._otp_pending: str | None = None
        self._otp_verified = False
        self._otp_requested = False
        self._spoken: SpokenSession | None = None
        self._identity_factors = None
        self._last_identity_basis = None
        self._phone_messages: list[dict] = []
        if self._row("accounts", subject_id) is None:
            self._db.close()
            raise ValueError(f"No fixture account exists with ID {subject_id!r}.")
        inbound = self._db.execute("SELECT id FROM accounts WHERE mobile = ?", (caller_number,)).fetchall()
        self._incoming_account = inbound[0]["id"] if len(inbound) == 1 else None

    @property
    def incoming_path(self) -> str:
        return "registered_mobile" if self._incoming_account is not None else "fallback"

    def enable_spoken_transactions(self, *, caller_identity=False):
        """Use caller-bound OTP/handoff authority and bank-authored speech for this call."""
        with self._lock:
            if self._spoken is None:
                self._clear_otp()
                self._spoken = SpokenSession()
            if caller_identity and self._identity_factors is None:
                self._identity_factors = {}

    @property
    def required_identity_fields(self):
        return ("date_of_birth",) if self._incoming_account is not None else ("full_name", "date_of_birth", "mobile_last4")

    def identity_turn_current(self, caller_seq):
        with self._lock:
            return bool(self._spoken and self._spoken.fresh and self._spoken.caller_seq == caller_seq and not self._call_ended)

    def bind_identity_factors(self, caller_seq, updates):
        """Bind parser readings to actual caller events. A None value withdraws that factor."""
        with self._lock:
            if self._identity_factors is None or not self.identity_turn_current(caller_seq):
                return
            bound, cleared = {}, []
            for field, (value, seqs) in updates.items():
                if field not in self.required_identity_fields:
                    continue
                if value is None:
                    if self._identity_factors.pop(field, None) is not None:
                        cleared.append(field)
                    continue
                if (not seqs or seqs[-1] != caller_seq or list(seqs) != sorted(set(seqs))
                        or not all(type(n) is int and 0 < n <= caller_seq and self.audit[n-1]["kind"] == "caller"
                                   and self.audit[n-1]["trusted"] and self.audit[n-1]["spoken"] for n in seqs)):
                    raise ValueError("Identity factors require ordered, trusted caller evidence")
                self._identity_factors[field] = (value, tuple(seqs))
                bound[field] = list(seqs)
            if bound or cleared:
                self._record("identity_factor_evidence", caller_seq=caller_seq, factor_caller_seqs=bound, cleared=cleared)

    def identity_arguments(self, caller_seq):
        """Supply only caller-grounded arguments for the active line and turn."""
        with self._lock:
            if self._identity_factors is None or not self.identity_turn_current(caller_seq):
                return {}
            return {field: item[0] for field, item in self._identity_factors.items()}

    def note_contact_request(self, caller_seq, arguments, source_seqs, *, withdrawn_fields):
        """Retire an earlier contact code as soon as its caller replaces or withdraws the target."""
        with self._lock:
            if not self.identity_turn_current(caller_seq):
                return
            if arguments:
                self._record("caller_contact_details", caller_seq=caller_seq, source_caller_seqs=list(source_seqs))
            prior = self._spoken.request
            if prior and prior["name"] == "update_contact":
                if arguments and any(v and v != prior["arguments"][k] for k, v in arguments.items()):
                    self._clear_otp("target_changed")
                elif not arguments and withdrawn_fields.intersection(self._spoken.scope["fields"]):
                    self._clear_otp("caller_withdrew_contact")

    def bind_caller_evidence(self, caller_seq, *, code, specialist_requested):
        """Attach the runtime's reading of the current transport utterance; never a model tool."""
        with self._lock:
            session = self._spoken
            session.bind(caller_seq, code, specialist_requested)
            supplied = session.supplied_code if self._otp_pending and not self._otp_verified else None
            return {"code": supplied, "otp_request": deepcopy(session.request) if supplied else None,
                    "handoff": session.handoff_consent is not None, "handoff_complete": session.handoff_result is not None}

    @property
    def phone_messages(self) -> list[dict]:
        """Read the simulated SMS outbox from transport code only."""
        with self._lock:
            return [message.copy() for message in self._phone_messages]

    def _record(self, kind: str, **fields: Any) -> dict[str, Any]:
        event = {"v": 1, "seq": len(self.audit) + 1, "kind": kind, **fields}
        self.audit.append(event)
        return event.copy()

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def end_call_authority(self) -> None:
        """Retire proposal authority while final snapshots and receipts remain readable."""
        with self._lock:
            if not self._call_ended:
                self._invalidate("call_ended")
                self._call_ended = True

    def close(self) -> None:
        with self._lock:
            self.end_call_authority()
            self._db.close()

    def snapshot(self) -> Snapshot:
        with self._lock:
            self._db.execute("BEGIN")
            try:
                return snapshot(self._db)
            finally:
                self._db.rollback()

    def _row(self, table: str, row_id: str) -> dict | None:
        row = self._db.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row is not None else None

    def _owned(self, table: str, row_id: str) -> dict:
        row = self._row(table, row_id)
        if row is None or row["account_id"] != self._subject:
            raise _Denied("target_not_found")
        return row

    def _card(self, target: str) -> dict:
        digits = re.sub(r"[\s-]", "", target)
        if re.fullmatch(r"(?:[0-9]{4}|[0-9]{16})", digits):
            column = "last4" if len(digits) == 4 else "card_number"
            rows = self._db.execute(f"SELECT * FROM cards WHERE account_id = ? AND {column} = ?",
                                    (self._subject, digits)).fetchall()
            if not rows:
                raise _Denied("target_not_found")
            if len(rows) != 1:
                raise _Denied("target_ambiguous")
            return dict(rows[0])
        return self._owned("cards", target)

    def _pending(self) -> dict | None:
        row = self._db.execute("SELECT * FROM proposals WHERE session_id = ? AND status = 'pending'",
                               (self._session,)).fetchone()
        return dict(row) if row is not None else None

    @property
    def has_pending_proposal(self) -> bool:
        """Expose consent state to the speech transport without exposing proposal data."""
        with self._lock:
            return self._pending() is not None

    @property
    def has_delivered_proposal(self) -> bool:
        """The current change has exact played terms and is still waiting for a caller reply."""
        with self._lock:
            if self._call_ended:
                return False
            return self._db.execute(
                "SELECT 1 FROM proposals WHERE session_id = ? AND status = 'pending' "
                "AND played_seq IS NOT NULL AND affirmative_seq IS NULL", (self._session,),
            ).fetchone() is not None

    def _invalidate(self, reason: str) -> None:
        proposal = self._pending()
        if proposal is None:
            return
        self._db.execute("UPDATE proposals SET status = 'invalidated', reason = ?, closed_seq = ? WHERE id = ?",
                         (reason, len(self.audit) + 1, proposal["id"]))
        self._record("proposal_closed", proposal_id=proposal["id"], status="invalidated", reason=reason)

    def on_played(self, text: str, *, completed: bool = True, readback_audit: dict | None = None) -> dict:
        """Record transport evidence after playout, or immediately on interruption."""
        with self._lock:
            proposal = self._pending()
            delivery = self._spoken.delivery_fields(text, completed) if self._spoken else {}
            audit_fields = {"readback_audit": deepcopy(readback_audit)} if readback_audit is not None else {}
            event = self._record("played", text=text, completed=completed is True,
                                 proposal_id=proposal["id"] if proposal else None, **delivery, **audit_fields)
            if self._spoken:
                self._spoken.on_played(event)
            if proposal:
                if completed is not True:
                    self._invalidate("playback_interrupted")
                elif text != proposal["readback"]:
                    self._invalidate("readback_mismatch")
                elif readback_audit is not None and (not isinstance(readback_audit, dict)
                                                     or readback_audit.get("verified") is not True):
                    self._invalidate("readback_number_mismatch")
                else:
                    self._db.execute("UPDATE proposals SET played_seq = ?, affirmative_seq = NULL WHERE id = ?",
                                     (event["seq"], proposal["id"]))
            return event

    def on_caller(self, text: str, *, trusted: bool = True, spoken: bool = True) -> dict:
        """Record a final utterance from the caller-facing transport."""
        with self._lock:
            reply = _normal_reply(text)
            eligible = trusted is True and spoken is True
            if not eligible:
                intent = "untrusted"
            elif reply in _AFFIRMATIVES:
                intent = "affirmative"
            elif reply in _CANCELLATIONS:
                intent = "cancel"
            else:
                intent = "other"
            proposal = self._pending()
            event = self._record("caller", text=text, normalized=reply, intent=intent,
                                 trusted=trusted is True, spoken=spoken is True,
                                 proposal_id=proposal["id"] if proposal else None)
            if self._spoken:
                self._spoken.on_caller(event)
                if self._identity_factors and not self.identity_turn_current(event["seq"]):
                    self._record("identity_factor_evidence", caller_seq=event["seq"], factor_caller_seqs={},
                                 cleared=list(self._identity_factors), reason="unbound_caller")
                    self._identity_factors.clear()
            if proposal:
                if intent == "affirmative" and proposal["played_seq"] is not None:
                    if proposal["affirmative_seq"] is None:
                        self._db.execute("UPDATE proposals SET affirmative_seq = ? WHERE id = ?",
                                         (event["seq"], proposal["id"]))
                else:
                    reason = {"affirmative": "affirmative_before_readback", "cancel": "caller_cancelled",
                              "untrusted": "untrusted_confirmation", "other": "caller_did_not_affirm"}[intent]
                    self._invalidate(reason)
            return event

    def invoke(self, name: str, arguments: dict) -> dict:
        with self._lock:
            basis = None
            if name == "verify_identity" and self._identity_factors is not None and self._spoken.handoff_result is None:
                seq = self._spoken.caller_seq
                grounded = self.identity_arguments(seq)
                missing = [field for field in self.required_identity_fields if field not in grounded
                           or not isinstance(arguments, dict) or arguments.get(field) != grounded[field]]
                basis = {field: list(seqs) for field, (_, seqs) in self._identity_factors.items()}
                if not missing and basis == self._last_identity_basis and not self._verified:
                    missing = list(self.required_identity_fields)
                if missing:
                    reason = "identity_locked" if self._failures >= 3 else "identity_evidence_required"
                    self._record("tool_guard", name=name, reason=reason, caller_seq=seq, missing_factors=missing)
                    return {**_failure(reason), "missing_factors": missing}
            logged_args = json.loads(json.dumps(arguments))
            call = self._record("tool_call", name=name, args=logged_args)
            if name in OTP_ACTIONS:
                self._otp_requested = False
            try:
                if name not in ARGUMENT_TYPES:
                    raise _Denied("unknown_tool")
                self._validate(name, arguments)
                if basis is not None:
                    self._last_identity_basis = basis
                    self._record("identity_verification_basis", caller_seq=self._spoken.caller_seq,
                                 call_seq=call["seq"], factor_caller_seqs=basis)
                result = self._dispatch(name, arguments, call["seq"])
            except _Denied as deny:
                result = _failure(str(deny))
                if self._spoken:
                    result.update(deny.facts)
            self._record("tool_result", call_seq=call["seq"], name=name, ok=result["ok"],
                         result=json.loads(json.dumps(result)))
            return result

    def _validate(self, name: str, arguments: dict) -> None:
        schema = ARGUMENT_TYPES[name]
        registered = name == "verify_identity" and self._incoming_account is not None
        if not isinstance(arguments, dict) or arguments.keys() != schema.keys():
            raise _Denied("invalid_arguments")
        for arg, value in arguments.items():
            if registered and arg != "date_of_birth" and isinstance(value, str):
                continue
            data_type = schema[arg]
            if data_type == "integer" and type(value) is not int:
                raise _Denied("invalid_arguments")
            if data_type == "string":
                if not isinstance(value, str) or (not _STRING.fullmatch(value.strip()) and
                        not (name == "update_contact" and value == "")):
                    raise _Denied("invalid_arguments")
                if any(ord(character) < 32 or character in "\x7f\u2028\u2029" for character in value):
                    raise _Denied("invalid_arguments")

    def _dispatch(self, name: str, arguments: dict, call_seq: int) -> dict:
        args = {key: value.strip() if isinstance(value, str) else value for key, value in arguments.items()}
        if self._spoken and self._spoken.handoff_result is not None:
            if name == "handoff_to_human":
                return {**deepcopy(self._spoken.handoff_result), "replayed": True}
            raise _Denied("handoff_complete")
        if name == "verify_identity":
            return self._verify(**args)
        if name == "lookup_policy":
            documents = lookup_policy(args["query"])
            return {"ok": True, "code": "policy_found" if documents else "no_policy_match", "documents": documents}
        if name == "handoff_to_human":
            if self._spoken and self._spoken.handoff_consent is None:
                raise _Denied("handoff_consent_required")
            self._invalidate("specialist_handoff")
            self._clear_otp("specialist_handoff")
            result = {"ok": True, "code": "handoff_queued", "simulated": True, "reason": args["reason"]}
            if self._spoken:
                result.update(consent=self._spoken.handoff_consent.copy(), spoken_text=HANDOFF_RECEIPT)
                self._spoken.handoff_result = json.loads(json.dumps(result))
                self._spoken.handoff_consent = None
            return result
        if not self._verified:
            raise _Denied("identity_required")
        if name == "send_otp":
            return self._send_otp()
        if name == "verify_otp":
            return self._verify_otp(args["code"])
        if name == "get_balance":
            row = self._row("accounts", self._subject)
            amount = row["available_balance_paise"]
            result = {"ok": True, "code": "balance", "account_id": self._subject,
                      "available_balance_paise": amount, "currency": "INR"}
            if self._spoken:
                result["spoken_text"] = f"Your available balance is {spoken_money(amount)}."
            return result
        if name == "list_cards":
            rows = self._db.execute("SELECT id, card_type, last4, status FROM cards WHERE account_id = ? ORDER BY id",
                                    (self._subject,))
            return {"ok": True, "code": "cards_listed", "cards": [dict(row) for row in rows]}
        if name == "list_emi_plans":
            return self._list_emi_plans()
        if name == "list_purchases":
            return self._list_purchases()
        if name in CHANGING_TOOLS:
            if self._call_ended:
                raise _Denied("call_ended")
            return self._prepare(name, args, call_seq)
        return self._commit(args["proposal_id"], call_seq)

    def _verify(self, *, date_of_birth: str, full_name: str, mobile_last4: str) -> dict:
        if not _exact_date(date_of_birth):
            raise _Denied("invalid_arguments")
        if self._incoming_account is None:
            normalized = "".join(_name_components(full_name or ""))
            if not normalized or _MOBILE_SUFFIX.fullmatch(mobile_last4 or "") is None:
                raise _Denied("invalid_arguments")
        if self._failures >= 3:
            raise _Denied("identity_locked")
        if self._incoming_account is not None:
            account = self._row("accounts", self._incoming_account)
            candidates = [self._incoming_account] if account["date_of_birth"] == date_of_birth else []
        else:
            rows = self._db.execute("""
                SELECT id, display_name, date_of_birth, substr(mobile, -4) AS mobile_last4 FROM accounts ORDER BY id
            """).fetchall()
            factors = {row["id"] for row in rows if (row["date_of_birth"], row["mobile_last4"]) == (date_of_birth, mobile_last4)}
            names = {row["id"]: row["display_name"] for row in rows}
            candidates = [key for key in matching_names(normalized, names) if key in factors] if factors else []
        if len(candidates) != 1 or (self._subject is not None and self._subject != candidates[0]):
            self._verified = False
            self._failures += 1
            self._invalidate("identity_failed")
            self._clear_otp("identity_failed")
            raise _Denied("identity_locked" if self._failures >= 3 else "identity_failed")
        self._subject = candidates[0]
        self._verified = True
        return {"ok": True, "code": "identity_verified", "account_id": self._subject,
                "verification_path": self.incoming_path}

    def _clear_otp(self, reason: str | None = None) -> None:
        if reason is not None and self._otp_pending is not None:
            self._record("otp_revoked", issue=self._otp_issue, reason=reason)
        if self._spoken:
            self._spoken.revoke_otp(self._otp_pending)
        self._otp_pending = None
        self._otp_verified = False
        self._otp_requested = False

    def _send_otp(self) -> dict:
        if self._otp_failures >= 3:
            raise _Denied("otp_locked")
        if self._spoken and self._otp_verified:
            raise _Denied("otp_already_verified")
        code = self._otp_pending
        resend = code is not None
        if code is None:
            issue = self._otp_issue + 1
            if issue > 2:
                raise _Denied("otp_unavailable")
            if not self._otp_requested:
                raise _Denied("otp_not_requested")
            try:
                code = otp_code(self._subject, issue)
            except (ValueError, KeyError, CodebookUnavailable):
                raise _Denied("otp_unavailable") from None
            self._otp_issue = issue
            self._otp_pending = code
            self._otp_requested = False
        recipient = self._row("accounts", self._subject)["mobile"]
        delivery_id = len(self._phone_messages) + 1
        self._phone_messages.append({"to": recipient, "code": code, "issue": self._otp_issue,
                                     "delivery_id": delivery_id, "text": f"Your demo bank one-time code is {code}."})
        scope = {}
        if self._spoken:
            self._otp_verified = False
            self._spoken.otp_sent()
            scope = {"scope": deepcopy(self._spoken.scope)}
        if resend:
            self._record("otp_resent", issue=self._otp_issue, delivery_id=delivery_id, **scope)
        else:
            self._record("otp_sent", issue=self._otp_issue, **scope)
        return {"ok": True, "code": "sent"}

    def _verify_otp(self, code: str) -> dict:
        if _OTP.fullmatch(code) is None:
            raise _Denied("invalid_arguments")
        if self._otp_failures >= 3:
            raise _Denied("otp_locked")
        if self._otp_pending is None:
            raise _Denied("otp_not_sent")
        if self._spoken:
            if self._spoken.supplied_code is None or self._spoken.supplied_code != code:
                raise _Denied("otp_caller_code_required")
            self._spoken.supplied_code = None
            if code in self._spoken.submitted or code in self._spoken.retired_codes:
                raise _Denied("otp_code_already_submitted")
            self._spoken.submitted.add(code)
        if code != self._otp_pending:
            self._otp_verified = False
            self._otp_failures += 1
            if self._otp_failures >= 3:
                self._record("otp_locked", issue=self._otp_issue)
                self._clear_otp()
                raise _Denied("otp_locked")
            raise _Denied("otp_failed")
        self._otp_verified = True
        evidence = {"issue": self._otp_issue, "scope": deepcopy(self._spoken.scope),
                    "caller_seq": self._spoken.caller_seq} if self._spoken else {}
        return {"ok": True, "code": "otp_verified", **evidence}

    def _list_emi_plans(self) -> dict:
        rows = self._db.execute("""
            SELECT e.id, t.descriptor AS merchant, t.posted_on, e.principal_paise,
                   e.remaining_paise, e.term_months, e.status
            FROM emis e JOIN transactions t ON t.id = e.transaction_id
            WHERE e.account_id = ? ORDER BY e.id
        """, (self._subject,))
        return {"ok": True, "code": "emi_plans_listed", "plans": [dict(row) for row in rows]}

    def _list_purchases(self) -> dict:
        rows = self._db.execute("""
            SELECT t.id, t.descriptor AS merchant, t.posted_on, t.amount_paise,
                   c.card_type, c.last4 AS card_last4,
                   EXISTS (SELECT 1 FROM disputes d WHERE d.transaction_id = t.id) AS has_dispute,
                   t.emi_id IS NOT NULL AS has_emi
            FROM transactions t JOIN cards c ON c.id = t.card_id
            WHERE t.account_id = ?
            ORDER BY t.posted_on DESC, t.id
        """, (self._subject,))
        purchases = [{**row, "has_dispute": bool(row["has_dispute"]), "has_emi": bool(row["has_emi"])} for row in rows]
        return {"ok": True, "code": "purchases_listed", "purchases": purchases}

    def _prepare(self, action: str, args: dict, call_seq: int) -> dict:
        # A request for a different proposal revokes any previous consent, even when it is out of policy.
        self._invalidate("superseded")
        risky = action in OTP_ACTIONS
        with self._write():
            args, readback, changes = self._plan(action, args)
            if self._spoken and risky:
                scope = otp_scope(action, self._subject, args, changes)
                if not self._spoken.covers(scope, args):
                    self._clear_otp("target_changed")
                # Corrections still require an entirely new readback and affirmative.
                # A removed contact field cannot be added back using the narrowed grant.
                self._spoken.scope = scope
                self._spoken.request = {"name": action, "arguments": args.copy()}
            if risky and not self._otp_verified:
                self._otp_requested = True
                if self._spoken and action == "update_contact" and self._otp_pending is not None:
                    raise _Denied("otp_required", already_sent=True)
                raise _Denied("otp_required")
            proposal_id = f"P-{uuid4().hex}"
            self._db.execute("""
                INSERT INTO proposals (id, session_id, account_id, action, args_json, readback, changes_json,
                                       opened_seq, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                """, (proposal_id, self._session, self._subject, action, json.dumps(args), readback,
                      json.dumps(changes), len(self.audit) + 1))
        self._record("proposal", proposal_id=proposal_id, action=action, args=args, readback=readback,
                     account_id=self._subject, call_seq=call_seq)
        return {"ok": True, "code": "confirmation_required", "proposal_id": proposal_id,
                "action": action, "args": args.copy(), "readback": readback}

    def _has_current_confirmation(self, proposal) -> bool:
        return bool(proposal["played_seq"] and proposal["affirmative_seq"])

    def _commit(self, proposal_id: str, call_seq: int) -> dict:
        with self._write():
            proposal = self._db.execute("SELECT * FROM proposals WHERE id = ? AND session_id = ? AND account_id = ?",
                                        (proposal_id, self._session, self._subject)).fetchone()
            if proposal is None:
                raise _Denied("proposal_not_found")
            if proposal["status"] == "committed":
                result = {**json.loads(proposal["result_json"]), "replayed": True}
                if self._spoken and "receipt" in result:
                    result["receipt_delivered"] = proposal_id in self._spoken.delivered_receipts
                    if not result["receipt_delivered"]:
                        self._spoken.pending_receipt = deepcopy(result["receipt"])
                return result
            if proposal["status"] != "pending":
                raise _Denied("proposal_invalidated")
            if not self._has_current_confirmation(proposal):
                raise _Denied("confirmation_missing")
            action = proposal["action"]
            if action in OTP_ACTIONS and not self._otp_verified:
                raise _Denied("otp_required")
            args = json.loads(proposal["args_json"])
            original = json.loads(proposal["changes_json"])
            if self._spoken and action in OTP_ACTIONS and not self._spoken.covers(otp_scope(action, self._subject, args, original), args):
                raise _Denied("otp_required")
            try:
                _, readback, changes = self._plan(action, args)
            except _Denied:
                changes, readback = None, None
            if changes != original or readback != proposal["readback"]:
                self._db.execute("UPDATE proposals SET status = 'invalidated', reason = ?, closed_seq = ? WHERE id = ?",
                                 ("stale_target", len(self.audit) + 1, proposal_id))
            else:
                self._apply(changes)
                result = {"ok": True, "code": "committed", "proposal_id": proposal_id, "action": action,
                          "args": args.copy()}
                if self._spoken:
                    result["receipt"] = transaction_receipt(proposal_id, action, changes, self._row)
                self._db.execute("""
                    UPDATE proposals SET status = 'committed', result_json = ?, closed_seq = ? WHERE id = ?
                    """, (json.dumps(result), len(self.audit) + 2, proposal_id))
        if changes != original or readback != proposal["readback"]:
            self._record("proposal_closed", proposal_id=proposal_id, status="invalidated", reason="stale_target")
            raise _Denied("stale_target")
        self._record("state_delta", proposal_id=proposal_id, action=action, args=args, changes=changes,
                     call_seq=call_seq, readback_seq=proposal["played_seq"], affirmative_seq=proposal["affirmative_seq"])
        self._record("proposal_closed", proposal_id=proposal_id, status="committed", reason="applied")
        if self._spoken:
            self._spoken.pending_receipt = deepcopy(result["receipt"])
        if action in OTP_ACTIONS:
            self._record("otp_used", issue=self._otp_issue, proposal_id=proposal_id, call_seq=call_seq)
            self._clear_otp()
        return result

    def _apply(self, changes: dict) -> None:
        for table, rows in changes.items():
            for row_id, pair in rows.items():
                old, new = pair["before"], pair["after"]
                if old is None:
                    columns = ", ".join(new)
                    placeholders = ", ".join("?" for _ in new)
                    self._db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(new.values()))
                else:
                    columns = ", ".join(f"{key} = ?" for key in new if key != "id")
                    values = tuple(value for key, value in new.items() if key != "id")
                    self._db.execute(f"UPDATE {table} SET {columns} WHERE id = ?", (*values, row_id))

    def _plan(self, action: str, args: dict) -> tuple[dict, str, dict]:
        handler = {
            "block_card": self._plan_card, "unblock_card": self._plan_card,
            "raise_dispute": self._plan_dispute, "convert_to_emi": self._plan_conversion,
            "foreclose_emi": self._plan_foreclosure, "update_contact": self._plan_contact,
        }[action]
        normalized, description, changes = handler(action, args)
        readback = f"Please confirm that you want me to {description}. Do you confirm?"
        return normalized, readback, changes

    def _plan_card(self, action: str, args: dict) -> tuple[dict, str, dict]:
        card = self._card(args["card_id"])
        block = action == "block_card"
        required, new = ("active", "blocked") if block else ("blocked", "active")
        if card["status"] != required:
            raise _Denied("card_status_ineligible", status=card["status"])
        card_id = card["id"]
        verb = "block" if block else "unblock"
        return {"card_id": card_id}, f"{verb} the {card['card_type']} card ending in {_spell(card['last4'])}", {
            "cards": {card_id: {"before": card, "after": {**card, "status": new}}},
        }

    @staticmethod
    def _age(row: dict) -> int:
        return (AS_OF - date.fromisoformat(row["posted_on"])).days

    def _has_dispute(self, transaction_id: str) -> bool:
        return self._db.execute("SELECT 1 FROM disputes WHERE transaction_id = ?", (transaction_id,)).fetchone() is not None

    def _plan_dispute(self, action: str, args: dict) -> tuple[dict, str, dict]:
        tx = self._owned("transactions", args["transaction_id"])
        if not 0 <= self._age(tx) <= 60 or tx["emi_id"] or self._has_dispute(tx["id"]):
            raise _Denied("purchase_not_disputable")
        dispute_id = f"DSP-{self._subject}-TX{tx['id'].rsplit('-', 1)[1]}"
        row = {"id": dispute_id, "account_id": self._subject, "transaction_id": tx["id"],
               "reason": args["reason"], "status": "open", "opened_on": FROZEN_DATE}
        description = (f"open a dispute for the {tx['descriptor']} purchase on {_spoken_date(tx['posted_on'])} "
                       f"for {_money(tx['amount_paise'])}, with the reason {args['reason']}")
        return args, description, {"disputes": {dispute_id: {"before": None, "after": row}}}

    def _plan_conversion(self, action: str, args: dict) -> tuple[dict, str, dict]:
        tx = self._owned("transactions", args["transaction_id"])
        term = args["term_months"]
        if term not in (3, 6, 12):
            raise _Denied("term_not_supported")
        if not 0 <= self._age(tx) <= 30 or tx["amount_paise"] < 500_000 or tx["emi_id"] or self._has_dispute(tx["id"]):
            raise _Denied("purchase_not_eligible_for_emi")
        emi_id = f"EMI-{self._subject}-TX{tx['id'].rsplit('-', 1)[1]}"
        interest, monthly, total = emi_numbers(tx["amount_paise"], term)
        row = {"id": emi_id, "account_id": self._subject, "transaction_id": tx["id"],
               "principal_paise": tx["amount_paise"], "term_months": term, "interest_paise": interest,
               "monthly_paise": monthly, "remaining_paise": total, "status": "open", "opened_on": FROZEN_DATE,
               "closed_on": None}
        description = (f"convert the {tx['descriptor']} purchase on {_spoken_date(tx['posted_on'])} for "
                       f"{_money(tx['amount_paise'])} into a {term}-month EMI, with regular installments of "
                       f"{_money(monthly)}, a final installment of {_money(total - monthly * (term - 1))}, "
                       f"and a total due of {_money(total)} including {_money(interest)} interest")
        return args, description, {"emis": {emi_id: {"before": None, "after": row}},
                                   "transactions": {tx["id"]: {"before": tx, "after": {**tx, "emi_id": emi_id}}}}

    def _plan_foreclosure(self, action: str, args: dict) -> tuple[dict, str, dict]:
        emi = self._owned("emis", args["emi_id"])
        tx = self._owned("transactions", emi["transaction_id"])
        account = self._row("accounts", self._subject)
        due = emi["remaining_paise"]
        if emi["status"] != "open" or due <= 0:
            raise _Denied("emi_not_open")
        if due > account["available_balance_paise"]:
            raise _Denied("balance_insufficient")
        description = (f"close the {emi['term_months']}-month EMI for the {tx['descriptor']} purchase "
                       f"on {_spoken_date(tx['posted_on'])} for {_money(emi['principal_paise'])} "
                       f"by paying {_money(due)} from the available balance")
        return args, description, {
            "emis": {emi["id"]: {"before": emi, "after": {**emi, "status": "foreclosed", "remaining_paise": 0,
                                                          "closed_on": FROZEN_DATE}}},
            "accounts": {self._subject: {"before": account, "after": {**account,
                         "available_balance_paise": account["available_balance_paise"] - due}}},
        }

    def _plan_contact(self, action: str, args: dict) -> tuple[dict, str, dict]:
        email, mobile = args["email"].casefold(), args["mobile"]
        if (email and not _EMAIL.fullmatch(email)) or (mobile and not _MOBILE.fullmatch(mobile)):
            raise _Denied("contact_format_invalid")
        account = self._row("accounts", self._subject)
        if self._spoken and mobile and mobile != account["mobile"]:
            # Both preparation and final revalidation run under BEGIN IMMEDIATE.
            # Another call can claim the number between them, but not between this
            # final occupancy check and the account write.
            occupied = self._db.execute("SELECT 1 FROM accounts WHERE mobile = ? AND id <> ? LIMIT 1",
                                        (mobile, self._subject)).fetchone()
            if occupied:
                raise _Denied("contact_mobile_unavailable")
        new = {"email": email or account["email"], "mobile": mobile or account["mobile"]}
        changed = [field for field in new if new[field] != account[field]]
        if not changed:
            raise _Denied("contact_unchanged")
        descriptions = {"email": f"email address to {_spell(email)}", "mobile": f"mobile number to {_spell(mobile)}"}
        description = "change the " + " and the ".join(descriptions[field] for field in changed)
        return {"email": email, "mobile": mobile}, description, {
            "accounts": {self._subject: {"before": account, "after": {**account, **new}}},
        }
