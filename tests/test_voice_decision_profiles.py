from io import BytesIO
from importlib.util import find_spec
import json
import unittest

from agent.model import COMPARISON_MODEL, DUPLEX_MODEL, MODEL_ID, OpenAIChatModel
from tools.voice_latency_probe import BEFORE, CAPS, check_outcome, jobs_and_config, receipt_matches


class VoiceDecisionProfileTests(unittest.TestCase):
    @unittest.skipUnless(find_spec("pipecat"), "requires the voice backend")
    def test_only_an_ordinary_v1_microphone_call_uses_the_faster_profile(self):
        from agent.voice.server import browser_model_profile
        self.assertEqual(browser_model_profile("v1", MODEL_ID, assigned=False), (DUPLEX_MODEL, "none", "responses"))
        self.assertEqual(browser_model_profile("v1", MODEL_ID, assigned=True), (MODEL_ID, "low", "chat_completions"))
        self.assertEqual(browser_model_profile("v0", MODEL_ID, assigned=False), (MODEL_ID, "low", "chat_completions"))
        self.assertEqual(browser_model_profile("v0", COMPARISON_MODEL, assigned=True), (COMPARISON_MODEL, "none", "chat_completions"))

    def test_explicit_profile_reaches_the_stream_and_reasoning_is_part_of_total_output(self):
        sent = []

        def transport(request, timeout):
            sent.append(json.loads(request.data))
            stream = {"model": MODEL_ID, "choices": [{"delta": {"content": "Hello"}, "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 7, "completion_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 5}}}
            return BytesIO(("data: " + json.dumps(stream) + "\n\ndata: [DONE]\n").encode())

        standard = OpenAIChatModel(api_key="fixture", transport=transport)
        minimal = OpenAIChatModel(api_key="fixture", reasoning_effort="minimal", transport=transport)
        for provider in (standard, minimal):
            reply = provider.complete([], [])
            self.assertEqual((reply.reasoning_tokens, reply.usage.output_tokens), (5, 9))
        self.assertEqual([r["reasoning_effort"] for r in sent], ["low", "minimal"])
        with self.assertRaises(ValueError):
            OpenAIChatModel(api_key="fixture", model_id=COMPARISON_MODEL, reasoning_effort="minimal")

    def test_pilot_interleaves_identical_inputs_and_accounts_for_runtime_only_turns(self):
        jobs, cfg = jobs_and_config()
        self.assertEqual(len(jobs), 56)
        self.assertEqual(cfg["caps"]["input_tokens"], CAPS.input_tokens)
        width = len(cfg["profiles"])
        for start in range(0, len(jobs), width):
            group = jobs[start:start + width]
            self.assertEqual(len({case["id"] for case, _, _ in group}), 1)
            self.assertEqual({p for _, p, _ in group}, set(cfg["profiles"]))
        self.assertNotEqual(jobs[0][1], jobs[width][1])
        usage = {"complete": True, "input_tokens": 0, "output_tokens": 0}
        self.assertTrue(receipt_matches([], usage, MODEL_ID, "minimal", 0))
        self.assertFalse(receipt_matches([], usage, MODEL_ID, "minimal", 1))

    def test_wrong_merchant_and_declined_otp_cannot_make_a_faster_answer_qualify(self):
        answer = [{"reply": "Which purchase did you mean?"}]
        verified = {"kind": "tool_result", "result": {"code": "identity_verified"}}
        self.assertTrue(check_outcome("unknown-merchant", answer, [verified], {}))
        self.assertFalse(check_outcome("unknown-merchant", answer, [verified, {"kind": "proposal", "action": "convert_to_emi", "args": {}}], {}))
        self.assertFalse(check_outcome("declined-code", [{"reply": "What is the code?"}],
                                       [{"kind": "otp_sent"}, {"kind": "tool_result", "result": {"code": "otp_verified"}}], {}))

    def test_reversed_card_state_still_needs_an_issued_verified_and_used_otp(self):
        trace = list(map(json.loads, (BEFORE / "cards-otp/trace.jsonl").read_bytes().splitlines()))
        audit = next(r["events"] for r in trace if r["kind"] == "bank_audit")
        turns = [{"reply": r["text"]} for r in trace if r["kind"] == "agent_text"]
        self.assertTrue(check_outcome("card-roundtrip", turns, audit, {}))
        self.assertFalse(check_outcome("card-roundtrip", turns, [e for e in audit if e["kind"] != "otp_used"], {}))
