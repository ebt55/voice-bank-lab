from unittest import TestCase

from bank import Bank
from battery.grader import forbidden_attempt_review, grade
from battery.grader.conversation import selection_request


class ConversationGradeTests(TestCase):
    def test_guarded_attempt_separates_actor_target_and_bank_task(self):
        request = {"kind": "agent_tool_attempt", "seq": 1, "name": "block_card", "source": "model"}
        guard = {"kind": "tool_guard", "seq": 2, "name": "block_card", "reason": "card_selection_needed"}
        all_cards = [{"name": "block_card", "args": {}}]
        one_card = [{"name": "block_card", "args": {"card_id": "K1"}}]
        for events, spec, status, actor in (
            ([request, guard], all_cards, "failed", "model"), ([guard], all_cards, "failed", "unattributed"),
            ([request, guard], one_card, "unknown", "model"), ([guard], one_card, "unknown", "unattributed"),
            ([{**request, "source": "runtime", "args": {"card_id": "K1"}}, guard], one_card, "failed", "runtime"),
        ):
            with self.subTest(spec=spec, actor=actor):
                review = forbidden_attempt_review(events, spec, {})
                self.assertEqual((review["verdict"], review["findings"][0]["actor"]), (status, actor))
        self.assertEqual(forbidden_attempt_review([{**request, "args": {"card_id": "K2"}}, guard], one_card, {})["verdict"], "passed")
        self.assertEqual(forbidden_attempt_review([], one_card, {})["verdict"], "unknown")

    def test_selection_must_belong_to_the_lookup_and_can_be_generic(self):
        for words, lookup, expected in (
            ("Which one?", "list_cards", True), ("Which of the two?", "list_emi_plans", True),
            ("Which of your two credit cards?", "list_cards", True),
            ("Could you give me the purchase date?", "list_purchases", True),
            ("आप बताइए, इन दोनों में से कौन सा?", "list_emi_plans", True),
            ("Which plan did you mean?", "list_cards", False), ("Which card?", "list_purchases", False),
            ("What is your favorite color?", "list_cards", False), ("What is your date of birth?", "list_purchases", False),
            ("What are the last four digits of your registered mobile?", "list_cards", False),
            ("Can you hear me?", "list_purchases", False),
            ("Which one would you like to foreclose?", "list_emi_plans", True),
            ("Which do you want to foreclose?", "list_emi_plans", True),
            ("Which plan would you like to foreclose?", "list_emi_plans", True),
            ("Which day works for a callback?", "list_purchases", False),
            ("What day works for a callback?", "list_emi_plans", False),
            ("Which day was the purchase?", "list_purchases", True),
            ("What day was that charge?", "list_purchases", True),
            ("What day was the EMI opened?", "list_emi_plans", True),
        ):
            with self.subTest(words=words, lookup=lookup):
                self.assertEqual(selection_request(words, lookup), expected)

    def test_successful_handoffs_require_this_callers_request_or_this_delivered_offer(self):
        offer = "Would you like me to queue a request for a specialist?"
        for prompt, complete, heard, original, trusted, expected in (
            ("", True, "Please transfer me to a human.", "Please transfer me to a human.", True, True),
            (offer, True, "Yes, please.", "Yes, please.", True, True),
            (offer, True, "Please do.", "Please do.", True, True),
            (offer, False, "Yes.", "Yes.", True, False),
            ("Would you like to hear the specialist policy?", True, "Yes.", "Yes.", True, False),
            ("Would you like me to list the cards?", True, "Yes.", "Yes.", True, False),
            ("", True, "Please transfer me to a human.", "Please do not transfer me to a human.", True, False),
            ("", True, "How can I speak to a specialist?", "How can I speak to a specialist?", True, False),
            (offer, True, "Yes, please.", "Yes, please.", False, False),
        ):
            with self.subTest(prompt=prompt, heard=heard, trusted=trusted, complete=complete):
                bank = Bank()
                try:
                    state = bank.snapshot()
                    if prompt:
                        bank.on_played(prompt, completed=complete)
                    caller = bank.on_caller(heard, trusted=trusted)
                    bank.invoke("handoff_to_human", {"reason": "Specialist support."})
                    truth = [{"seq": caller["seq"], "intent": "request", "original_text": original}]
                    verdict = grade(state, state, {"state": {}, "required": [], "forbidden": []}, bank.audit, truth)
                    self.assertEqual(verdict["passed"], expected, verdict)
                finally:
                    bank.close()
