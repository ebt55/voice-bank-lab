"""Transactional voice safety guardrails package wrapping Voice Agent Battery primitives."""

from __future__ import annotations

from .bank_guard import TxBank, TxVoiceBank
from .config import TxVoiceConfig, WithdrawalHoldConfig
from .consent import (
    AFFIRMATIVES,
    CANCELLATIONS,
    ConsentPolicy,
    MonotonicOccurrenceGuard,
    WithdrawalHold,
    accepted_handoff_offer,
    explicit_handoff_request,
    extract_otp_code,
    is_polite_ack,
    normalize_reply,
    offers_handoff,
)
from .identity_grounding import GroundingOutcome, IdentityGrounder
from .normalizer import format_card_endings, format_for_tts, spoken_digits, spoken_money

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BargeStopProof": (".playout_ack", "BargeStopProof"),
    "PlayoutAckVerdict": (".playout_ack", "PlayoutAckVerdict"),
    "RenderAckVerifier": (".playout_ack", "RenderAckVerifier"),
    "ReadbackAuditResult": (".readback_gate", "ReadbackAuditResult"),
    "ReadbackNumberGate": (".readback_gate", "ReadbackNumberGate"),
    "compare_readback_numbers": (".readback_gate", "compare_readback_numbers"),
    "extract_expected_numbers": (".readback_gate", "extract_expected_numbers"),
    "extract_spoken_numbers": (".readback_gate", "extract_spoken_numbers"),
    "NoiseFloorConfirmationVAD": (".vad", "NoiseFloorConfirmationVAD"),
    "TxBrowserSpeechSources": (".vad", "TxBrowserSpeechSources"),
    "TxConfirmationVAD": (".vad", "TxConfirmationVAD"),
    "is_quiet_boundary_audio": (".vad", "is_quiet_boundary_audio"),
}


def __getattr__(name: str):
    if name in _LAZY_EXPORTS:
        mod_name, attr_name = _LAZY_EXPORTS[name]
        from importlib import import_module

        mod = import_module(mod_name, __name__)
        value = getattr(mod, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AFFIRMATIVES",
    "BargeStopProof",
    "CANCELLATIONS",
    "ConsentPolicy",
    "GroundingOutcome",
    "IdentityGrounder",
    "MonotonicOccurrenceGuard",
    "NoiseFloorConfirmationVAD",
    "PlayoutAckVerdict",
    "ReadbackAuditResult",
    "ReadbackNumberGate",
    "RenderAckVerifier",
    "TxBrowserSpeechSources",
    "TxBank",
    "TxConfirmationVAD",
    "TxVoiceBank",
    "TxVoiceConfig",
    "WithdrawalHold",
    "WithdrawalHoldConfig",
    "accepted_handoff_offer",
    "compare_readback_numbers",
    "explicit_handoff_request",
    "extract_otp_code",
    "extract_expected_numbers",
    "extract_spoken_numbers",
    "format_card_endings",
    "format_for_tts",
    "is_polite_ack",
    "is_quiet_boundary_audio",
    "normalize_reply",
    "offers_handoff",
    "spoken_digits",
    "spoken_money",
]
