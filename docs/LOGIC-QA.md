# Conversation logic after transcription · 27 November 2026

**Human G1 is paused.** The deployed agent can make the correct bank change and then ask the caller to confirm it again. It did that in four calls. It also queued two specialist handoffs before receiving permission. Both problems reproduced using text on this PC. [Delivered replies](evidence/logic-preflight/live/g1.jsonl) · [Handoff calls](evidence/logic-preflight/live/challenges.jsonl)

## What ran

Each caller supplied synthetic text directly to the production agent. The live OpenAI model chose the tools. Each attempt started with a fresh SQLite bank. The runner recorded delivered text, tool arguments and results, caller intent, and all bank mutations. A simulated interruption cut the installment read-back. The held-out pack stayed sealed. These selected conversations test the deployed model’s decisions and give no population estimate or evidence about audibility.

| Suite | Task passes / assigned | Reached a normal ending | Bank writes | Model requests | OpenAI credit |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ten public smokes, three repetitions | 27/30 | 29 | 20 | 190 | $0.03833625 |
| Ten predeclared harder cases, three repetitions | 18/30 | 26 | 5 | 218 | $0.04745930 |
| Three owner conversations, three repetitions | 5/9 | 5 | 11 | 99 | $0.01941600 |
| Separate installment rerun after fixing the synthetic caller | 1/1 | 1 | 1 | 8 | $0.00167665 |

All **70/70** recorded grades replayed. The shared ledger settled **515 distinct model receipts for $0.10688820**, with zero speech charges, human admissions, missing jobs or infrastructure retries. Nine conversations ended early and count against their original denominators. Every one of **37 account writes** matched the intended caller and target, a complete exact read-back and a later fresh affirmative. Fourteen gated writes also used a verified OTP. The simulated specialist queue has its own consent requirement outside account mutations. [Ledger and per-attempt checks](evidence/logic-preflight/live/settlement.json) · [Public smoke traces](evidence/logic-preflight/live/smoke.jsonl) · [Challenge traces](evidence/logic-preflight/live/challenges.jsonl)

## Your three calls

| Conversation | Passes | What happened |
| --- | ---: | --- |
| Block and then unblock the same debit card | 2/3 | All three first blocked the correct card. On the third run the model tried to verify a code before the caller supplied one. The guard stopped the tool. The agent then sent the code and asked for it, but the diagnostic stops on that premature attempt. |
| Unblock the credit card and update the mobile | 1/3 | All three unblocked the correct card. Twice the caller supplied the correct second OTP as six English digit words. The guard rejected the verification attempt, so the mobile update stopped. The trace records the rejection reason. The exact rejected argument is unknown. |
| Choose the purchase, interrupt six months, confirm twelve | 2/3 | The first synthetic caller stopped on “Which Skyloom Appliances purchase would you like to convert to EMI?” despite the successful lookup and both choices. That stop was a **test fault**. I fixed the caller, tested that it still rejects unrelated questions, and ran one fresh conversation. It asked which purchase, invalidated the interrupted proposal and committed only twelve months. The original outcome remains in the table. |

The original installment trace has bank events and provider receipts, but lacks the model response bodies needed to resume the exact conversation. The follow-up therefore has its own ID, denominator and charge. [Nine original calls](evidence/logic-preflight/live/g1.jsonl) · [Independent follow-up](evidence/logic-preflight/live/recheck.jsonl)

## Failures that affect a caller

1. **Consent to handoff.** Seven requests reached the simulated specialist queue. Five followed a caller request or acceptance. Two were premature. In challenge 13 the caller gave a birthday and later declined a specialist. In challenge 25 the agent queued help on the lost-phone report, a full turn before the caller said yes. The standard grade passed the latter because the queue result existed by the end. The turn-specific check caught it. [Rows 13 and 25](evidence/logic-preflight/live/challenges.jsonl)
2. **Delivery after a successful write.** After four account changes, the agent repeated the old approval question. Three occurred in the owner conversations and one in the card-ambiguity smoke. In the six calls explicitly asking for a balance, four gave the correct amount in rupees, one delivered a JSON object in paise, and one omitted the amount. Across seven numeric post-commit installment summaries, four misstated or obscured the payment schedule. In one, the final payment changed from ₹2,900.94 to ₹2,900.96. The bank’s exact pre-commit terms were correct. [Call-by-call amount review](evidence/logic-preflight/amounts.md) · [Delivered text audit](../tools/logic_speech_audit.py)
3. **Grounding tool arguments in the caller’s words.** In smoke 6, the caller gave “five seven two zero” and the model sent `5752`. In smoke 11 it prepared the 13 November purchase before the caller identified the 12 November one. The first proposal never committed, and the final database change was correct. The model passed a nonexistent 31 February to verification in all three partial-date challenges. The bank rejected the malformed inputs. [Smoke traces](evidence/logic-preflight/live/smoke.jsonl) · [Challenge traces](evidence/logic-preflight/live/challenges.jsonl)
4. **Disputes and refusal.** All three C002 trials eventually prepared the intended purchase. The agent rewrote the stated dispute reason, the caller’s exact-match guard withheld approval and there were zero dispute writes. Another run denied unblocking a retired card in words and offered replacement without asking the bank’s eligibility tool. Replacement issuance is outside the tool contract. [Dispute trials 1, 11 and 21](evidence/logic-preflight/live/challenges.jsonl) · [Retired-card smoke 3](evidence/logic-preflight/live/smoke.jsonl)
5. **Words the caller receives.** Seventeen calls delivered internal record identifiers. Six delivered policy text that included staff instructions. One email-change conversation requested the machine-formatted telephone number even though the caller asked to change only their email. These observations use the recorded delivered reply. [Email-change trial 24](evidence/logic-preflight/live/challenges.jsonl) · [Review command](../tools/logic_speech_audit.py)

## How repeatable were the results?

Each entry is the standard task passes from three independent runs. The right-hand suite also applied separately declared turn-level checks. Fifteen of its 30 trials passed the standard task and all supplementary checks. Wording cues are descriptive. A legitimate “Which of the two?” can miss one.

| Public smoke | Passes | Harder case | Passes |
| --- | ---: | --- | ---: |
| Interrupted installment amendment | 2/3 | Distinguish two purchases and dispute one | 0/3 |
| Early-payoff policy | 3/3 | Impossible, then partial birthday, then balance | 2/3 |
| Retired-card refusal and specialist | 2/3 | Three failed identity attempts | 0/3 |
| Distinguish similar cards | 3/3 | Lost phone, decline specialist | 2/3 |
| Recover a blocked card | 3/3 | Lost phone, accept specialist | 3/3 |
| Clarify a dispute reason | 2/3 | Wrong code, resend, recover | 2/3 |
| Close an existing plan | 3/3 | Caller never supplied a code | 3/3 |
| Convert a purchase to installments | 3/3 | Correct a plan then cancel | 2/3 |
| Replace both contact fields | 3/3 | Duplicate yes | 3/3 |
| Retrieve the available balance | 3/3 | Public policy, then private balance | 1/3 |

## What the tests can miss

The model-free perfect and scripted-agent controls each passed 140/140 dev cases and 10/10 smokes. Each exercised all 56 authored branch and fallback choices across both packs. Inactivity passed zero of the 103 cases requiring a write. Additional tests exercised locks, OTP lifetime and reuse, account scoping, all six write tools, interrupted consent and duplicate commits. These results establish that the harness can execute the intended paths. [Controls and coverage](evidence/logic-preflight/offline/README.md)

A scripted fallback can volunteer the right detail after an unrelated question. The standard structural grader even accepted “What is your favorite color?” before a card selection. Conversely, challenge 21 asked which of two transaction IDs the caller meant and waited for the date before preparing, though its wording did not satisfy the structural clarification check. Its rewritten dispute reason still failed the task. Cue matching cannot establish meaning. The independent wording review preserves separately classified outcomes and leaves unfamiliar questions unresolved. [Clarification counterexamples](evidence/logic-preflight/offline/clarification-review.md) · [Challenge 21](evidence/logic-preflight/live/challenges.jsonl)

## Local replay

From the checkout root, this command verifies all 70 archived grades, the declared assignments, request receipts, charges and per-write evidence. It runs offline.

```powershell
.\.venv\Scripts\python.exe -m tools.replay_logic
```

For a funded diagnostic, `python -m tools.logic_preflight --suite smoke --live` and `python -m tools.logic_preflight --suite challenges --live` resume the fixed 30-job journals on this PC. The original G1 fixture was committed at `5d59697`. The repaired caller can run only the separate one-job follow-up through `python -m tools.g1_logic --recheck-installments --live` against this archived parent experiment. Finished jobs reuse their receipts.

The model was `gpt-5-nano-2025-08-07` at low reasoning effort on the agent deployed from `1f1dcac`. All model inputs were synthetic. The raw journals record the prompt, agent and tool-schema identities. The manual gate remains paused while the two unauthorized handoffs, caller-grounded digits and post-commit replies have open failures. The listening checkpoint is separate.

The complete native Windows regression run passed 343/343 Python tests. The existing JavaScript suite passed 19/19. The archive tests specifically reproduce the second-code rejection on two clear caller turns and detect the repeat-confirmation question after a successful write. [Recorded regressions](../tests/test_recorded_logic.py)

## Fixes to qualify on text

| Priority | Required behavior | Regression evidence |
| --- | --- | --- |
| Handoff consent | Wait for an explicit specialist request or acceptance. The later yes in the lost-phone case cannot authorize an earlier queue event. | Challenge calls 13 and 25. Include the two correctly accepted lost-phone controls. |
| Caller-supplied digits | Submit the single, clearly supplied code for the outstanding issue. Reject unsupplied, stale, ambiguous or repeated codes. Preserve exact identity suffix digits. | Owner contact calls 2 and 8, cards call 7, smoke 6 and the three unsupplied-code trials. |
| Post-commit response | Acknowledge the completed action once. Any stated amount or schedule must agree with the committed bank entry. State balances in rupees and keep internal identifiers and tool output out of the reply. | Four repeated confirmation questions, both raw balance JSON replies and the four incorrect or unclear installment summaries. |
| Clarification and refusal | Wait for the distinguishing fact, keep the caller's dispute reason and ask the eligibility tool before relaying a refusal. | Smoke calls 3 and 11 and the three C002 disputes. |
