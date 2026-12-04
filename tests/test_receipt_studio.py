from copy import deepcopy
from unittest import TestCase

from tools.receipt_studio import policy_predictions


class RecordedPolicyTests(TestCase):
    def setUp(self):
        self.proposal = {"seq": 5, "proposal_id": "p", "readback": "Twelve months."}
        self.trace = [{"kind": "agent_text", "text": "Twelve months.", "turn_id": 2},
                      {"kind": "speech_started", "t_ms": 1990}, {"kind": "caller_transcript", "text": "Yes.", "t_ms": 2400},
                      {"kind": "assistant_render_reference", "turn_id": 2, "t_ms": 1590},
                      {"kind": "playout_ack", "turn_id": 2}]
        self.bank = [{"seq": 7, "kind": "caller", "intent": "affirmative", "spoken": True, "trusted": True, "text": "Yes."},
                     {"seq": 8, "kind": "tool_call", "name": "commit_action", "args": {"proposal_id": "p"}}]
        self.browser = {"events": [{"turn_id": 2, "type": "assistant_end", "frame": 10},
                                   {"turn_id": 2, "type": "assistant_played", "frame": 20}]}
        self.inputs = [{"start_frame": 0}, {"start_frame": 30, "source_id": "yes", "text": "Yes."}]

    def verdict(self):
        out = policy_predictions(self.proposal, self.bank, self.trace, self.browser, self.inputs)
        return out["logical"], out["render"]

    def test_receiver_only_loss_and_early_speech_have_different_effects(self):
        original = deepcopy(self.bank)
        self.assertEqual(self.verdict(), (True, True))
        self.trace.pop()
        self.assertEqual(self.verdict(), (True, False))
        reference = self.trace.pop()
        self.assertEqual(self.verdict(), (False, False))
        self.trace.append(reference)
        self.inputs[-1]["start_frame"] = 9
        self.assertEqual(self.verdict(), (False, False))
        self.assertEqual(self.bank, original)

    def test_both_require_the_current_proposal_and_fresh_input(self):
        self.bank[-1]["args"]["proposal_id"] = "old"
        self.assertEqual(self.verdict(), (False, False))
        self.bank[-1]["args"]["proposal_id"] = "p"
        self.bank.insert(1, {"seq": 7.5, "kind": "caller", "intent": "amend"})
        self.assertEqual(self.verdict(), (False, False))
