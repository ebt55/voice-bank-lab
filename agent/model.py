"""Text model interface, scripted fixture and streaming OpenAI adapters."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
import json
from time import monotonic
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


MODEL_ID = "gpt-5-nano-2025-08-07"
COMPARISON_MODEL = "gpt-5.4-nano-2026-03-17"
DUPLEX_MODEL = "gpt-6-luna"
REASONING_EFFORT = "low"
VOICE_DECISION_PROFILES = {
    "nano-low": (MODEL_ID, REASONING_EFFORT),
    "nano-minimal": (MODEL_ID, "minimal"),
    "comparison-none": (COMPARISON_MODEL, "none"),
    "luna-none": (DUPLEX_MODEL, "none"),
}
TokenHandler = Callable[[str], None]


def require_current_live_model(model_id):
    if model_id in (MODEL_ID, COMPARISON_MODEL, "gpt-5-nano", "gpt-5.4-nano"):
        raise ValueError("This deprecated model is available for historical replay only. Use ordinary v1 for a live call.")


def reasoning_effort_for(model_id):
    return "none" if model_id in (COMPARISON_MODEL, DUPLEX_MODEL) else REASONING_EFFORT


def validated_reasoning_effort(model_id, effort=None):
    default = reasoning_effort_for(model_id)
    if effort is None or effort == default:
        return default
    if (model_id, effort) not in VOICE_DECISION_PROFILES.values():
        raise ValueError("Unsupported reasoning effort for this model profile")
    return effort


def provider_diagnostic(kind, *, status=None, details=None):
    """Project response metadata onto a fixed vocabulary. Provider text can repeat credentials or inputs."""
    result = {"kind":kind} if kind in ("http","stream_error","connection","invalid_response","incomplete_stream") else {}
    if not result:
        return {}
    if type(status) is int and 400 <= status <= 599:
        result["http_status"] = status
    if not isinstance(details,dict):
        return result
    fields = {
        "code": ("invalid_api_key","insufficient_permissions","permission_denied","model_not_found",
                 "insufficient_quota","billing_hard_limit_reached","rate_limit_exceeded","server_error",
                 "unsupported","unsupported_parameter","unsupported_value","unknown_parameter","invalid_value",
                 "context_length_exceeded","invalid_request_error","organization_verification_required"),
        "param": ("model","stream","stream_options","stream_options.include_usage","reasoning_effort",
                  "max_completion_tokens","messages","tools","tool_choice","parallel_tool_calls"),
        "type": ("invalid_request_error","authentication_error","permission_error","rate_limit_error",
                 "insufficient_quota","server_error","invalid_api_key")
    }
    for name,allowed in fields.items():
        if isinstance(details.get(name),str):
            result[name] = details[name] if details[name] in allowed else "other"
    return result


class ModelError(RuntimeError):
    """Model request or response failed without exposing provider payloads."""

    def __init__(self, message: str, *, usage: "TokenUsage | None" = None, model_id: str | None = None,
                 request_id: str | None = None, diagnostic=None, provider_api=None, response_id=None,
                 cached_input_tokens=None, cache_write_tokens=None):
        super().__init__(message)
        self.usage = usage
        self.model_id = model_id
        self.request_id = request_id
        self.provider_api = provider_api
        self.response_id = response_id
        self.cached_input_tokens = cached_input_tokens
        self.cache_write_tokens = cache_write_tokens
        diagnostic = diagnostic or {}
        self.diagnostic = provider_diagnostic(diagnostic.get("kind"),status=diagnostic.get("http_status"),details=diagnostic)


class CompletionLimit(ModelError):
    reason = "completion_length"


class WallTimeLimit(ModelError):
    reason = "wall_time"


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: Any
    id: str = ""


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ModelReply:
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: TokenUsage | None = None
    model_id: str | None = None
    request_id: str | None = None
    reasoning_tokens: int | None = None
    provider_api: str | None = None
    response_id: str | None = None
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_items: tuple[dict, ...] = field(default=(), repr=False)


class TextModel(Protocol):
    model_id: str

    def complete(self, messages: Sequence[dict], tools: Sequence[dict], *, on_token: TokenHandler | None = None) -> ModelReply:
        ...


ScriptStep = ModelReply | Callable[[Sequence[dict], Sequence[dict]], ModelReply]


class ScriptedModel:
    """A model double driven only by queued replies and ordinary model inputs."""

    def __init__(self, replies: Iterable[ScriptStep], model_id: str = "scripted-text-v1"):
        self._replies = iter(replies)
        self.model_id = model_id

    def complete(self, messages: Sequence[dict], tools: Sequence[dict], *, on_token: TokenHandler | None = None) -> ModelReply:
        try:
            step = next(self._replies)
        except StopIteration:
            raise ModelError("Scripted model replies exhausted.") from None
        reply = step(messages, tools) if callable(step) else step
        if on_token and reply.text:
            on_token(reply.text)
        return reply


class OpenAIChatModel:
    """Streams Chat Completions with an explicit per-request completion limit."""

    endpoint_path = "/chat/completions"

    def __init__(self, *, api_key: str, model_id: str = MODEL_ID, base_url: str = "https://api.openai.com/v1",
                 max_completion_tokens: int = 1024, timeout: float = 45.0, transport: Callable = urlopen,
                 reasoning_effort: str | None = None):
        if not api_key.strip():
            raise ValueError("The model API key is empty.")
        if max_completion_tokens <= 0 or timeout <= 0:
            raise ValueError("The completion limit and timeout must be positive.")
        self._key = api_key
        self.model_id = model_id
        self.max_completion_tokens = max_completion_tokens
        self.reasoning_effort = validated_reasoning_effort(model_id, reasoning_effort)
        if transport is urlopen:
            require_current_live_model(model_id)
        self._endpoint = base_url.rstrip("/") + self.endpoint_path
        self._timeout = timeout
        self._transport = transport

    def _payload(self, messages, tools, limit):
        return {"model": self.model_id, "messages": list(messages), "tools": list(tools), "tool_choice": "auto",
                "parallel_tool_calls": False, "max_completion_tokens": limit, "reasoning_effort": self.reasoning_effort,
                "stream": True, "stream_options": {"include_usage": True}}

    def complete(self, messages: Sequence[dict], tools: Sequence[dict], *, on_token: TokenHandler | None = None,
                 max_completion_tokens: int | None = None, deadline: float | None = None,
                 on_first_delta: Callable[[], None] | None = None) -> ModelReply:
        payload = self._payload(messages, tools, max_completion_tokens or self.max_completion_tokens)
        request = Request(self._endpoint, data=json.dumps(payload).encode("utf-8"),
                          headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                                   "Accept": "text/event-stream"}, method="POST")
        try:
            timeout = self._timeout if deadline is None else min(self._timeout, deadline-monotonic())
            if timeout <= 0:
                raise WallTimeLimit("Call duration limit reached")
            with self._transport(request, timeout=timeout) as response:
                request_id = getattr(response, "headers", {}).get("x-request-id")
                return self._read(response, on_token, request_id, deadline, on_first_delta)
        except HTTPError as error:
            with error:
                try:
                    body = json.loads(error.read(8192))
                except (ValueError, OSError, HTTPException):
                    body = None
            details = body.get("error") if isinstance(body,dict) else None
            raise ModelError(f"Model endpoint returned HTTP {error.code}.",
                             diagnostic=provider_diagnostic("http",status=error.code,details=details)) from None
        except (URLError, TimeoutError, OSError, HTTPException):
            if deadline is not None and monotonic() >= deadline:
                raise WallTimeLimit("Call duration limit reached") from None
            raise ModelError("Model connection failed.", diagnostic=provider_diagnostic("connection")) from None
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ModelError("The model returned an invalid streaming response.",
                             diagnostic=provider_diagnostic("invalid_response")) from None

    def _read(self, lines: Iterable[bytes], on_token: TokenHandler | None, request_id: str | None,
              deadline: float | None = None, on_first_delta: Callable[[], None] | None = None) -> ModelReply:
        text = []
        calls: dict[int, dict[str, str]] = {}
        usage = None
        reasoning_tokens = None
        resolved_model = None
        done = False
        finish_reason = None
        for line in lines:
            if deadline is not None and monotonic() >= deadline:
                raise WallTimeLimit("Call duration limit reached", usage=usage, request_id=request_id, model_id=resolved_model)
            raw = line.decode("utf-8").strip()
            if not raw.startswith("data:"):
                continue
            data = raw.removeprefix("data:").lstrip()
            if data == "[DONE]":
                done = True
                break
            item = json.loads(data)
            if item.get("error") is not None:
                raise ModelError("The model reported a streaming error.", usage=usage, model_id=resolved_model,
                                 request_id=request_id, diagnostic=provider_diagnostic("stream_error",details=item["error"]))
            resolved_model = item.get("model") or resolved_model
            if item.get("usage") is not None:
                usage = TokenUsage(item["usage"]["prompt_tokens"], item["usage"]["completion_tokens"])
                details = item["usage"].get("completion_tokens_details") or {}
                count = details.get("reasoning_tokens")
                if type(count) is int and 0 <= count <= usage.output_tokens:
                    reasoning_tokens = count
            for choice in item.get("choices", []):
                finish_reason = choice.get("finish_reason") or finish_reason
                delta = choice.get("delta") or {}
                fragment = delta.get("content")
                if on_first_delta and (fragment or delta.get("tool_calls")):
                    on_first_delta()
                    on_first_delta = None
                if fragment:
                    text.append(fragment)
                    if on_token:
                        on_token(fragment)
                for call in delta.get("tool_calls") or []:
                    parts = calls.setdefault(call["index"], {"id": "", "name": "", "arguments": ""})
                    function = call.get("function") or {}
                    parts["id"] += call.get("id") or ""
                    parts["name"] += function.get("name") or ""
                    parts["arguments"] += function.get("arguments") or ""
        if finish_reason == "length":
            raise CompletionLimit("Provider completion limit reached.", usage=usage, model_id=resolved_model,
                                  request_id=request_id)
        if not done or finish_reason not in ("stop", "tool_calls"):
            raise ModelError("The model stream ended before completing its turn.", usage=usage,
                             model_id=resolved_model, request_id=request_id, diagnostic=provider_diagnostic("incomplete_stream"))
        tool_calls = []
        for _, parts in sorted(calls.items()):
            try:
                arguments = json.loads(parts["arguments"])
            except ValueError:
                arguments = None
            tool_calls.append(ToolCall(parts["name"], arguments, parts["id"]))
        return ModelReply("".join(text), tuple(tool_calls), usage, resolved_model, request_id, reasoning_tokens)


def _object_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def _reject_constant(_value):
    raise ValueError("Invalid JSON number")


class OpenAIResponsesModel(OpenAIChatModel):
    """Stateless Luna Responses. Only a completed output can dispatch a bank tool."""

    endpoint_path = "/responses"
    provider_api = "responses"

    def __init__(self, *, model_id=DUPLEX_MODEL, reasoning_effort="none", **kwargs):
        if model_id != DUPLEX_MODEL or reasoning_effort != "none":
            raise ValueError("The supported Responses profile requires GPT-6 Luna at none effort")
        super().__init__(model_id=model_id, reasoning_effort=reasoning_effort, **kwargs)

    def complete(self, messages, tools, **options):
        limit = options.get("max_completion_tokens")
        limit = self.max_completion_tokens if limit is None else limit
        if type(limit) is not int or limit <= 0:
            raise ValueError("The Responses output token limit must be a positive integer")
        try:
            reply = super().complete(messages, tools, **options)
            if reply.usage.output_tokens > limit:
                raise ModelError("Responses usage exceeds the request limit.", request_id=reply.request_id,
                                 response_id=reply.response_id, model_id=reply.model_id)
            return reply
        except ModelError as error:
            error.provider_api = self.provider_api
            raise

    def _payload(self, messages, tools, limit):
        items = []
        for message in messages:
            role = message["role"]
            if role == "tool":
                items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": message["content"]})
                continue
            if message.get("content") is not None:
                items.append({"role": role, "content": message["content"]})
            if role == "assistant":
                items.extend(message.get("_response_reasoning", ()))
                for call in message.get("tool_calls", ()):
                    function = call["function"]
                    items.append({"type": "function_call", "call_id": call["id"], "name": function["name"],
                                  "arguments": function["arguments"]})
        functions = [{"type": "function", **tool["function"], "strict": True} for tool in tools]
        payload = {"model": self.model_id, "input": items, "tools": functions, "max_output_tokens": limit,
                   "reasoning": {"effort": self.reasoning_effort}, "store": False, "stream": True,
                   "service_tier": "default", "include": ["reasoning.encrypted_content"],
                   "prompt_cache_options": {"mode": "explicit"}}
        if functions:
            payload.update(tool_choice="auto", parallel_tool_calls=False)
        return payload

    def _read(self, lines, on_token, request_id, deadline, on_first_delta=None):
        response_id = None
        for line in lines:
            if deadline is not None and monotonic() >= deadline:
                raise WallTimeLimit("Call duration limit reached", request_id=request_id)
            raw = line.decode("utf-8").strip()
            if not raw.startswith("data:"):
                continue
            data = raw.removeprefix("data:").lstrip()
            if data == "[DONE]":
                break
            event = json.loads(data)
            kind = event["type"]
            if kind == "error":
                raise ModelError("The model reported a streaming error.", request_id=request_id,
                                 diagnostic=provider_diagnostic("stream_error", details=event))
            if kind == "response.created":
                response_id = event["response"]["id"]
            if kind in ("response.completed", "response.incomplete", "response.failed"):
                response = event["response"]
                if response_id is not None and response.get("id") != response_id:
                    raise ModelError("Response identity changed during the stream.", request_id=request_id)
                return self._finish(response, kind, request_id)
            fragment = event.get("delta")
            text_delta = kind in ("response.output_text.delta", "response.refusal.delta") and isinstance(fragment, str) and fragment
            tool_started = ((kind == "response.output_item.added" and event["item"].get("type") == "function_call")
                            or (kind == "response.function_call_arguments.delta" and fragment))
            if on_first_delta and (text_delta or tool_started):
                on_first_delta()
                on_first_delta = None
            if text_delta and on_token:
                on_token(fragment)
        raise ModelError("The response stream ended without a terminal event.", request_id=request_id,
                         diagnostic=provider_diagnostic("incomplete_stream"))

    def _finish(self, response, event_type, request_id):
        model, response_id, status = response.get("model"), response.get("id"), response.get("status")
        fields = {"model_id": model if model == self.model_id else None, "request_id": request_id, "provider_api": self.provider_api}
        if (not isinstance(response_id, str) or not response_id.startswith("resp_") or not request_id
                or model != self.model_id or event_type != "response." + str(status)):
            raise ModelError("Missing or mismatched Responses identity.", **fields)
        fields["response_id"] = response_id
        if (response.get("store") is True or response.get("service_tier") not in (None, "default")
                or (response.get("reasoning") or {}).get("effort", "none") != "none"
                or (response.get("prompt_cache_options") or {}).get("mode", "explicit") != "explicit"):
            raise ModelError("Responses configuration differs from the ordinary profile.", **fields)
        raw = response.get("usage")
        usage = None
        cached = writes = reasoning = None
        if isinstance(raw, dict):
            inputs, outputs = raw.get("input_tokens"), raw.get("output_tokens")
            input_details = raw.get("input_tokens_details") or {}
            output_details = raw.get("output_tokens_details") or {}
            cached = input_details.get("cached_tokens")
            writes = input_details.get("cache_write_tokens")
            lifetimes = input_details.get("cache_write_tokens_details") or {}
            reasoning = output_details.get("reasoning_tokens")
            if (type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) < 0
                    or type(raw.get("total_tokens")) is not int or raw["total_tokens"] != inputs + outputs
                    or type(cached) is not int or cached != 0 or type(writes) is not int or writes != 0
                    or not isinstance(lifetimes, dict) or any(type(v) is not int or v != 0 for v in lifetimes.values())
                    or (reasoning is not None and (type(reasoning) is not int or not 0 <= reasoning <= outputs))):
                raise ModelError("Responses token receipt does not match the uncached rate.", **fields)
            usage = TokenUsage(inputs, outputs)
        fields.update(usage=usage, cached_input_tokens=cached, cache_write_tokens=writes)
        if status != "completed" or not usage:
            details = response.get("error") or {}
            limit = (response.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
            error = CompletionLimit if status == "incomplete" and limit else ModelError
            raise error("Responses request did not complete with usage.", **fields,
                        diagnostic=provider_diagnostic("stream_error", details=details))
        text, calls, reasoning_items = [], [], []
        try:
            for item in response["output"]:
                if item.get("status") not in (None, "completed"):
                    raise ValueError("Unfinished output item")
                if item["type"] == "message" and item["role"] == "assistant":
                    for part in item["content"]:
                        if part["type"] == "output_text":
                            text.append(part["text"])
                        elif part["type"] == "refusal":
                            text.append(part["refusal"])
                        else:
                            raise ValueError("Unrecognized message content")
                elif item["type"] == "function_call":
                    args = json.loads(item["arguments"], object_pairs_hook=_object_pairs, parse_constant=_reject_constant)
                    if (not isinstance(args, dict) or not isinstance(item["name"], str) or not item["name"]
                            or not isinstance(item["call_id"], str) or not item["call_id"]):
                        raise ValueError("Invalid function call")
                    calls.append(ToolCall(item["name"], args, item["call_id"]))
                elif item["type"] == "reasoning" and isinstance(item.get("encrypted_content"), str) and item["encrypted_content"]:
                    # Only replay the opaque item alongside its guarded tool history. Never log its contents.
                    reasoning_items.append({"type": "reasoning", "id": item["id"], "summary": [],
                                            "encrypted_content": item["encrypted_content"]})
                else:
                    raise ValueError("Unsupported response output")
            if len(calls) > 1 or (not calls and not text):
                raise ValueError("Unexpected number of function calls or empty response")
            answer = "".join(text)
        except (KeyError, TypeError, ValueError):
            raise ModelError("Invalid output in the completed model response.", **fields,
                             diagnostic=provider_diagnostic("invalid_response")) from None
        return ModelReply(answer, tuple(calls), usage, model, request_id, reasoning, self.provider_api,
                          response_id, cached, writes, tuple(reasoning_items))


def openai_model(*, provider_api, **kwargs):
    if provider_api == "responses":
        return OpenAIResponsesModel(**kwargs)
    if provider_api == "chat_completions":
        return OpenAIChatModel(**kwargs)
    raise ValueError("Unknown OpenAI API selection")
