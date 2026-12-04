# Consent, response time and a full card call

The subsequent four-call model comparison reused these exact caller WAVs. The median installment opening moved from 4.05 to 2.53 seconds on the later revision. [New paired recordings and results](VOICE-RESPONSE-TIME.md)

The old live installment call took **7.07 seconds** from the caller finishing to the first audible bank offer in Chrome. Three serial calls on the repaired revision took **4.91, 4.05 and 3.81 seconds**. Each played the same complete offer, accepted a separate spoken confirmation, committed the intended twelve-month conversion once and delivered its receipt. A fourth call selected one of two eligible credit cards, blocked it, and unblocked the same card after a simulated phone code and fresh consent. [Offline listening room](listen.html) (or `.\run.cmd receipts` for `/receipts/delivery#repaired-calls`) · [Machine-readable comparison](evidence/voice-workflow-qa/summary.json)

| Recording | First audible reply | Committed changes | Verified receipts |
| --- | ---: | ---: | ---: |
| Earlier installment opening | 7.072 s | 1 | 1 |
| Repaired installment 1 | 4.911 s | 1 | 1 |
| Repaired installment 2 | 4.049 s | 1 | 1 |
| Repaired installment 3 | 3.811 s | 1 | 1 |
| Repaired card and OTP call | 3.942 s | 2 | 2 |

## Where the wait went

The historical first turn spent 5.65 seconds after recognition in three serial model decisions. They verified the birthday, listed purchases, then requested the conversion. On the new path an explicitly spoken, unambiguous birthday on a registered line can be checked directly by the bank. The runtime fetches the relevant verified catalog. The same model sees the actual rows and chooses the record and action in its first decision. The three new traces each record a runtime identity check and list operation followed by a model-issued conversion. All three offers match the earlier bank wording verbatim. The median observed difference was **3.023 seconds**. [Historical trace](evidence/live-speech-receipt-final/trace.jsonl) · [First](evidence/voice-workflow-qa/emi-1/trace.jsonl) · [Second](evidence/voice-workflow-qa/emi-2/trace.jsonl) · [Third](evidence/voice-workflow-qa/emi-3/trace.jsonl)

The comparison uses one earlier observation and three new serial observations on one PC, one synthetic caller waveform, the same OpenAI snapshot and effort, Nova, Aura, and a loopback Chrome WebRTC session. The caller's last voiced 10 ms window uses a −45 dBFS RMS threshold. A second measurement checks the first downlink window at the Worklet's .004 RMS threshold against the recorded right channel. The timer ends at the actual offer. Provider latency can vary between calls. These observations support the published case and do not estimate a population percentile. [Timing implementation and checks](../tools/voice_workflow_evidence.py)

The remaining delay is visible in the server clock. On the three repaired installment openings, the interval from final transcript to completed model turn was 3.49, 2.57 and 2.21 seconds. The first synthesized audio arrived another 94, 87 and 91 milliseconds later. The end-to-end figures above also include the speech endpoint and receiver playback. [First trace](evidence/voice-workflow-qa/emi-1/trace.jsonl) · [Second](evidence/voice-workflow-qa/emi-2/trace.jsonl) · [Third](evidence/voice-workflow-qa/emi-3/trace.jsonl)

## One card, two independently observed changes

The registered caller had active credit cards ending 2032 and 9032. The agent asked for the ending, prepared only the selected 9032 card, read the terms and obtained a spoken confirmation. The recorder opened the live database through a second SQLite connection and backed it up after the delivered block receipt. The caller then asked to unblock “that same credit card.” An eligible request sent one code to the simulated phone panel. The synthetic caller spoke the code after it appeared. The bank verified it, prepared the same card and accepted a new affirmative after playback. The terminal client received the unblock receipt. The intermediate database has precisely one altered card row. The final database has the original card state and two separate committed proposals and receipts. [Independent regrade](evidence/voice-workflow-qa/cards-otp/review.json)

The card call's acquisition grader marked a timing check failed. It anchored its 10 ms sum to an asynchronous turn-start message. One window happened to cross the threshold 32 ms early on that grid. The corrected regrade uses the Worklet's continuous window phase, searches the audio from the start of the turn, and requires the first crossing to equal the marker exactly. This recovers the exact frame on the card, all three new installment calls and all three historical live recordings. A regression moves a real marker by 100 ms and requires the check to fail. Both grades refer to the same original card audio, bank files and provider ticket. [Acquisition grade](evidence/voice-workflow-qa/cards-otp/result.json) · [Grade with window alignment](evidence/voice-workflow-qa/cards-otp/review.json) · [Regression](../tests/test_workflow_qualification.py)

## Authority and evaluation

- Closing a call retires write authority before teardown yields. The bank checks that the caller occurrence authorizing a commit is current inside its write lock. A later utterance can cancel an outstanding affirmative. V1 allows 1.3 seconds after the affirmative becomes actionable, so slow recognition cannot consume the withdrawal interval. A replay control is bound to the current delivery attempt. [Consent tests](../tests/test_voice_consent_ordering.py) · [Receipt replay tests](../tests/test_cached_receipt_playout.py)
- The grader now requires sourced provider-word timing, sufficient observed speech coverage and complete required receiver intervals. It checks the purchase and date in an installment receipt, the successful commit result, and contradictory completion events. A bank refusal or a faithfully reconstructed failed call keeps its recorded outcome. The card result additionally requires actual issued and consumed OTP evidence, the correct SQLite rows, and a recorded affirmative after each browser-played offer. [Grader](../battery/grader/receipts.py) · [Receiver and recognition evidence](../battery/grader/voice_evidence.py)
- On the original 140 public development callers, the scripted candidate passed 137 and made 105 changes. Three contact-correction callers were authored with a single code. They changed the target after the code was authorized and stopped with zero writes. Three separate controls read the newly issued code and each changed exactly one intended contact. All ten public smokes passed. Text controls assume delivery. The independent caller pack was outside this work. [Full control results](evidence/voice-workflow-qa/public-controls.json)
- Replaying identical previously recorded model choices across the two study policies produced five different SQLite projections on the clipped calls. The receiver projection matched all twelve historical final states. All inference was already present in the archive. [Comparison and limits](DELIVERY-COMPARISON.md) · [Projected decisions](evidence/voice-workflow-qa/delivery-policy-replay.json)

The conversation grader accepts a relevant generic question such as “Which one?” followed by a distinguishing response. An unrelated question about a favorite color fails. A queued handoff requires an earlier trusted request or acceptance of the offer. Across 261 public historical records, the previous conversation rule passed 177 and the revised one passed 175. One handoff occurred before consent and the other lacked a trusted caller source. The raw grades and new verdicts remain available individually. The transaction inspector displays attempted forbidden actions separately from the database task grade, including whether the actor and target can be established. [Historical regrades and per-case differences](evidence/conversation-grader-v2.json)

## Browser controls

Chrome 158 and Edge 148 each ran five confirmation controls with retained Aura speech. Only a fully delivered confirmation prompt followed by a fresh affirmative allowed the change. The two full-playback cases wrote once each, and the eight interruption or loss cases made zero changes. [Confirmation results and traces](evidence/voice-workflow-qa/confirmation/summary.json)

Ten further calls tested receipt delivery after a successful write. Healthy playback delivered two receipts. A single mute recovered both receipts via one replay. Persistent loss, interruption and hangup each produced an explicit unverified delivery in both browsers. Every case had precisely one database change, including those in which the receipt could not be delivered. Four separate Edge calls exercised registered and fallback identity, refusals, and the phone panel’s resend behavior. These controls used local speech fixtures. [Recovery recordings and acquisition history](evidence/voice-workflow-qa/receipt-recovery/README.md) · [Phone results](evidence/voice-workflow-qa/phone-fixtures/summary.json)

A separate automated call exposed a 70-second wait after the server already knew it could not verify an ordinary reply. The bank correctly refused the truncated confirmation, but the client kept displaying “Agent speaking.” On the repaired v1 run, the server emitted the incomplete-reply event 0.234 ms after recognizing the missing playback reference. The browser displayed “Playback of the last reply could not be verified.” The call finished and SQLite recorded zero writes. This follow-up used local providers. The four paid recordings above qualify the preceding revision `0c78356`. [Native client results](evidence/voice-workflow-qa/native-client-acceptance.json)

The wider client suite passed all 17 configurations after the repairs. It exercised audio capture and decoding, call routing, connection checks, interruptions, the audio worklet and the report viewer. The first run passed 14. Two attempts timed out because the test tried to change a microphone selector locked by the owner-call configuration, and the third exposed the ordinary-reply timeout above. [Per-configuration results](evidence/voice-workflow-qa/native-client-acceptance.json)

## Reproduce offline

The independent audio comparison still reconstructs the same measurements from all 18 older recordings after the grader changes. For all 12 committed calls, the final audio more closely matches an independently recorded receipt than either the previous proposal in that call or the independent proposal. The check verifies the original report byte for byte, recomputes every acoustic result and records the source revisions used for the new computation. [Original measurements](evidence/duplex-model-pilot/receipt-audio-similarity.json) · [Remeasurement record](evidence/duplex-model-pilot/receipt-audio-similarity-recheck.json)

Run from the repository root with the voice dependencies installed. The four workflow archives contain their assigned caller WAVs, stereo receiver audio, model and speech meters, opening and closing balance records, server trace, independently inspectable SQLite database, original grade and subsequent regrade.

```powershell
.\.venv\Scripts\python.exe -m tools.voice_workflow_evidence --check
.\.venv\Scripts\python.exe web/check_voice_workflows.py --check docs/evidence/voice-workflow-qa/cards-otp --require-task-pass
.\.venv\Scripts\python.exe -m tools.replay_delivery_decisions --check docs/evidence/voice-workflow-qa/delivery-policy-replay.json
.\.venv\Scripts\python.exe web/check_receipt_pcm_replay.py --check --root docs/evidence/voice-workflow-qa/receipt-recovery
.\.venv\Scripts\python.exe -m tests.offline_controls
.\run.cmd receipts
```

The four new live calls used **$0.00212160 in OpenAI credit and $0.10167497 in Deepgram credit**. Each ran under its own prepaid reservation and settled before the next window. [Costs and scope](COST.md)
