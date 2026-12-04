"""Domain adapters wiring tx_voice safety rails to specific conversational backends."""

from .bank_v2 import VERSION, AgentV2

__all__ = ["AgentV2", "VERSION"]
