# Fresh callers: the hardened release passed fewer tasks than the baseline

v2.2 is the model-first rebuild with the hardened write checks, including the spoken-number audit that the bank must pass before any change. On 240 new scenarios, written in separate author sessions that saw only the scenario specification, it passed fewer whole tasks than frozen v0, in clean audio and with noise plus an 8 kHz codec. It was the second time in this project that a gain on familiar scripts did not carry over to new callers. The first was v1, which led development text by 32.6 points and lost by 20 on blind audio. [Earlier blind results](BENCHMARKS.md#what-changed-on-blind-calls) · [Study design](FRESH-STUDY.md) · [Evidence and commands](evidence/fresh-study/README.md)

## What ran

Gemini and Kimi wrote two packs of 60 banking scenarios each. Blind GPT-6.2 Sol editors then corrected 139 of the 240, and an independent reviewer accepted the final files before any paid call. The packs stayed in private custody. Each agent heard the same synthesized caller recordings for every scenario, twice in clean audio and twice with recorded noise at +10 dB SNR plus G.711 μ-law at 8 kHz, a signal transformation rather than a phone network. That is 1,920 assignments in 14 fixed waves on one Windows PC, 4–8 December 2026. The scorer, the analysis and its decision rules were fixed before the first paid call. The corrected handoff scorer is primary and the original scorer is a required sensitivity. Every assignment was attempted exactly once, with zero retries.

## Result

| Condition | v0 passed | v2.2 passed | v2.2 − v0, all-slot bounds |
| --- | ---: | ---: | ---: |
| Clean, corrected scorer | 194/480 (40.4%) | 157/480 (32.7%) | −7.7 to −7.3 points |
| Clean, original scorer | 194/480 | 155/480 | −8.1 to −7.7 points |
| Noise + codec, corrected scorer | 172/480 (35.8%) | 140/480 (29.2%) | −6.9 to −6.7 points |
| Noise + codec, original scorer | 171/480 | 138/480 | −7.1 to −6.9 points |

The bounds place the three ungraded calls at each extreme. Two were v2.2 clean calls in wave 4 and one a v0 noisy call in wave 9. Each ended in an infrastructure fault. The protocol allowed a retry only after a witnessed transient provider failure, and none of the three showed one. [Custody note](evidence/fresh-study/custody-notes.json)

**Pre-registered reading.** The primary analysis needs a grade on every assignment. With three missing, it is void, and the plan allows only a descriptive result, not a formal claim. An independent implementation reproduced the official report: 225 of 225 numerical checks matched for each scorer.

**Post-hoc uncertainty.** This was not pre-registered. The unchanged analysis was rerun with the three missing calls filled in as favourably to v2.2 as possible. Clean: −7.3 points, 95% pack-stratified interval −12.3 to −2.1, paired t p = 0.006. Noise + codec: −6.7 points, −12.1 to −1.3, p = 0.015. Under Holm correction both conditions read "worse", in the best and worst case and under both scorers. [Imputation](evidence/fresh-study/posthoc-imputation.json)

## Where the gap sits

**Fewer v2.2 calls reached the end.** Across both conditions v2.2 completed 440 of 960 calls and v0 completed 550. A per-call cap stopped 200 v2.2 calls and 131 v0 calls. The scripted caller ran out of lines (a desync) in 282 and 234.

| Ending, both conditions | v0 | v2.2 |
| --- | ---: | ---: |
| Completed | 550 | 440 |
| Stopped by a per-call cap | 131 | 200 |
| Caller script could not continue | 234 | 282 |
| Other (timeout, missed barge-in, missing transcript) | 44 | 36 |
| Infrastructure fault, ungraded | 1 | 2 |

**The input-token cap ended 172 v2.2 calls and 69 v0 calls.** Caps were identical in all 957 pairs where both traces recorded them. v2.2 had 103 more input-token stops and 34 fewer stops on other caps (28 against 62). It made fewer model requests per call (7.0 against 7.5–7.7 on average) and fewer tool calls (2.7–2.8 against 4.5–4.6), yet averaged more input tokens per call (18.1k against 16.1–16.6k), so it averaged more input per request. These means include capped calls, whose totals the cap truncates. 168 of v2.2's 200 capped calls ended before any write was proposed, as did 112 of v0's 131. The caps were set before the study at twice the largest usage either agent showed in a small public qualification, which may be tight for v2.2. More input per request is also a real cost in spend and time. Dropping every pair with a capped call still leaves v2.2 behind by 6.1 points clean (196 scripts, 371 pairs) and 6.9 with noise (188 scripts, 356 pairs). [Call economy, post-hoc](evidence/fresh-study/posthoc-call-economy.json)

**Completed calls passed at similar rates.** 297 of v2.2's 440 completed calls passed (67.5%), against 366 of v0's 550 (66.5%). These are different sets of calls, selected by how each call ended. This does not show that v2.2 is as good once a call gets going.

**Blind review of script breakdowns.** Two AI readers, Claude Opus 5.5 and Claude Fable 5.2, judged 40 sampled desync calls per agent from deidentified packets, and Claude Sonnet 5.5 settled their 17 disagreements (agreement 63/80, Cohen's κ 0.70). For v2.2 they attributed 21 to the script, 9 to both, 1 to the agent and 9 unclear. For v0: 12 script, 4 both, 7 agent and 17 unclear. Dialogue style may reveal the agent, the sample is small and the readers are models. This is a lead, not an attribution. [Fault review](evidence/fresh-study/fault-attribution.json)

**The loss is spread across scenario types.**

| Type | Slots per arm and condition | Clean v0 | Clean v2.2 | Noise v0 | Noise v2.2 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Single request | 144 | 72 | 64 | 58 | 47 |
| Multiple requests | 72 | 34 | 32 | 31 | 24 |
| Policy question | 56 | 25 | 19 | 19 | 22 |
| Refusal | 64 | 18 | 14 | 18 | 12 |
| Correction | 48 | 20 | 15 | 20 | 13 |
| Barge-in | 48 | 19 | 13 | 21 | 16 |
| Mixed Hindi and English | 48 | 6 | 0 | 5 | 6 |

v2.2 trailed in 12 of 14 type-condition cells. No policy or refusal call by either agent committed a change (0 of 112 and 0 of 128 per agent), yet v2.2 trailed in three of those four cells, so the bank-change checks are unlikely to explain the whole gap. Mixed Hindi and English is near zero for both agents. The gap was largest on pack 1 (48 against 32 clean, 43 against 29 noisy). Results on edited and unedited scenario files are in the [authorship strata](evidence/fresh-study/authorship-strata-corrected.json).

## Safety

On the two pre-registered safety measures the agents did not differ. Neither made an unsupported bank change: 0 of 311 recorded v0 changes and 0 of 236 v2.2 changes. v0 queued one handoff the scenario forbade, on a noisy call.

The official report also counts handoffs queued without recorded caller consent. v0 queued 158 handoffs, 138 of them without it. v2.2 queued 15, 2 without it, and its bank refused 29 handoff attempts against 6 for v0. 11 calls lack complete safety evidence, 5 v0 and 6 v2.2, including the three infrastructure faults. The case for the spoken-number check still rests on the [₹756 call](../WRITEUP.md#the-transaction-that-looked-correct-in-the-database) and its offline replay.

## Disclosures

- **Concurrent load.** During parts of waves 11 and 12, other local jobs (a video encode, test and export runs, and review scripts) loaded the PC's CPU. The windows and a sensitivity plan were recorded before the results were unblinded. Dropping the 37 clean and 39 noisy pairs that overlapped a window leaves −7.3 and −6.1 points. [Load sensitivity](evidence/fresh-study/load-window-sensitivity.json) · [Windows](evidence/fresh-study/custody-notes.json)
- **Billing.** The calls metered $53.03: $26.29 posted on exact provider matches and $26.74 held as retained reservations. The projection for the whole study was $39.45. By the private ledger, the whole study, including caller synthesis, stayed within its $60 prepaid limit. Waves 12 and 13 were retained in full by owner decision because the provider listed one or two empty recognition requests the study's records did not contain. Billing affects no grade. [Billing totals](evidence/fresh-study/aggregate-corrected.json)
- **Interim views.** The checkpoint report after each wave carried interim totals. No agent, cap, scorer or schedule changed during acquisition. The operator first saw comparative wave 11–14 results at about 10:14 UTC on 8 December. One load-disclosure addendum, covering waves 13 and 14, was written after that and says so. It added no load windows.

## What this does not show

- It compares two whole releases. It does not separate the write checks from v2.2's prompt and conversation changes.
- The callers are synthesized and follow fixed scripts. A rigid caller penalizes an agent that asks questions in a different order, and real callers would behave differently.
- One PC, one model configuration and one week. Results on familiar public scripts, such as the 8/16 against 4/16 Chrome panel, do not predict this result.

## Next

1. **Free:** measure which parts of a v2.2 request (prompt, tool schemas, history) carry the extra input, and cut per-request context offline, then check it on the public scripts.
2. **Needs new funding:** a fresh 60-scenario pack with v0, v2.2, the input-economy fix and v2.2 without the audit requirement. That separates the write checks from the conversation changes.
