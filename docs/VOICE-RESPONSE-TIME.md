# Time to a useful bank reply

## Independent card follow-up

Revision `a5e6d50` gives the model one opportunity to correct an out-of-order code request and check the caller’s requested change. The bank still requires an eligible target, the issued code, fully delivered terms and fresh consent. The same C032 WAVs produced the premature code request again. This time the bank first refused the request, the model selected the intended card for eligibility, and the bank then issued one code. The follow-up completed both block and unblock with two distinct consent intervals of 1.3 seconds, two writes and two rendered receipts. The opening card clarification took 3.590 seconds. This call used a new assignment and a separate bank copy. The four-call cohort below retains its 3/4 result. [Bank and model trace](evidence/voice-luna-card-check/trace.jsonl) · [Independent regrade](evidence/voice-luna-card-check/review.json)

## Luna after the purchase and birthday changes

On revision `4b0d252`, all three installment callers received the intended twelve-month offer, confirmed and received the corresponding receipt. The first audible offer came at 2.750, 2.940 and 2.700 seconds. Their median, **2.750 seconds**, compares with **2.531 seconds** on the same WAVs using historical GPT-5.4 nano and **4.049 seconds** using the earlier GPT-5 nano. All runs used synthetic callers on this Windows PC. The initial Luna cohort below never reached an offer. Nova returned a full birthday on all three repaired recordings, so the recording with the previously missing month does not demonstrate recovery of a missing birth month. Separate offline tests exercise that question and its answer. [Four-call timing summary](evidence/voice-luna-repair/summary.json) · [Birthday regression](../tests/test_spoken_purchase_context.py)

The repaired Luna text run passed **9/10**. In the remaining case, Luna asked again for the ending of a retired credit card. It later queued the caller’s requested specialist and left the account unchanged. The script requires an unblock request that returns the bank’s ineligible-card result. The first Luna text cohort had passed 10/10. All 42 new request receipts reconciled. [Ten fresh public calls](evidence/voice-luna-repair/public-smokes/calls.jsonl) · [Scores and settlement](evidence/voice-luna-repair/public-smokes/summary.json)

The first Luna card call below passed. In the four-call successor on `4b0d252`, the card block and its receipt succeeded. The caller then asked to unblock the same card. Luna tried to send a code before requesting the bank’s eligibility check. The bank declined, issued zero codes and left the card blocked. The fixed script withheld the OTP and final confirmation. That build delivered all three installment offers, but this card workflow was incomplete. An independent recording check verified the block receipt. It also found a 70 ms discrepancy on the preceding read-back, 5.250 seconds recorded versus 5.180 acknowledged. Both observations remain in the partial grade. [Partial card grade](evidence/voice-luna-repair/cards-otp/review-v2.json) · [Events and provider decisions](evidence/voice-luna-repair/cards-otp/trace.jsonl)

## First supported model qualification

The first GPT-6 Luna run on the Responses API passed all ten public text scripts. The 44 requests returned distinct provider and Responses IDs and settled for $0.01060280. On the four serial synthetic Chrome calls, only the card conversation completed. The browser received the card clarification in 2.129 seconds. The agent blocked the intended card, waited for an OTP before unblocking, obtained consent separately for both actions and delivered both matching receipts. An early model request to send a code was refused. The bank issued the applicable code only after it established that the selected card could be unblocked. [Public text calls](evidence/voice-luna-responses/public-smokes/summary.json) · [Persisted card changes](evidence/voice-luna-responses/cards-otp/review.json)

None of the three installment calls reached an offer or changed a bank row. In repeats 1 and 3, Nova heard “Skylarm appliances” and the full birthday. Both calls verified the customer, listed the account’s purchases, then asked for a distinguishing detail even though the caller had supplied the purchase date. In repeat 2, Nova omitted the birth month. The agent submitted November, the month of the purchase, and verification failed. It then asked for the birthday again. The fixed caller is scripted to confirm a complete offer. It has no second answer to these clarification questions. There is no current-model time to an offer in this cohort. [Incomplete birthday trace](evidence/voice-luna-responses/emi-2/trace.jsonl)

## Historical GPT-5 nano and GPT-5.4 nano comparison

**The first audible installment offer fell from a median of 4.05 seconds to 2.53 seconds.** The interval from final transcript to completed model decision fell from 2.57 seconds to 0.98 seconds. All three matched recordings played the same complete offer and delivered a receipt for the intended conversion. The card call’s opening clarification took 2.41 seconds, down from 3.94. [Independently reconstructed measurements](evidence/voice-latency-round2/summary.json)

| Opening | Earlier audible reply | New audible reply | Earlier transcript to decision | New transcript to decision |
| --- | ---: | ---: | ---: | ---: |
| Installment repeat 1 | 4.91 s | 2.56 s | 3.49 s | 1.07 s |
| Installment repeat 2 | 4.05 s | 2.53 s | 2.57 s | 0.88 s |
| Installment repeat 3 | 3.81 s | 2.42 s | 2.21 s | 0.98 s |
| Card clarification | 3.94 s | 2.41 s | 2.46 s | 1.01 s |

The comparison uses the same archived caller WAV bytes, Chrome, Pipecat, Nova, Aura, account fixtures and bank terms in both rounds. The installment caller expects a particular purchase, twelve-month term and complete bank-authored offer. The card caller expects a distinguishing question, chooses one of two active credit cards, blocks it, hears the receipt, then asks to unblock it. The new provider traces show that the model supplied the installment ID and term on each opening, identified the card to block by its unique ending, and issued the unblock against that same record. The bank required the phone-panel code and a second fresh confirmation. A separately opened SQLite backup preserves the intermediate block even though the card ended in its initial state. Across four new recordings, all five changes had matching delivered receipts. [Final card review](evidence/voice-latency-round2/cards-otp/review.json)

The browser timer starts at the caller’s last audible 10 ms window and stops at the first rendered audio of the offer or clarifying question. The linked WAV contains the original stereo samples from repeat 2, from one second before each caller finishes to four seconds after the reply starts. One second of silence separates the excerpts. The full recordings preserve every pause. The median per-call time outside the opening model step was 1.48 seconds earlier and 1.49 seconds on the new build. The five fresh confirmations each retained the 1.3-second withdrawal interval. Repeat 2 delivered its receipt on a cached replay. On repeat 3, the caller’s “yes” to the first audible receipt was slower, moving from 4.07 to 5.08 seconds. Model, reasoning effort and grounding changed together. These serial observations cover three repetitions of one synthetic installment opening on one PC. [All turn timings, frame ranges and source hashes](evidence/voice-latency-round2/summary.json)

## Choosing the model profile

In the earlier three installment calls the provider returned its first useful streamed output after 3.312, 2.413 and 2.011 seconds. The model decision finished only 0.16–0.20 seconds later. We focused on reducing the computation before that first output. Pipecat, speech providers, caller WAVs, playback verification and the confirmation withdrawal interval are common to both rounds. The model still receives the authenticated bank catalog and chooses its action. [Earlier timing and traces](CONSENT-AND-LATENCY.md)

The first text panel rotated three profiles through eleven public synthetic scripts. It produced 45 metered requests over 33 assignments. The original GPT-5 nano at low effort passed 10/11. The same snapshot at minimal effort passed 7/11, and GPT-5.4 nano at none passed 9/11. Both fast profiles prepared a purchase from a different merchant when an absent merchant happened to share the date. Neither wrote to the bank. One diagnostic called the dispute tool `open_dispute`, while its real name is `raise_dispute`. The two affected candidates also lacked a caller-supplied reason. The first scores and raw records retain the original diagnostic. [Original scores](evidence/voice-latency-round2/probes/initial/summary.json) · [All 33 decisions](evidence/voice-latency-round2/probes/initial/calls.jsonl)

The revised purchase check tests an explicitly spoken merchant against the verified catalog before accepting the model’s selection. The dispute check requires a reason grounded in the caller’s own words. It can ask for the reason separately. The second text panel added a complete card round trip, a corrected installment offer followed by fresh consent, and a caller-supplied dispute reason. It also added GPT-6 Luna, which OpenAI recommends as the replacement for both earlier models. OpenAI lists 11 December 2026 as the shutdown for GPT-5 nano and 1 April 2027 for GPT-5.4 nano. The dated historical profiles and their recordings remain reproducible offline. [Grounding tests](../tests/test_purchase_grounding.py) · [OpenAI retirement schedule](https://developers.openai.com/api/docs/deprecations)

The selection rule requires all functional controls to pass. On five prespecified actionable openings, the candidate must win the majority of paired full-turn timings, improve the median paired difference by more than 200 ms and by more than 10% of the baseline median. Runtime-only identity refusals do not contribute to that timing. Within this margin the rule prefers the supported replacement. The text panel times the production agent from the caller transcript through its complete reply. It assumes playback in the text harness. The browser comparison separately requires actual receiver audio before reporting an audible improvement. [Selection and scoring code](../tools/voice_latency_probe.py)

| Model | Reasoning effort | Functional cases | Median full opening on five timed cases | Provider requests across 14 cases |
| --- | --- | ---: | ---: | ---: |
| GPT-5 nano | Low | 14/14 | 2.521 s | 24 |
| GPT-5 nano | Minimal | 9/14 | 1.142 s | 26 |
| GPT-5.4 nano | None | 14/14 | 0.894 s | 24 |
| GPT-6 Luna | None | 14/14 | 1.213 s | 25 |

GPT-5.4 nano won all five matched decisions against baseline and four against Luna. Its median paired advantage was 1.626 seconds over the original profile and 319 ms over Luna. On the recorded installment opening itself, GPT-5.4 nano took 842 ms and Luna took 870 ms. The audio assignment therefore uses `gpt-5.4-nano-2026-03-17` at `none` for the entire call. Luna’s evidence here covers the text decision panel. The 56 assignments used 99 metered model requests. [Per-case timings and costs](evidence/voice-latency-round2/probes/grounded/summary.json) · [Raw production-agent decisions](evidence/voice-latency-round2/probes/grounded/calls.jsonl)

After the text panel on revision `de7f0f7`, a regression exposed one additional dispute issue. A model could copy a caller’s standalone date or record identifier verbatim and present it as the dispute reason. The follow-up rejects those attempts and accepts an explanation that mentions a date. The browser recordings and broader smoke comparison use the revision with that follow-up. [Regression coverage](../tests/test_purchase_grounding.py)

The release check alternated the original and selected model across the same ten public smoke scripts on revision `f0858e6`. Both arms ran the complete v1 agent, mock bank and standard task grader. GPT-5.4 nano passed 10/10, including receipt checks. GPT-5 nano at low effort passed 7/10. It missed a required ineligible-card tool call, failed to finish one dispute and missed the final state on one contact update. All 77 provider requests reconciled. Each arm has one draw per script, so this shows what happened on those calls. [Per-arm results](evidence/voice-latency-round2/public-smokes/summary.json) · [All 20 conversations](evidence/voice-latency-round2/public-smokes/calls.jsonl)

## Reproduce locally

Remeasuring the full timing comparison and browsing its historical audio require the archived recordings. The published timing summaries retain the per-call measurements, and the text checks regrade the stored decisions. The last command starts the loopback listening guide. The 2.53-second result above belongs to GPT-5.4 nano. The ordinary live v1 launcher selects GPT-6 Luna on Responses.

```powershell
.\.venv\Scripts\python.exe -m tools.voice_latency_comparison --luna-repair --check
.\.venv\Scripts\python.exe -m tools.voice_latency_comparison --luna-responses --check
.\.venv\Scripts\python.exe web/check_voice_workflows.py --luna-card-check --check docs/evidence/voice-luna-card-check --require-task-pass
.\.venv\Scripts\python.exe -m tools.voice_profile_smokes --check docs/evidence/voice-luna-repair/public-smokes
.\.venv\Scripts\python.exe -m tools.voice_latency_comparison --check
.\.venv\Scripts\python.exe -m tools.voice_latency_probe --check docs/evidence/voice-latency-round2/probes/initial
.\.venv\Scripts\python.exe -m tools.voice_latency_probe --check docs/evidence/voice-latency-round2/probes/grounded
.\.venv\Scripts\python.exe -m tools.voice_profile_smokes --check docs/evidence/voice-latency-round2/public-smokes
.\run.cmd receipts
```

To verify listening in an installed browser, run `web/check_receipt_inspector.py --browser chrome` or `--browser msedge` with the same Python interpreter and built web app. Each check decodes the joined WAV, seeks to 24 before/after turns, plays the second installment pair at its recorded speed and checks the mobile layout.
