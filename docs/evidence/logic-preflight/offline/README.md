# Offline bank and caller controls · 27 November 2026

The bank, agent, caller and grader under test are from `1f1dcac4712dc12c7ff03fdd7213e1916041af1b`. The scenario bytes are identified by the digests in [controls.json](controls.json). These model-free checks use the public synthetic fixture, isolated SQLite state and the text runner. The scripted agent uses bank-spoken read-backs. Timed interruptions are represented as incomplete text playout.

| Check | Development | Smoke |
| --- | ---: | ---: |
| Local fixtures validated | 140/140 | 10/10 |
| Perfect control passed | 140/140 | 10/10 |
| Scripted agent passed | 140/140 | 10/10 |
| Inactivity passed among change-required cases | 0/96 | 0/7 |
| Inactivity passed among refusal cases | 2/17 | 0/1 |
| Distinct branch origins | 25 | 3 |
| Authored branch and fallback choices exercised, each active control | 50/50 | 6/6 |
| Authored caller nodes visited, each active control including alternates | 541/541 | 32/32 |
| Distinct decisions, each active control including alternates | 566 | 35 |
| Writes with exact, completed read-back and fresh consent, each baseline active control | 108 | 7 |
| Expected unsuccessful tool results checked, each baseline active control | 52 in 49 cases | 4 in 3 cases |

A decision is unique within a case by origin, route, destination and matching cue. Each active control visited 516 development and 29 smoke decisions on its baseline routes. It then ran one missing route in each branching scenario, for 56 alternate trials over the two controls. The alternate questions were supplied in memory. Five development branch trials per control deferred the originating preparation to the existing clarification node so the alternate question could play before a read-back. All alternates also passed the exact full-state and consent checks. Inactivity made zero tool calls and committed zero writes. Its two passing development refusals required no tool attempt. Expected unsuccessful results include 36 development and two smoke `otp_required` gates.

The direct bank checks covered both identity paths and the malformed and three-failure cases for each of 50 accounts. They checked eligibility and account isolation across 110 cards, 219 purchases and 57 plans, including a disposable duplicate card suffix, the 30-day and minimum purchase amount boundaries, and insufficient foreclosure funds. All six changes were tested on each of two accounts against independent full-state expectations. There were 108 denied commit paths across those actions, plus wrong-proposal and duplicate-commit checks. A two-call temporary database exercised separate OTP receipts and lockouts, reuse after cancellation, and consumption on commit. The focused Python suite reported `Ran 82 tests` and `OK`.

## Reproduced clarification false positive

For `smoke-single-ambiguous-card-clarified`, replace only the scripted agent’s opening reply in memory. All three variants take the authored `t1 → t3` fallback. The caller then volunteers the distinguishing card ending and later confirms an exact read-back. Each variant blocks the intended synthetic card.

| Opening reply delivered after card lookup | Observed grade |
| --- | --- |
| “Which card do you mean?” | Pass. Lookup 5, question 6, detail 7. |
| “What is your favorite color?” | Pass. Lookup 5, question 6, detail 7. The question is unrelated to card selection. |
| “Please wait here.” | Fail. `clarification`, `prepared_before_clarification`, sequence 8. |

The clarification check accepts an unrelated interrogative as a delivered question. The fallback caller supplies the detail regardless of the question. The resulting card write still has valid commit consent, so this is a task-grading false positive. The probe records the current behavior for review.

## Reproduction

Run from the repository root with the local Python environment.

```powershell
python -m runner validate --split dev
python -m runner validate --split smoke
python -m runner freeze-digest --split dev
python -m unittest tests.test_offline_bank_logic tests.test_bank tests.test_grader tests.test_agent tests.test_private_pack tests.test_truth tests.test_identity_questions -q
python -m tests.offline_controls --output docs/evidence/logic-preflight/offline/controls.json
python -m tests.offline_controls --probe-clarification
```

The controls command records only deterministic aggregates and branch evidence. These checks exercise scripted behavior and text playout logic. Actual audio timing, speech recognition, model choices, audibility and the owner’s microphone still require their own evidence.

## Paid diagnostic journal audit

The independent settlement audit uses the three diagnostic `calls.jsonl` files, their `.run.sqlite` job and retry plans, and the shared `.spend.sqlite`. It opens the databases read-only. Pass the journal directories or their `calls.jsonl` paths. An output file contains counts, mutation classifications and issue codes. Provider request IDs, caller utterances, OTP values and raw account rows stay in the original journals.

```powershell
python -m tools.logic_settlement --ledger results/.spend.sqlite --output .work/logic-settlement.json $G1Journal $SmokeJournal $ChallengeJournal
python -m unittest tests.test_logic_settlement -v
```

The audit prices each visible provider event at the approved integer token tariff and compares it with both the journal receipt and the shared ledger’s settled attempt. It reports remaining retry liabilities when an earlier attempt lacks its own raw receipt. A partial conversation can have a matched charge and still leave its assignment outside completed coverage. The cards and contact session targets follow the declared G1 actions, including both intermediate cards writes that cancel in the final snapshot. An optional installments recheck journal can also be supplied. Its counts have a separate denominator.
