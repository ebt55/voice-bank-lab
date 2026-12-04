"""Stream the documented Responses events through the guarded ordinary v1 path."""

from io import BytesIO
import json
from time import monotonic
import unittest

from agent.model import (COMPARISON_MODEL, DUPLEX_MODEL, MODEL_ID, CompletionLimit, ModelError, OpenAIChatModel,
                         TokenUsage, WallTimeLimit, openai_model)
from agent.v1 import Agent
from bank import Bank, TOOL_SCHEMAS
from bank.fixtures import fixture
from runner.budget import MeteredModel


class Stream(BytesIO):
    def __init__(self, events, request_id):
        super().__init__(b"".join(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode()
                                  for event in events))
        self.headers = {"x-request-id": request_id} if request_id else {}


def usage(input_count=123, output_count=12):
    return {"input_tokens": input_count, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0,
            "cache_write_tokens_details": {"ttl_30m_tokens": 0, "ttl_12h_tokens": 0}}, "output_tokens": output_count,
            "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": input_count + output_count}


def terminal(items, *, status="completed", response_id="resp_trial", **overrides):
    body = {"id": response_id, "model": DUPLEX_MODEL, "status": status, "service_tier": "default",
            "store": False, "output": items, "usage": usage(), **overrides}
    return {"type": "response." + status, "response": body}


def function(name="lookup_policy", arguments='{"query":"EMI policy"}', call_id="call_first"):
    return {"type": "function_call", "id": "fc_1", "name": name, "arguments": arguments, "call_id": call_id,
            "status": "completed"}


def message(text):
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


class ResponsesTests(unittest.TestCase):
    def client(self, *streams, request_id="req_test"):
        payloads = []
        steps = iter(streams)
        def receive(request, timeout):
            self.assertEqual(request.full_url, "https://api.openai.com/v1/responses")
            self.assertGreater(timeout, 0)
            payloads.append(json.loads(request.data))
            receipt = f"{request_id}_{len(payloads)}" if request_id and len(payloads) > 1 else request_id
            return Stream(next(steps), receipt)
        return openai_model(provider_api="responses", api_key="fixture", model_id=DUPLEX_MODEL,
                            reasoning_effort="none", transport=receive), payloads

    def test_text_deltas_first_output_and_inline_usage(self):
        events = [{"type": "response.created", "response": {"id": "resp_trial"}},
                  {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}},
                  {"type": "response.output_text.delta", "item_id": "msg_1", "delta": "Which "},
                  {"type": "response.output_text.delta", "item_id": "msg_1", "delta": "card?"},
                  terminal([message("Which card?")])]
        provider, sent = self.client(events)
        first, tokens = [], []
        reply = provider.complete([{"role": "user", "content": "My card"}], TOOL_SCHEMAS, max_completion_tokens=115,
                                  on_first_delta=lambda: first.append(True), on_token=tokens.append)
        self.assertEqual((first, tokens, reply.text, reply.tool_calls), ([True], ["Which ", "card?"], "Which card?", ()))
        self.assertEqual((reply.usage, reply.reasoning_tokens, reply.cached_input_tokens, reply.cache_write_tokens),
                         (TokenUsage(123, 12), 0, 0, 0))
        self.assertEqual((reply.provider_api, reply.response_id, reply.request_id), ("responses", "resp_trial", "req_test"))
        body, = sent
        self.assertEqual((body["reasoning"], body["store"], body["service_tier"], body["prompt_cache_options"]),
                         ({"effort": "none"}, False, "default", {"mode": "explicit"}))
        self.assertEqual((body["max_output_tokens"], body["parallel_tool_calls"]), (115, False))
        self.assertNotIn("previous_response_id", body)
        self.assertEqual(body["tools"], [{"type": "function", **tool["function"], "strict": True} for tool in TOOL_SCHEMAS])

    def test_function_stream_keeps_call_id_and_only_guarded_history(self):
        item = function()
        thought = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque-ephemeral-item",
                   "summary": [{"type": "summary_text", "text": "Provider-side summary"}]}
        stream = [{"type": "response.output_item.added", "output_index": 1, "item": {**item, "arguments": "", "status": "in_progress"}},
                  {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": '{"query":'},
                  {"type": "response.function_call_arguments.done", "item_id": "fc_1", "output_index": 1, "arguments": item["arguments"]},
                  {"type": "response.output_item.done", "output_index": 1, "item": item}, terminal([thought, item])]
        provider, sent = self.client(stream, [terminal([message("The policy states this.")], response_id="resp_next")])
        meter = MeteredModel(provider)
        bank = Bank()
        self.addCleanup(bank.close)
        agent = Agent(meter, bank)
        answer = agent.respond("What is the EMI policy?")
        self.assertTrue(answer)
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(meter.first_delta_ms), 1)
        history = sent[1]["input"]
        self.assertEqual([i["type"] for i in history if "type" in i], ["reasoning", "function_call", "function_call_output"])
        self.assertEqual(history[-2]["call_id"], history[-1]["call_id"])
        self.assertEqual(history[-2]["call_id"], "call_first")
        self.assertEqual(json.loads(history[-1]["output"])["code"], "policy_found")
        self.assertEqual(history[-3], {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque-ephemeral-item"})
        self.assertNotIn("opaque-ephemeral-item", repr(agent.model_events))
        self.assertNotIn("Provider-side summary", repr(sent))
        self.assertEqual([r["response_id"] for r in agent.model_events], ["resp_trial", "resp_next"])
        self.assertTrue(all(r["provider_api"] == "responses" for r in agent.model_events))

    def test_invalid_arguments_never_dispatch_and_terminal_receipt_is_required(self):
        for args in ('{"query":"private-input"', '["private-input"]', '{"x":1,"x":2}', '{"x":NaN}'):
            with self.subTest(args=args):
                model, _ = self.client([terminal([function(arguments=args)])])
                with self.assertRaises(ModelError) as caught:
                    model.complete([], TOOL_SCHEMAS)
                self.assertEqual(caught.exception.usage, TokenUsage(123, 12))
                self.assertNotIn("private-input", str(caught.exception))
        truncated = [{"type": "response.output_item.done", "output_index": 0, "item": function()}]
        for events in (truncated, [terminal([function(), function(call_id="call_2")])],
                       [terminal([{**function(), "status": "in_progress"}])],
                       [terminal([function()], model="unexpected")], [terminal([function()], usage=None)]):
            model, _ = self.client(events)
            with self.assertRaises(ModelError):
                model.complete([], TOOL_SCHEMAS)
        model, _ = self.client([terminal([function()])], request_id=None)
        with self.assertRaises(ModelError):
            model.complete([], TOOL_SCHEMAS)

    def test_next_request_uses_bank_resolved_target_and_the_played_prefix(self):
        provider, sent = self.client([terminal([function("block_card", '{"card_id":"CARD-C032-1"}', "call_pick")])],
                                     [terminal([message("Understood.")], response_id="resp_cancel")])
        number = fixture()["accounts"]["C032"]["mobile"]
        bank = Bank(subject_id="C032", caller_number=number)
        self.addCleanup(bank.close)
        agent = Agent(MeteredModel(provider), bank)
        offer = agent.respond("Please block my credit card ending in 9032. My date of birth is March 25, 1987.")
        self.assertIn("nine zero three two", offer)
        agent.mark_played("Please confirm", completed=False)
        agent.respond("No, stop.")
        replay = sent[1]["input"]
        call = next(i for i in replay if i.get("type") == "function_call" and i["call_id"] == "call_pick")
        self.assertEqual(json.loads(call["arguments"]), {"card_id":"CARD-C032-3"})
        self.assertIn({"role":"assistant", "content":"Please confirm"}, replay)
        self.assertNotIn({"role":"assistant", "content":offer}, replay)
        self.assertFalse(any(r["kind"] == "state_delta" for r in bank.audit))
        self.assertEqual(agent.model_events[0]["issued_tools"][0]["target_args"], {"card_id":"CARD-C032-1"})

    def test_failed_incomplete_and_deadline_never_return_partial_choices(self):
        error = {"code": "server_error", "message": "private-input"}
        cases = [([terminal([function()], status="incomplete", incomplete_details={"reason":"max_output_tokens"})], CompletionLimit),
                 ([terminal([function()], status="incomplete", incomplete_details={"reason":"content_filter"})], ModelError),
                 ([terminal([function()], status="failed", error=error)], ModelError),
                 ([{"type":"error", **error}], ModelError)]
        for events, expected in cases:
            model, _ = self.client(events)
            with self.assertRaises(expected) as caught:
                model.complete([], TOOL_SCHEMAS)
            self.assertNotIn("private-input", str(caught.exception))
            self.assertNotIn("private-input", repr(caught.exception.diagnostic))
        model, sent = self.client([])
        with self.assertRaises(WallTimeLimit):
            model.complete([], [], deadline=monotonic()-1)
        self.assertFalse(sent)
        with self.assertRaises(ValueError):
            model.complete([], [], max_completion_tokens=0)
        model, _ = self.client([terminal([message("ok")])])
        with self.assertRaisesRegex(ModelError, "exceeds"):
            model.complete([], [], max_completion_tokens=10)

    def test_unfunded_usage_or_service_tier_cannot_settle(self):
        for key, value in (("cached_tokens", 1), ("cache_write_tokens", 1), ("cache_write_tokens", True),
                           ("cache_write_tokens_details", {"ttl_12h_tokens":2})):
            measured = usage()
            measured["input_tokens_details"][key] = value
            model, _ = self.client([terminal([message("ok")], usage=measured)])
            with self.assertRaises(ModelError):
                model.complete([], [])
        model, _ = self.client([terminal([message("ok")], service_tier="priority")])
        with self.assertRaises(ModelError):
            model.complete([], [])

    def test_archived_snapshots_allow_fixture_transport_and_no_real_paid_client(self):
        for model in (MODEL_ID, COMPARISON_MODEL):
            with self.assertRaisesRegex(ValueError, "historical replay"):
                OpenAIChatModel(api_key="fixture", model_id=model)
            archived = openai_model(provider_api="chat_completions", api_key="fixture", model_id=model,
                                    transport=lambda *_: None)
            self.assertEqual(archived.model_id, model)
        with self.assertRaises(ValueError):
            openai_model(provider_api="responses", model_id=COMPARISON_MODEL, api_key="fixture")
        with self.assertRaises(ValueError):
            openai_model(provider_api="misspelled", api_key="fixture")
