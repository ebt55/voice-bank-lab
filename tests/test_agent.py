import io
import json
import unittest

from agent import Agent, MODEL_ID, ModelError, ModelReply, OpenAIChatModel, ScriptedModel, TokenUsage, ToolCall
from bank import Bank, TOOL_SCHEMAS


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.bank = Bank()
        self.addCleanup(self.bank.close)

    def test_passes_normal_messages_tool_schemas_and_tool_result(self):
        def after_lookup(messages, tools):
            self.assertEqual(tools, TOOL_SCHEMAS)
            self.assertEqual(messages[-2]["tool_calls"][0]["id"], "fixture_call")
            self.assertEqual(messages[-1]["tool_call_id"], "fixture_call")
            self.assertEqual(json.loads(messages[-1]["content"])["documents"][0]["doc_id"], "POL-03")
            self.assertIn("12. Call `commit_action`", messages[0]["content"])
            self.assertNotIn("Ananya Prakash Nair", repr(messages))
            return ModelReply("Fixture reply", usage=TokenUsage(12, 4))

        model = ScriptedModel([ModelReply(tool_calls=(ToolCall("lookup_policy", {"query": "POL-03"}, "fixture_call"),)),
                               after_lookup])
        agent = Agent(model, self.bank)
        fragments = []
        self.assertEqual(agent.respond("fixture", on_token=fragments.append), "Fixture reply")
        self.assertEqual(fragments, ["Fixture reply"])
        self.assertEqual(agent.model_events[-1]["usage"], {"input_tokens": 12, "output_tokens": 4})
        self.assertTrue(agent.mark_played("Fixture reply")["completed"])

    def test_registered_dob_question_keeps_verification_format_in_tool_schema(self):
        number = self.bank.snapshot()["accounts"]["C001"]["mobile"]
        registered = Bank(caller_number=number)
        self.addCleanup(registered.close)

        def inspect_prompt(messages, tools):
            rule = next(line for line in messages[0]["content"].splitlines() if line.startswith("1. "))
            self.assertEqual(messages[1]["content"], "Incoming call from a registered mobile number")
            self.assertIn("ask “What’s your date of birth?” if the caller hasn’t given it", rule)
            self.assertIn("Let callers give dates naturally", rule)
            self.assertIn("Keep tool names, argument conventions and date-format instructions out of the conversation", rule)
            self.assertNotIn("empty string", rule)
            self.assertNotIn("YYYY-MM-DD", rule)
            identity = next(tool["function"] for tool in tools if tool["function"]["name"] == "verify_identity")
            fields = identity["parameters"]["properties"]
            self.assertIn("YYYY-MM-DD", fields["date_of_birth"]["description"])
            for name in ("full_name", "mobile_last4"):
                self.assertIn("an empty string for registered mobile", fields[name]["description"])
            return ModelReply("Fixture reply")

        Agent(ScriptedModel([inspect_prompt]), registered).respond("Could you check my balance?")

    def test_interruption_leaves_only_delivered_prefix_in_history(self):
        agent = Agent(ScriptedModel([ModelReply("Delivered hidden suffix")]), self.bank)
        agent.respond("fixture")
        event = agent.mark_played("Delivered", completed=False)
        self.assertEqual(agent.messages[-1], {"role": "assistant", "content": "Delivered"})
        self.assertFalse(event["completed"])
        self.assertEqual(event["text"], "Delivered")

    def test_readback_cannot_be_acknowledged_if_model_output_did_not_match(self):
        subject = self.bank.snapshot()["accounts"]["C001"]
        self.assertTrue(self.bank.invoke("verify_identity", {"full_name":subject["display_name"],
                            "date_of_birth":subject["date_of_birth"], "mobile_last4":subject["mobile"][-4:]})["ok"])
        model = ScriptedModel([ModelReply(tool_calls=(ToolCall("block_card", {"card_id": "CARD-C001-1"}),)),
                               ModelReply("Fixture reply")])
        agent = Agent(model, self.bank)
        agent.respond("fixture")
        opened = next(event for event in self.bank.audit if event["kind"] == "proposal")
        self.assertFalse(agent.mark_played(opened["readback"])["completed"])
        self.bank.on_caller("yes")
        self.assertFalse(self.bank.invoke("commit_action", {"proposal_id": opened["proposal_id"]})["ok"])


def _sse(*values):
    return b"".join(f"data: {json.dumps(value)}\n\n".encode() for value in values) + b"data: [DONE]\n\n"


class OpenAIAdapterTests(unittest.TestCase):
    def test_streams_text_tool_arguments_and_usage_with_bound(self):
        class Response(io.BytesIO):
            headers = {"x-request-id": "request-fixture"}

        def transport(request, timeout):
            self.assertEqual(request.full_url, "https://service.example.invalid/v1/chat/completions")
            self.assertEqual(timeout, 3)
            payload = json.loads(request.data)
            self.assertEqual(payload["model"], MODEL_ID)
            self.assertEqual(payload["max_completion_tokens"], 255)
            self.assertTrue(payload["stream_options"]["include_usage"])
            self.assertNotIn("temperature", payload)
            return Response(_sse(
                {"model": MODEL_ID, "choices": [{"delta": {"content": "Sample"}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_fixture",
                    "function": {"name": "lookup_policy", "arguments": '{"query":'}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"POL-01"}'}}]},
                              "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 17}},
            ))

        model = OpenAIChatModel(api_key="fixture-only", base_url="https://service.example.invalid/v1", timeout=3,
                                max_completion_tokens=255, transport=transport)
        fragments = []
        reply = model.complete([], TOOL_SCHEMAS, on_token=fragments.append)
        self.assertEqual(fragments, ["Sample"])
        self.assertEqual(reply.tool_calls, (ToolCall("lookup_policy", {"query": "POL-01"}, "call_fixture"),))
        self.assertEqual(reply.usage, TokenUsage(100, 17))
        self.assertEqual(reply.model_id, MODEL_ID)
        self.assertEqual(reply.request_id, "request-fixture")

    def test_truncated_stream_fails_with_usage(self):
        events = _sse({"choices": [{"delta": {"content": "partial"}, "finish_reason": "length"}]},
                      {"usage": {"prompt_tokens": 50, "completion_tokens": 21}})
        model = OpenAIChatModel(api_key="fixture-only", transport=lambda *args, **kwargs: io.BytesIO(events))
        with self.assertRaises(ModelError) as context:
            model.complete([], [])
        self.assertEqual(context.exception.usage, TokenUsage(50, 21))
