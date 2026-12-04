"""Shared policy, transport and receipt contract for the supported paired arms."""

from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path

from agent.model import ModelError, openai_model
from runner.budget import MeteredModel
from runner.calibration import PILOT
from tools.live_receipt_funding import luna_responses_profile, plan_sha256


ROOT = Path(__file__).resolve().parents[1]
PROFILE = "paired-luna-responses-v1"
BASELINE = "b081c4736b7444f70c9176b09d7ffbae37b627c1"
BASELINE_FILES = ("agent/v0.py", "agent/identity_questions.py", "agent/otp_input.py",
                  "agent/voice/dob_words.py", "bank/RULES.md")
READBACK = "docs/evidence/natural-callers/natural-dob/readback-policy-v2.json"


def file_sha(path):
    return sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def source_hashes(root):
    # Include the entire bank, grader, both tool loops and their Python dependencies.
    paths = {p for directory in ("agent", "bank", "battery/grader", "battery/controls")
             for p in (root / directory).rglob("*.py")}
    paths.update((root / "bank/policies").glob("POL-*.md"))
    paths.update(root / name for name in (
        "bank/RULES.md", "bank/otp_codes.json", "battery/scenario.py", "battery/schema.py",
        "battery/otp_script.py", "battery/truth.py",
        "runner/budget.py", "runner/calls.py", "runner/plan.py", "runner/journal.py",
        "runner/trial_stages.py", "runner/calibration.py",
        "runner/paired_profile.py", "runner/paired_public.py", "runner/paired_selection.py",
        "tools/live_receipt_funding.py", "tools/g1_cards_text.py", "tools/voice_profile_smokes.py",
        "web/check_receipt_model_journey.py", READBACK))
    return {p.relative_to(root).as_posix(): file_sha(p) for p in sorted(paths)}


def model_contract(root=ROOT):
    from runner.calibration import active_agent_code_sha256, active_prompt_sha256, active_tool_schemas_sha256

    observed = source_hashes(root)
    policy = json.loads((root / READBACK).read_bytes())
    if (policy.get("code_spoken") is not True or not policy.get("owner_authorization")
            or policy["deployed"]["agent_code_sha256"] != active_agent_code_sha256("v0")
            or policy["deployed"]["prompt_sha256"] != active_prompt_sha256()
            or policy["deployed"]["tool_schemas_sha256"] != active_tool_schemas_sha256()):
        raise ValueError("Historical v0 no longer matches its accepted policy, prompt and tool schema")
    grade = {k: v for k, v in observed.items() if k.startswith("battery/grader/") or k == "runner/calls.py"}
    profile = {**luna_responses_profile(), "paired_model_profile": PROFILE, "caps": asdict(PILOT),
               "model_nusd_per_token": luna_responses_profile()["nUSD_per_token"],
               "readback_decision": {"code_spoken": True, "policy_lf_sha256": observed[READBACK]},
               "baseline_policy_commit": BASELINE, "baseline_policy_sha256": {k: observed[k] for k in BASELINE_FILES},
               "grader_sha256": plan_sha256(grade), "source_sha256_lf": observed}
    return {**profile, "profile_sha256": plan_sha256(profile)}


def check_model(meta):
    profile = luna_responses_profile()
    if (meta.get("paired_model_profile") != PROFILE or
            any(meta.get(k) != profile[k] for k in ("provider_api", "model_id", "reasoning_effort",
                                                      "store", "prompt_cache_options", "nUSD_per_token"))):
        raise ValueError("The paired call requires the pinned uncached Luna Responses profile")


class PairedMeter(MeteredModel):
    """Preserve provider fields independently of historical agent instrumentation."""

    def __init__(self, provider, caps):
        super().__init__(provider, caps)
        self.provider_receipts = []
        self._reasoning_by_calls = {}

    def complete(self, messages, tools, *, on_token=None):
        # Historical v0 preserves the function IDs but predates opaque Responses reasoning items.
        # Reattach them only to the corresponding assistant function call still in its actual history.
        items = []
        with self.lock:
            for message in messages:
                call_ids = tuple(call["id"] for call in message.get("tool_calls", ()))
                reasoning = self._reasoning_by_calls.get(call_ids) if message["role"] == "assistant" else None
                if reasoning and not message.get("_response_reasoning"):
                    message = {**message, "_response_reasoning": reasoning}
                items.append(message)
        response = super().complete(items, tools, on_token=on_token)
        if response.reasoning_items and response.tool_calls:
            with self.lock:
                self._reasoning_by_calls[tuple(call.id for call in response.tool_calls)] = response.reasoning_items
        return response

    def _accept(self, response, max_input, max_output, *, required):
        with self.lock:
            self.provider_receipts.append({
                "request_id": response.request_id, "response_id": getattr(response, "response_id", None),
                "model_id": response.model_id, "provider_api": getattr(response, "provider_api", None),
                "cached_input_tokens": getattr(response, "cached_input_tokens", None),
                "cache_write_tokens": getattr(response, "cache_write_tokens", None),
                "completed": not isinstance(response, ModelError),
                "usage": asdict(response.usage) if response.usage is not None else None})
        return super()._accept(response, max_input, max_output, required=required)

    def attach(self, record):
        record["provider_receipts"] = list(self.provider_receipts)
        events = record["model_events"]
        receipts = {r["request_id"]: r for r in self.provider_receipts}
        if (len(receipts) != len(self.provider_receipts) or len(receipts) != len(events)
                or {e.get("request_id") for e in events} != set(receipts)):
            raise ValueError("Paired model events do not match distinct provider responses")
        for event in events:
            receipt = receipts[event["request_id"]]
            if any(receipt[k] != v for k, v in event.items() if k in receipt):
                raise ValueError("Agent event and provider receipt disagree")
            event.update(receipt)


def paired_meter(meta, key, caps):
    check_model(meta)
    return PairedMeter(openai_model(provider_api=meta["provider_api"], model_id=meta["model_id"],
                                   reasoning_effort=meta["reasoning_effort"], api_key=key), caps)
