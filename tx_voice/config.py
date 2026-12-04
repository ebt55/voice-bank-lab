"""Capability configuration for transactional voice safety pipelines."""

from __future__ import annotations

from dataclasses import dataclass, field
import math


@dataclass(frozen=True)
class WithdrawalHoldConfig:
    """Post-affirmative wait window allowing a caller to retract consent before commit."""

    hold_seconds: float = 1.0
    vad_start_seconds: float = 0.30

    def __post_init__(self) -> None:
        if (
            type(self.hold_seconds) not in (int, float)
            or type(self.vad_start_seconds) not in (int, float)
            or not math.isfinite(self.hold_seconds)
            or not math.isfinite(self.vad_start_seconds)
            or self.hold_seconds < 0
            or self.vad_start_seconds < 0
        ):
            raise ValueError("Withdrawal hold durations must be finite and non-negative")

    @property
    def total_wait_seconds(self) -> float:
        return self.hold_seconds + self.vad_start_seconds


@dataclass(frozen=True)
class TxVoiceConfig:
    """Explicit capability flags replacing version-string checks in voice pipelines."""

    withdrawal_window: bool = True
    withdrawal_hold: WithdrawalHoldConfig = field(default_factory=WithdrawalHoldConfig)
    receiver_interruption: bool = True
    require_mic_ready: bool = True
    code_spoken_readback: bool = True
    readback_number_gate: bool = True
    readback_audit_timeout_seconds: float = 8.0
    local_dob_recovery: bool = True
    fast_final_dispatch: bool = True
    emi_initialism: str = "E.M.I."
    expand_card_endings_on_ordinary_turns: bool = True
    whisper_model: str = "base.en"
    whisper_fallback_model: str = "small.en"

    def __post_init__(self) -> None:
        timeout = self.readback_audit_timeout_seconds
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("readback_audit_timeout_seconds must be a finite positive number")
