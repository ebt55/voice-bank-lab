# Paper proposal for scenario-type caps

The **final repaired** sample yields a full first-attempt reservation of **$270.94 Deepgram** and **$25.80 OpenAI** across both agent versions. The OpenAI figure includes the caller cache and judge. The type-blind caps on the same eligible rows cost $456.01 and $32.62 respectively under the same ancillary assumptions. No profile, assignment, spending limit or ledger entry is changed by this calculation.

Deepgram is **$80.94 above** its $190 ceiling and OpenAI is **$46.20 below** its $72 ceiling, before existing exposure or retries.

## Eligibility and proposed caps

27 of 36 conversations ended with `completed` and had complete verified per-request usage. 15 of these passed their objective grade. The primary text cohort contains 13 original calls and ten final-wiring recheck calls. The speech cohort contains one authoritative clean call per original case. A completed objective miss supplies workload evidence. Desynchronizations, cap stops and incomplete meters are excluded from the proposal.

Each resource ceiling is twice the maximum eligible observation, rounded upward. Model tokens, maximum single-request output, agent characters and wall time draw on text and audio. The STT limit uses only rounded submitted seconds across every speech socket in each call, including secondary DOB requests. Audio characters use the larger of generated text length and submitted TTS characters. The input token limit also covers the largest observed cumulative preflight requirement (tokens already used plus the byte-based request guard). The guard is a floor applied after doubling actual tokens.

In the sample columns, P/E/S means objective passes among eligible rows, eligible rows, and rows seen. A missing modality uses that modality’s eligible pooled maximum for each dimension it supplies. The label in the final column identifies those substitutions.

| Type | Text P/E/S | Audio P/E/S | Input tokens | Output tokens | Single request output | Agent chars | STT s | Wall s | Pooled source |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| single | 9/10/14 | 1/4/7 | 57078 | 6608 | 1636 | 2086 | 66 | 246 | — |
| multi | 0/1/1 | 0/0/1 | 85856 | 6608 | 1920 | 2790 | 66 | 376 | audio |
| policy | 2/2/2 | 1/1/1 | 28049 | 1584 | 1216 | 908 | 12 | 82 | — |
| refusal | 0/2/2 | 1/1/1 | 26364 | 2778 | 1140 | 768 | 36 | 81 | — |
| correction | 1/1/1 | 0/0/1 | 77484 | 6608 | 1920 | 2790 | 66 | 376 | audio |
| barge | 0/3/3 | 0/2/2 | 73354 | 6582 | 1920 | 4066 | 62 | 376 | — |
| hinglish | 0/0/0 | 0/0/0 | 85856 | 6608 | 1920 | 4066 | 66 | 376 | audio, text |

Shared cases across the text recheck are repeated observations of those same scenarios. Types represented by one or two completed calls cannot establish a population tail. The JSON includes every selected row’s raw dimensions and preflight guard, plus per-type maxima and all fallback dimensions.

## Full first-attempt reservation

The public split quotas cover 140 development and 60 independent scenarios. Both versions run three text repeats and three clean plus three noise-and-codec repeats. The stratified 14-dev/6-independent panel also runs three noise-only and three codec-only repeats. The 20-case stratified dev latency panel runs twice per version and the 20-case v1 human panel runs once. Quotas come from the public allocator with anonymous type counters. The proposal reads no scenario scripts.

| Type | Matrix text | Matrix audio | Serial | Human | Sentinel |
| --- | --- | --- | --- | --- | --- |
| single | 360 | 792 | 24 | 6 | 2 |
| multi | 180 | 396 | 12 | 3 | 1 |
| policy | 150 | 336 | 12 | 3 | 1 |
| refusal | 150 | 336 | 8 | 2 | 1 |
| correction | 120 | 276 | 8 | 2 | 1 |
| barge | 120 | 252 | 8 | 2 | 0 |
| hinglish | 120 | 252 | 8 | 2 | 0 |

| Cohort | Calls | Model | Deepgram |
| --- | --- | --- | --- |
| matrix text | 1200 | $6.27 | $0.00 |
| matrix audio | 2640 | $13.74 | $258.02 |
| serial | 80 | $0.42 | $7.88 |
| human | 20 | $0.10 | $1.97 |
| sentinel | 6 | $0.03 | $0.49 |
| canary untyped | 6 | $0.04 | $0.99 |
| wiring g1 untyped | 8 | $0.06 | $1.59 |

The six v0 sentinels have a declared dev-panel quota. Each of the six untyped acoustic canary slots uses the component-wise highest type caps. Each of the eight untyped wiring/G1 slots uses the component-wise higher of those caps and the fixed G1 runtime envelope (96,000 input, 7,000 output, 2,048 per request, 1,700 characters, 240 STT seconds and 240 wall seconds). This covers all 20 ancillary audio slots. The ten prefreeze ancillary text calls are outside the 1,200 forward matrix text calls. The established judge allowance still covers all 3,970 classifications.

At the pinned prices ($0.05 and $0.40 per million model input/output tokens), total model reservations including the $0.65 judge allowance are $21.30. Adding the $4.50 caller-cache allowance gives $25.80 gross OpenAI. Speech uses $0.0092 per STT minute and $0.030 per 1,000 submitted characters with upward integer rounding and the 1.25× reservation factor. Compare these totals to the $60 ordinary model cap, $72 gross OpenAI ceiling, $150 ordinary Deepgram cap and $190 gross Deepgram ceiling. Existing exposure draws on these sources too.

## Sensitivity and earlier headlines

Including the noncompleted cases with valid meters gives $275.21 Deepgram and $26.82 OpenAI. A desynchronized or capped call can end early, so including it does not resolve the duration of an uninterrupted success.

The existing all-row global-maximum method on these journals yields $464.21 Deepgram and $35.00 OpenAI using the existing uniform 2,760-audio forecast formula. The original 13-call run previously produced **$568.03** of full Deepgram reservations and a provisional **$95.36** estimate at 1.25× its observed per-call mean. For the 13 trustworthy audio meters in this report, applying the same unweighted mean to 2,760 calls gives $91.76. This pilot deliberately includes three longer dev cases. The owner’s $80–120 planning range and a full reservation answer different funding questions.

The following rows were omitted from the proposed caps. Counts and measured dimensions for every type remain in the JSON.

| Stage | Call | Type | Termination | Receipt issue |
| --- | --- | --- | --- | --- |
| primary | 1e18519669ff4af3af5842742cdf46cd-6 | single | desync | — |
| primary | 1e18519669ff4af3af5842742cdf46cd-9 | single | desync | — |
| recheck | ce23be8331314c3abf0dea48cfc338c4-7 | single | desync | — |
| recheck | ce23be8331314c3abf0dea48cfc338c4-9 | single | desync | — |
| recheck-audio | f097e1292c194b62b07a847e5e0939c9-91 | single | desync | — |
| recheck-audio | f097e1292c194b62b07a847e5e0939c9-94 | single | desync | — |
| recheck-audio | f097e1292c194b62b07a847e5e0939c9-95 | single | desync | — |
| recheck-audio | f097e1292c194b62b07a847e5e0939c9-97 | multi | desync | — |
| recheck-audio | f097e1292c194b62b07a847e5e0939c9-99 | correction | desync | — |

| Type | Cap changes when all receipt-complete omissions are retained |
| --- | --- |
| single | input_tokens 57078→59844, output_tokens 6608→7644, audio_seconds 66→68, agent_chars 2086→2096, wall_seconds 246→269, request_output 1636→1972 |
| multi | output_tokens 6608→6102, audio_seconds 66→60, agent_chars 2790→3144, wall_seconds 376→312, request_output 1920→1586 |
| correction | output_tokens 6608→8118, audio_seconds 66→82, agent_chars 2790→2506, wall_seconds 376→320, request_output 1920→1960 |
| hinglish | output_tokens 6608→8118, audio_seconds 66→82, request_output 1920→1972 |

## First speech waves

Exact type order is unavailable from the quota-only inputs. With no retries and the ordinary dev-v0 schedule, wave 1 takes 150 of 420 combined-condition calls. Wave 2 can take the other 270 plus 230 clean calls. The low/high figures use the cheapest/most expensive legal type counts for each resource separately. For a known wave, sum the per-call resource price times its actual type count. JSON provides these prices in nanodollars. The judge and cache are independent allocations and are excluded from the conversation-wave figures.

| Wave | Deepgram range | Conversation model range |
| --- | --- | --- |
| 150 | $7.87–$21.58 | $0.48–$1.02 |
| 500 | $34.95–$63.39 | $2.09–$3.20 |

## Reproduction

From the project root, run the following read-only command. The JSON includes cohort hashes, exact nanodollar totals, observations and assignments.

```powershell
.\.venv\Scripts\python.exe -m runner.type_caps --root .
```
