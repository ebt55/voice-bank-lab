"""WebRTC receiver playout verification and 90 ms barge-in cutoff attestation."""

from __future__ import annotations

from dataclasses import dataclass
import math

from agent.voice.webrtc_media import (
    MAX_TURN_SECONDS,
    OutboundOpus,
    REGION_MS,
    RENDER_RATE,
    RenderReference,
    WINDOW_MS,
    measured_gaps,
    measured_regions,
)


def _finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


@dataclass(frozen=True)
class PlayoutAckVerdict:
    accepted: bool
    reason: str = ""


class RenderAckVerifier:
    """Verify receiver-reported browser WebRTC render metrics against the server's decoded Opus reference."""

    def verify(
        self,
        *,
        turn_id: int,
        proof_id: str,
        render_reference: RenderReference | None,
        message: dict,
        ended: bool,
        receiver_held: bool,
        remaining_wall_seconds: float,
        replay_id: str | None = None,
        check_wall: bool = True,
        receiver_abandoned: bool = False,
    ) -> PlayoutAckVerdict:
        if receiver_held:
            return PlayoutAckVerdict(False, "receiver_held")
        if receiver_abandoned:
            return PlayoutAckVerdict(False, "receiver_abandoned")
        if not ended:
            return PlayoutAckVerdict(False, "stream_not_ended")
        if render_reference is None:
            return PlayoutAckVerdict(False, "missing_render_reference")
        if not isinstance(message, dict):
            return PlayoutAckVerdict(False, "invalid_message")
        if type(message.get("turn_id")) is not int or message.get("turn_id") != turn_id:
            return PlayoutAckVerdict(False, "turn_id_mismatch")
        if message.get("render_attempt_id") != replay_id:
            return PlayoutAckVerdict(False, "render_attempt_mismatch")
        if not isinstance(proof_id, str) or not proof_id or message.get("proof_id") != proof_id:
            return PlayoutAckVerdict(False, "proof_id_mismatch")
        if message.get("complete") is not True:
            return PlayoutAckVerdict(False, "incomplete_playout")
        if not render_reference.matches(message):
            return PlayoutAckVerdict(False, "render_metrics_mismatch")
        if check_wall:
            if not _finite_number(remaining_wall_seconds) or remaining_wall_seconds < 0:
                return PlayoutAckVerdict(False, "invalid_wall_time")
            if remaining_wall_seconds > 0:
                return PlayoutAckVerdict(False, "wall_time_remaining")
        return PlayoutAckVerdict(True, "ok")


@dataclass(frozen=True)
class BargeStopProof:
    """Verify receiver-side barge-in cutoff latency from browser playout_check telemetry."""

    onset_clock_ms: float
    cut_clock_ms: float
    max_cutoff_ms: float = 250.0

    @property
    def cutoff_ms(self) -> float:
        if not (_finite_number(self.onset_clock_ms) and _finite_number(self.cut_clock_ms)):
            return math.nan
        return round(self.cut_clock_ms - self.onset_clock_ms, 3)

    @property
    def passed(self) -> bool:
        if not (
            _finite_number(self.onset_clock_ms)
            and _finite_number(self.cut_clock_ms)
            and _finite_number(self.max_cutoff_ms)
            and self.onset_clock_ms >= 0.0
            and self.cut_clock_ms >= 0.0
            and self.max_cutoff_ms >= 0.0
        ):
            return False
        delta = self.cutoff_ms
        return math.isfinite(delta) and 0.0 <= delta <= self.max_cutoff_ms


__all__ = [
    "BargeStopProof",
    "MAX_TURN_SECONDS",
    "OutboundOpus",
    "PlayoutAckVerdict",
    "REGION_MS",
    "RENDER_RATE",
    "RenderAckVerifier",
    "RenderReference",
    "WINDOW_MS",
    "measured_gaps",
    "measured_regions",
]
