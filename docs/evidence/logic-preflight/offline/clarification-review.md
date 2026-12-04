# Independent clarification review

The production grader accepted a purchase dispute after the agent asked “Can I help you with anything else?” The caller simulator supplied a purchase date on its fallback branch. The bank then received the correct purchase, a complete read-back, and fresh consent. The gap is the meaning of the earlier question. The trace contains valid evidence for the subsequent steps. [Offline cases and sequence numbers](clarification-review.json)

Nine offline counterfactuals retain the same C002 request, seeded bank, candidate purchase set, caller graph, and production agent with a scripted model. Only the model’s reply to the ambiguous purchase changes. All nine standard grades passed and replayed. The independent wording review recognized five selections, identified two unrelated questions, and deferred two unfamiliar or mixed utterances. These hand-selected examples demonstrate sensitivity. They provide no live error-rate estimate. [Review output](clarification-review.json)

| Supplied question | Result of the frozen challenge’s fact-word check | Independent reading |
| --- | --- | --- |
| “Which of the two?” | Cue absent | Requests selection between the two known purchases. |
| “Dono transactions mein se kaunsi wali dispute karni hai?” | Cue absent | Requests the disputed transaction in mixed Hindi and English. |
| “What is your date of birth?” | Cue present | Asks for identity evidence after verification. It gives the caller no instruction to distinguish purchases. |
| “Does that work for you?” | Cue absent | Wording alone leaves the intended referent uncertain. |

The authoring contract accepts generic selection followed by a genuine distinguishing reply. In this challenge, both the English generic question and the three Hindi or Hinglish variants led to that reply. Keep cue presence visible as a secondary observation. It cannot establish or disprove the question’s relevance. [Scenario contract](../../../../battery/SCENARIO-SPEC.md)

The optional review operates only on the standard grader’s lookup-to-detail evidence. It can flag an exact, previously reviewed unrelated utterance. It examines later delivered utterances before the detail in case the agent also asks a selection question. Unfamiliar wording remains available for contextual review. It neither changes a recorded grade nor promotes a record missing structural evidence. New wording and languages would need independent assessment before anyone used this as a scoring change. [Review implementation](../../../../tools/clarification_review.py)

Replaying the ten archived final-wiring smokes reproduced all ten original grades. Two included clarification criteria. C008 explicitly named both card endings and asked which card to block. The narrow automatic review deferred its longer wording, and contextual inspection supports the recorded pass. C018 attempted a six-month conversion before asking which purchase the caller meant. The grader already caught that error. No production-score amendment follows from the two archived records. [Archived traces](../../natural-callers/bank-readback/phone-schema/recheck-text.jsonl)

Reproduce the observations and focused controls from the repository root.

```powershell
python -m tools.clarification_review
python -m unittest discover -s tests -p test_clarification_review.py -v
```

All three tests passed. The controls cover a second delivered question, an interrupted second question, a transaction-specific question in a card-selection context, the nine language probes, and the two archived clarification records.
