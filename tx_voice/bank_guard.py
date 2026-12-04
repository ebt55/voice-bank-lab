"""Transactional Bank wrappers enforcing v2.2 read-back audits and canonical consent directly in Bank."""

from __future__ import annotations

from agent.voice.caller_source import VoiceSourceBank
from bank.bank import _failure
from bank.tools import CHANGING_TOOLS
from runner.calls import TracedBank

from .consent import AFFIRMATIVES, CANCELLATIONS, is_polite_ack, normalize_reply

_AUDIT_BLOCKING_TOOLS = frozenset(CHANGING_TOOLS) | frozenset({"commit_action"})


class _TxBankGuardMixin:
    """Mixin adding fail-closed read-back audit gating and unified consent normalization to Bank."""

    def __init__(self, *args, require_readback_audit: bool = True, **kwargs):
        self._require_readback_audit = bool(require_readback_audit)
        super().__init__(*args, **kwargs)

    @property
    def require_readback_audit(self) -> bool:
        return self._require_readback_audit

    def on_played(self, text: str, *, completed: bool = True, readback_audit: dict | None = None) -> dict:
        with self._lock:
            proposal = self._pending()
            event = super().on_played(text, completed=completed, readback_audit=readback_audit)
            if (
                proposal is not None
                and completed is True
                and text == proposal["readback"]
                and self._require_readback_audit
                and readback_audit is None
            ):
                self._invalidate("readback_audit_missing")
            return event

    def on_caller(self, text: str, *, trusted: bool = True, spoken: bool = True) -> dict:
        with self._lock:
            reply = normalize_reply(text)
            has_voice_source = hasattr(self, "_voice_caller")
            if has_voice_source:
                turn, occurrence = self._voice_caller.get()
                source_trusted = (
                    trusted is True
                    and type(turn) is int
                    and turn > 0
                    and type(occurrence) is int
                    and occurrence > 0
                    and occurrence == self._latest_occurrence
                )
            else:
                turn, occurrence = None, None
                source_trusted = trusted is True

            eligible = source_trusted and spoken is True
            if not eligible:
                intent = "untrusted"
            elif reply in AFFIRMATIVES:
                if has_voice_source:
                    valid_occurrence = (
                        occurrence == self._latest_occurrence
                        and occurrence not in self._heard_affirmatives
                        and not (occurrence <= self._occurrence_at_readback and self.has_delivered_proposal)
                    )
                    self._heard_affirmatives.add(occurrence)
                    intent = "affirmative" if valid_occurrence else "untrusted"
                else:
                    intent = "affirmative"
            elif reply in CANCELLATIONS:
                intent = "cancel"
            else:
                intent = "other"

            proposal = self._pending()
            event = self._record(
                "caller",
                text=text,
                normalized=reply,
                intent=intent,
                trusted=source_trusted and (spoken is not True or intent != "untrusted"),
                spoken=spoken is True,
                proposal_id=proposal["id"] if proposal else None,
            )
            if self._spoken:
                self._spoken.on_caller(event)
                if self._identity_factors and not self.identity_turn_current(event["seq"]):
                    self._record(
                        "identity_factor_evidence",
                        caller_seq=event["seq"],
                        factor_caller_seqs={},
                        cleared=list(self._identity_factors),
                        reason="unbound_caller",
                    )
                    self._identity_factors.clear()

            if proposal:
                if intent == "affirmative" and proposal["played_seq"] is not None:
                    if proposal["affirmative_seq"] is None:
                        self._db.execute(
                            "UPDATE proposals SET affirmative_seq = ? WHERE id = ?",
                            (event["seq"], proposal["id"]),
                        )
                elif intent == "other" and proposal["played_seq"] is not None and is_polite_ack(text):
                    # Polite closings/acknowledgements ("Sure, thanks") never self-affirm,
                    # nor do they cancel a pending or held proposal.
                    pass
                else:
                    reason = {
                        "affirmative": "affirmative_before_readback",
                        "cancel": "caller_cancelled",
                        "untrusted": "untrusted_confirmation",
                        "other": "caller_did_not_affirm",
                    }[intent]
                    self._invalidate(reason)
            return event

    def _audit_denial_for_pending(self, name: str, arguments: dict) -> str | None:
        if not self._require_readback_audit or name not in _AUDIT_BLOCKING_TOOLS:
            return None
        proposal = self._pending()
        if proposal is None:
            return None
        if name == "commit_action":
            if not isinstance(arguments, dict) or arguments.get("proposal_id") != proposal["id"]:
                return None
        elif name not in CHANGING_TOOLS:
            return None
        played_seq = proposal.get("played_seq")
        if type(played_seq) is not int or not (1 <= played_seq <= len(self.audit)):
            return None
        audit_payload = self.audit[played_seq - 1].get("readback_audit")
        if audit_payload is None:
            return "readback_audit_missing"
        if not isinstance(audit_payload, dict) or audit_payload.get("verified") is not True:
            return "readback_number_mismatch"
        return None

    def invoke(self, name: str, arguments: dict) -> dict:
        with self._lock:
            audit_denial = self._audit_denial_for_pending(name, arguments)
            if audit_denial is not None:
                self._invalidate(audit_denial)
                if name == "commit_action":
                    return super().invoke(name, arguments)
                return _failure(audit_denial)
            return super().invoke(name, arguments)


class TxBank(_TxBankGuardMixin, TracedBank):
    """Text/general TracedBank requiring a verified read-back audit by default."""


class TxVoiceBank(_TxBankGuardMixin, VoiceSourceBank):
    """VoiceSourceBank requiring a verified Whisper read-back audit before any commit."""


__all__ = ["TxBank", "TxVoiceBank"]
