# Public Luna sizing review

The historical v0 policy passed **15 of 26** public sizing assignments on `gpt-6-luna` using Responses at `none` effort. The frozen grader reproduced every recorded grade. There were 228 model requests with complete token receipts, totaling $0.0539948 at the enrolled rates. These are repeated public calibration scripts. [Raw smoke text](smoke/calls.jsonl) · [Raw long text](long-text/calls.jsonl) · [Raw direct audio](acoustic/calls.jsonl)

| Public v0 acquisition | Assigned | Raw passes | Normal endings | Eligible for sizing | Model requests | Model receipt value |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Original smoke text | 10 | 8 | 10 | 10 | 72 | $0.0166922 |
| Long development text | 3 | 1 | 3 | 3 | 44 | $0.0110879 |
| Clean direct PCM | 13 | 6 | 9 | 9 | 112 | $0.0262147 |
| Total | 26 | 15 | 22 | 22 | 228 | $0.0539948 |

The 13 direct calls used the same ten smoke scripts and three long development scripts. Four desynchronized. No call reached a cost ceiling. Seven normal endings failed a task check and remain in the eligible sizing sample under the original estimator. The perfect control passed 13/13 scripts and the do-nothing control passed 0/10 change-required scripts. [All original grades, dispositions, controls and measured dimensions](review.json)

## What failed

| Case | Evidence class | Observed behavior |
| --- | --- | --- |
| Smoke text 8 and audio 3, retired card | Agent behavior | v0 listed the retired card, explained its status and queued the specialist the caller requested. It skipped the required unblock attempt for the bank’s authoritative refusal. |
| Smoke text 12 and audio 1, interrupted installment | Agent behavior | v0 proposed the 13 November Skyloom purchase before the caller identified the 12 November purchase. The eventual twelve-month conversion used the right purchase. |
| Long text 1 and audio 11, two cards | Agent behavior | The script requires two distinct card lookups. v0 listed the cards once, then correctly blocked 2016 and unblocked 7016. The audio question passed the clarification check. The text question named both available credit-card endings and asked which card the caller misplaced. The wording matcher also rejected that text question. |
| Long text 2, revised installment term | Measurement disagreement | v0 named the two actual Indigo Plinth purchase dates and asked which the caller meant. The caller answered with the date and amount before any proposal. The correct six-month plan followed the complete read-back and a later affirmative. The wording matcher rejected the question. This was the only failing criterion. |
| Audio 4, ambiguous credit card | Verification | The source said 12 January. Recognition rendered 01/12/1976 and DOB recovery lacked the audio window. v0 submitted 1 December three times and locked identity. It subsequently queued an unrequested specialist when the caller restated the block request. The card stayed active. |
| Audio 5, blocked card | Verification | Recognition retained December 1988 and dropped the caller’s fourth day of the month. v0 guessed 1 December and repeated it on two unblock restatements. Identity locked before OTP. |
| Audio 9, contact change | Verification | The source said 5 April and recognition rendered 04/05/2001. v0 used 4 May three times. The email and number were also mistranscribed. Identity locked before a proposal. |
| Audio 13, corrected mobile | OTP stage | Identity succeeded. On the first request the transcript retained all 12 digits, including 91. v0 prepended +91 again and sent the bank an invalid number. Subsequent transcripts lost zeros. Three premature code requests returned `otp_not_requested`. No code issued or contact changed. |

The independent wording review checks the actual returned candidates, correct authenticated account, complete delivered question, identifying reply, order and arguments of every relevant preparation, proposal read-back, fresh affirmative, affected record and original state grade. Negative tests cover early and wrong-record preparations, an invented merchant or date, the other candidate, an untrusted reply, a wrong write, incomplete playout and a corrupted final state. The original long-text grade remains 1/3. The evidence class for long text 2 is a measurement disagreement. Three verification-stage misses and one OTP-stage miss also need separate treatment in the formal acceptance decision. [Disposition IDs and audit event references](assessments.json) · [Read-only checker](../../../tools/paired_sizing_review.py)

## Approved per-type reservations

The proposal uses all 22 fully metered normal endings. Each scenario type uses its measured maxima across text and direct audio. The estimator doubles each maximum, rounds up, and also covers the largest observed input-token preflight. A type missing a modality uses the eligible pool from that modality for its affected dimensions. Correction has one eligible text case and no eligible audio case. Hinglish has no eligible case. Their fallback dimensions are recorded explicitly. [Eligible rows, pooled dimensions and table](review.json)

| Type | Eligible | Input tokens | Output tokens | Max output per request | Caller audio seconds | Agent characters | Wall seconds |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single | 11 | 44,416 | 762 | 150 | 46 | 974 | 141 |
| Multi | 2 | 93,946 | 1,134 | 156 | 80 | 1,934 | 221 |
| Policy | 2 | 19,950 | 182 | 86 | 12 | 372 | 41 |
| Refusal | 2 | 24,698 | 278 | 74 | 36 | 428 | 59 |
| Correction | 1 | 81,528 | 920 | 142 | 80 | 1,934 | 266 |
| Barge | 4 | 51,988 | 606 | 142 | 62 | 1,924 | 266 |
| Hinglish | 0 | 93,946 | 1,134 | 156 | 80 | 1,934 | 266 |

The table SHA-256 is `fb25688dc9c982c806730a4f4b8b9367c6514af900832c3cc552e05b69b0f601`. Under the original design quotas, one attempt at every slot’s ceiling totals $158.969126918 Deepgram and $29.282489200 OpenAI. The OpenAI total includes $1.25452 for the judge and $4.50 for caller synthesis. This calculation uses the original eight untyped wiring/G1 slots. It excludes retries and does not subtract previously booked work. The theoretical first 150 development audio slots span $4.0883–$13.1673 in speech and $0.4627–$1.4242 in model credit. The next 500 span $18.7540–$38.4208 and $1.9164–$3.8659 respectively. The owner approved this exact cap table on 29 November. A current credit check, operational qualification and the independent release gates still apply. [Original quotas and type estimator](../../../runner/type_caps.py)

## Acoustic billing

The isolated public window ran from 04:26:00.011 to 04:40:50.145 UTC on 29 November 2026. The closing balance was observed at 04:41:13.333 UTC. Project credit fell from [balance withheld] to [balance withheld], an actual debit of **$0.226091560**. The provider’s rounded requests totaled $0.226110000. Its 15 listen requests processed 301.148 seconds and its 13 synthesis requests accounted for 6,535 characters. Locally rounded STT submissions totaled 312 seconds. The local list-price estimate was $0.243890003. The checker reproduces individual request totals, request-set fingerprints, local per-socket comparisons, project balance precision and the actual debit. Four DOB-related request identities can also be joined directly to locally recorded IDs. The remaining aggregate comparison uses socket counts, processed seconds and submitted characters. [Official opening, closing and request records](acoustic/official-window.json)

The tariff decision was `deferred_to_first_measured_wave` under the $0.25 rule. The thirteen full reservations stay held, including $1.2025 of speech allowance. Eleven sampled direct-turn recordings are archived in their original WAV bytes. These represent the ordered simulated call audio. The raw records separately identify each conditioned caller waveform and the bank’s delivered text. [Decision](acoustic/billing-decision.json) · [Source WAV checksums](acoustic/caller-wavs.json) · [Direct PCM recordings](acoustic/direct-pcm-recordings.zip)

## Reproduce

The sizing acquisition used commit `089b3bdd2c5d767f4c7af4edc461cbd5e330928a`. Each ZIP contains the original completed SQLite journal for its stage. The checker matches the public script and every JSONL row against its terminal journal record, replays the frozen task grades, recomputes the cap table and checks the official billing evidence offline. The ten v0 smoke rows retain the original call IDs from the separately published 20-slot two-arm smoke plan. [Original smoke plan](smoke/source-admission.json)

```powershell
python -B -m tools.paired_sizing_review --verify
python -B -m unittest -v tests.test_paired_sizing_review
```
