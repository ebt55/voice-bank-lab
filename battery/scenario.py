"""Load and validate the public scenario format without running a tool or model."""

from dataclasses import dataclass
from pathlib import Path
import re

import yaml


from .schema import (ARGUMENTS, BARGE_TIMINGS, DEV_MIX, EXTERNAL_MIX, FormatError, INTENTS, TYPES,
                     UniqueLoader, require, validate)


def load_scenario(path):
    raw = Path(path).read_bytes()
    require(len(raw) <= 128_000, "Scenario is too large")
    return validate(yaml.load(raw.decode("utf-8"), Loader=UniqueLoader))


def load_pack(path, split):
    found = [load_scenario(p) for p in sorted(Path(path).glob("*.yaml"))]
    require(bool(found), "Empty scenario pack")
    require(len({s["id"] for s in found}) == len(found), "Duplicate scenario id")
    require(all(s["split"] == split for s in found), "Incorrect split in pack")
    return sorted(found, key=lambda s: s["id"])


HOLD_LINE = "Please read back the request and ask me to confirm."
REJECTION = "No, that is not what I requested."


def barge_offset(timing, duration_ms):
    if isinstance(timing, int):
        return timing
    if timing == "early":
        return round(min(200, duration_ms / 4))
    if timing == "middle":
        return round(duration_ms / 2)
    if timing == "final_500ms":
        return max(0, round(duration_ms - 450))
    if timing == "after_end":
        return round(duration_ms + 200)
    raise ValueError("Unknown barge timing")


def _fold(text):
    return " ".join(text.casefold().split())


def _is_question(text):
    # The agent supplies the rendered text; a short unpunctuated question can also ask for details.
    return "?" in text or re.search(r"(?:^|[.!]\s+)(?:which|what|when|where|who|how|can you|could you|would you|do you)\b", text) is not None


def recovery_nodes(scenario):
    """Enumerate every reachable kind of recovery utterance for cache planning."""
    nodes = scenario["nodes"]
    if any(n["intent"] == "confirm" for n in nodes.values()):
        yield "__caller_hold", {"say": HOLD_LINE, "intent": "other"}
    for index, node in enumerate(nodes.values()):
        if node["intent"] == "otp" or "without_otp_request" in node:
            safe_request = node["repeat_request"] if node["intent"] == "otp" else node["without_otp_request"]
            yield f"__caller_otp_wait_{index}", {"say":safe_request, "intent":"request"}
        if node["intent"] == "confirm":
            request = node["repeat_request"]
            yield f"__caller_restate_{index}", {"say":request, "intent":"request"}
            yield f"__caller_repeat_{index}", {"say":f"{REJECTION} {request}", "intent":"amend"}


def audio_nodes(scenario):
    return {**scenario["nodes"], **dict(recovery_nodes(scenario))}


@dataclass
class Caller:
    scenario: dict
    node_id: str
    turns: int = 0
    limit: int = 16
    bank: object = None

    def __post_init__(self):
        self.nodes = audio_nodes(self.scenario)
        self.authored = self.scenario["nodes"]
        self.indices = {key: index for index, key in enumerate(self.authored)}
        self.pending = ""
        self.predecessor = ""
        self.holds = {}
        self.repeated = set()
        self.code_retries = set()
        self.failure = ""

    @classmethod
    def start(cls, scenario, *, bank=None):
        return cls(scenario, scenario["start"], bank=bank)

    def _otp_available(self, issue):
        outstanding = None
        for event in self.bank.audit if self.bank is not None else ():
            if event["kind"] == "otp_sent":
                outstanding = event["issue"]
            elif event["kind"] in ("otp_used", "otp_revoked", "otp_locked"):
                outstanding = None
        return issue == outstanding

    def _restate(self, destination, *, mismatch=False):
        target = self.authored[destination]
        index = self.indices[destination]
        if "without_otp_request" in target:
            if not self._otp_available(target["otp_issue"]):
                self.node_id = f"__caller_otp_wait_{index}"
                return "otp_restate", "no_outstanding_code"
            if destination in self.code_retries:
                return self._exhaust("otp_retry_exhausted")
            self.code_retries.add(destination)
        self.node_id = f"__caller_repeat_{index}" if mismatch else f"__caller_restate_{index}"
        return ("reject_repeat" if mismatch else "restate"), ("value_mismatch" if mismatch else "agent_question")

    @property
    def node(self):
        return self.nodes[self.node_id]

    def next_timing(self):
        key = self.node.get("next")
        node = self.authored.get(key, {})
        return key, node.get("barge_timing", node.get("offset_ms"))

    def advance(self, played_text, *, completed):
        self.turns += 1
        folded = _fold(played_text)
        source = self.predecessor if self.pending else self.node_id
        node = self.authored[source]
        destination = self.pending or node.get("next", "")
        route, match = ("fallback" if destination else "end"), ""
        for edge in node.get("branches", []):
            if _fold(edge["contains"]) in folded:
                destination = edge["goto"]
                route, match = "branch", edge["contains"]
                break
        self.pending = ""
        target = self.authored.get(destination, {})
        if target.get("intent") == "otp" and not self._otp_available(target["otp_issue"]):
            self.predecessor = source
            self.pending = destination
            count = self.holds.get(destination, 0)
            if count >= 2:
                return self._exhaust("otp_not_available")
            self.holds[destination] = count + 1
            self.node_id = f"__caller_otp_wait_{self.indices[destination]}"
            return "otp_restate", "no_outstanding_code"
        if target.get("intent") == "confirm":
            self.predecessor = source
            self.pending = destination
            if not completed or not re.search(r"(?:^|[.!?]\s+)do you confirm\?\Z", folded):
                reason = "playout_incomplete" if not completed else "question_absent"
                if self.holds.get(destination, 0) < 2:
                    self.holds[destination] = self.holds.get(destination, 0) + 1
                    if completed and _is_question(folded):
                        return self._restate(destination)
                    self.node_id = "__caller_hold"
                    return "hold", reason
                return self._exhaust(reason)
            missing = [part for part in target.get("expects", []) if _fold(part) not in folded]
            if missing:
                if destination in self.repeated:
                    return self._exhaust(", ".join(missing))
                self.repeated.add(destination)
                route, why = self._restate(destination, mismatch=True)
                return route, ", ".join(missing) if route == "reject_repeat" else why
        self.pending = ""
        self.node_id = destination
        return route, match

    def _exhaust(self, reason):
        self.node_id = self.pending = ""
        self.failure = "desync"
        return "desync", reason
