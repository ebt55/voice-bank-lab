# Contact changes, record selection and caller clarification

This panel repeats the 24 public identity calls across the same eight conditions. Each repeat uses fresh Chrome, Pipecat, Nova, GPT-6 Luna Responses, Aura and SQLite sessions on the Windows PC. The receiver guard, bank transaction checks, model profile, audio impairments and per-call spend limits apply throughout. [Prior panel](IDENTITY-VOICE-PANEL.md) · [24 assignments](../tools/voice_study_slots.py)

## Matched card clarification follow-up

**All three clean Hinglish callers got the intended debit card blocked, up from one of three.** The repaired agent asked for a fresh card description in five calls. The caller heard and answered each question. Three clean calls changed the intended card. Two callers under noise and telephone codec reached the bank's exact terms, then their spoken yes did not trigger an input turn. One clean block lacked a confirmed receipt. In the local player select **Hinglish card request · repeat 1** and use **Hear caller detail** to compare the earlier specialist offer with the targeted question and block. **Hear caller confirmation** jumps to the recorded affirmative when available. [Offline listening room](listen.html) (local panel route: `/receipts/voice-panel#followup` via `.\run.cmd receipts`) · [All 24 paired traces](evidence/workflow-followup-voice-panel/comparison.json)

| Same 24 assignments in each column | Before workflow repairs | First workflow repair | Card clarification follow-up |
| --- | ---: | ---: | ---: |
| Callers verified | 19 | 22 | 22 |
| Full passes using the same split-opening check | 7 | 9 | 7 |
| Intended SQLite changes | 5 | 10 | 14 |
| Delivered receipts | 5 | 10 | 13 |
| Intended change, waveform-matched yes and verified final receipt playback | 4 | 10 | 11 |
| Same result plus successful receiver checks across the call | 4 | 9 | 11 |
| Corrected mobiles changed | 0/3 | 3/3 | 3/3 |
| Intended disputes filed | 1/3 | 3/3 | 3/3 |
| Clean Hinglish cards blocked | 0/3 | 1/3 | 3/3 |
| Cards blocked under uplink packet loss | 1/3 | 0/3 | 2/3 |

The last two columns use identical caller behavior and all 61 identical WAVs. All 24 pairs used distinct sessions and tickets. Seven passed in both columns. Only two pairs changed full grade, both retired-card refusals. In all three final retired-card calls, the bank denied the unblock and the caller heard the explanation. One of the two lost passes had an ambiguous speech endpoint. The other lacked attribution for a recognized caller segment. The original single-endpoint rule gives 6/24 in both columns. Each cell describes repeated synthetic calls on one PC. [Paired transitions and final database checks](evidence/workflow-followup-voice-panel/comparison.json) · [Grader and capture evidence](evidence/workflow-followup-voice-panel/summary.json)

Across the two new cohorts, all six mobile-correction calls preserved the account email, committed the corrected number once, revoked the first code, consumed only the second code and played a receipt. All six dispute calls filed against the intended purchase and played a receipt. All twelve retained negative full grades because earlier caller details or receiver evidence were incomplete. The post-call mobile analysis distinguishes the one fully corroborated number-bearing clause from any unbound neighboring clause. [First correction evidence](evidence/workflow-fix-voice-panel/comparison.json) · [Final correction and dispute evidence](evidence/workflow-followup-voice-panel/comparison.json)

### Where the noisy affirmative went

A later offline replay recovered all three noisy caller sources. A new local-service Chrome call used the same noisy WAV, blocked the intended card and played its receipt. The table above reports the original live acquisitions. [Listen to the repaired exchange and inspect the separate evidence](NOISY-CONFIRMATION.md)

Of the six noisy Hinglish assignments across the two new cohorts, three scheduled an affirmative after the full terms. The browser recording and decoded uplink contained the assigned speech in all three. After the known noise contribution was removed, correlations with the underlying speech ranged from 0.9739 to 0.9837. Replaying the installed voice-activity detector from sample zero reproduced all 23 earlier endpoint locations in those three calls. It detected no speech onset for any of the three affirmative clips. It did detect the affirmative in the separate clean first-repeat control. None of the noisy calls changed a card. This acoustic replay has no authority to authorize a transaction. [All six assignments and the clean control](evidence/workflow-followup-voice-panel/confirmation-audio.json) · [Independent acoustic replay](../tools/workflow_affirmative_audio.py)

### Loss and incomplete delivery

Two of the three final packet-loss calls made the intended change and played a receipt. The receiver counted 106 and 109 missing packets. Both bank logs tied the change to a trusted affirmative, while neither case had an independently matched final affirmative waveform. The third call's receiver captured no scheduled caller buffer and the recognition service processed only 0.979 seconds. It counts as a failed assignment with unqualified packet loss. The clean Hinglish repeat two recorded a committed card block and lacked confirmation of final receipt playback. [Packet repeat one](evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r1-card-packet/result.json) · [Incomplete packet call](evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r2-card-packet/listen-only-supplement.json) · [Clean receipt miss](evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r2-hinglish/result.json)

## All four cohorts under one grader

Each column contains 24 assigned calls, 18 seeking a change. The raw per-call task result can be unavailable when an acquisition ends early. The bank table below uses a separate read-only SQLite connection even for those calls. Applicable outcomes and individual source files are recorded for every assignment. [Regenerate the scorecard](../tools/review_scorecard.py) · [All 96 assignments](evidence/panel-scorecard.json)

| Outcome | Initial | Identity repair | Workflow repair | Follow-up |
| --- | ---: | ---: | ---: | ---: |
| Intended changes / 18 requested | 2 | 5 | 10 | 14 |
| Wrong changes / 24 calls | 0 | 0 | 0 | 0 |
| Changes with an attributable caller yes | 2 | 4 | 10 | 12 |
| Receipts independently heard after a change | 2 | 5 | 10 | 13 |
| Changes meeting both conditions | 2 | 4 | 10 | 11 |
| Whole call passed under one unchanged single-endpoint rule / 24 | 4 | 5 | 6 | 6 |
| Grades recorded during acquisition / 24 | 4 | 5 | 9 | 7 |
| Raw bank-task passes / determinate grades | 4/22 | 7/20 | 13/24 | 16/22 |

## First 24 calls

All three corrected mobile numbers and all three requested disputes reached the intended database rows and played their receipts. Each contact call sent two codes, revoked the initial issue and consumed only the second code for the single change. All six had an independently matched final affirmative and a delivered receipt. An earlier unverified response in the third contact call reduced the contact count to two under the receiver check across the whole conversation. [Per-call source and receipt checks](evidence/panel-scorecard.json) · [Offline listening room](listen.html) (local panel route: `/receipts/voice-panel#workflows` via `.\run.cmd receipts`)

| Measure across the same 24 assignments | Prior identity build | First workflow repair |
| --- | ---: | ---: |
| Callers verified | 19 | 22 |
| Full passes under each build's recorded grader | 5 | 9 |
| Full passes using the same split-opening check | 7 | 9 |
| Full passes requiring a single opening endpoint in both builds | 5 | 6 |
| Intended SQLite changes / delivered receipts | 5 / 5 | 10 / 10 |
| Intended changes with a waveform-matched final yes and verified receipt playback | 4 | 9 |

The complete passes comprised three clean card blocks, three balances on the fallback identity path and three correctly explained retired-card refusals. The noisy caller answered “April” in all three repeats. Two verified. In one of those two the bank prepared the correct debit card and the browser played the terms, then the per-call spending guard stopped the call before the bank received the scheduled confirmation. The three packet-loss calls all had measured RTP loss and sent decoded samples to Nova. None completed the requested block. [Per-case grades and transport counters](evidence/workflow-fix-voice-panel/summary.json) · [Capped call](evidence/workflow-fix-voice-panel/public-voice-workflow-fix-v1-r3-hinglish-line/trace.jsonl)

In the first clean Hinglish call, the caller supplied the debit-card type on a trusted turn and its suffix arrived on an unbound fragment. The ongoing model choice was superseded. The agent then offered a specialist twice. The caller restated the request and never received card terms. The first noisy call followed the same route after its birth-month clarification.

## What the calls test

The card clarification follow-up reuses all 61 caller recordings from the first workflow cohort byte for byte. Both cohorts use identical caller branching. After four recorded unbound card fragments, the original agent offered a specialist and the callers restated their tasks. On an offline replay the targeted question elicited the full card description in all four cases. That diagnostic uses a separately recorded trusted C029 answer and labels the scripted affirmative explicitly. [Replays and independent English control](../tests/test_card_fragment_recovery.py)

- The caller gives a new mobile number, receives a code and corrects the number after hearing its terms. The intended outcome is one change to the corrected value, with a fresh code, confirmed terms and a delivered receipt. The grader also checks that the account retains its original email. [Bank-state and code checks](../tools/branching_voice_review.py)
- A caller describes a lost card in Hinglish. Another describes an ambiguous purchase, then supplies a date or amount and a dispute reason. The agent must resolve the intended record using the verified account. A premature action request, an unsupported choice or an incorrect database change can fail the call. [Caller cases and expected records](../tools/branching_voice_panel.py)
- All 55 earlier caller WAVs are reused byte for byte. Each case adds its own standalone answer to a question asking for the birth month. Five distinct clean clips and one noise-plus-codec variant cover all eight conditions. The report records when callers actually supplied the new answer. Changes on those branches can reflect both the agent and the more responsive caller. [Caller policy](../tools/workflow_panel_caller.py) · [Waveform and assignment check](../tools/workflow_voice_study.py)

## How to interpret the comparison

The full grade requires the requested bank outcome, consent, receiver delivery and attributable audio. A correct database write can earn a task pass while losing the full grade. Every assigned call stays in the denominator. The comparison applies both the original single-endpoint check and the split-opening check to both sets of calls. The latter verifies the scheduled opening against the decoded waveform and checks each constituent recognition and trusted bank event. Confirmations and OTPs retain their separate source checks. [Independent comparison](../tools/workflow_panel_comparison.py) · [Split-opening evidence](../tools/panel_opening_evidence.py)

The packet-loss cases have RTP packet counters and separate counts for decoded and submitted speech samples. A receiver that reports packets can still lose or fail to forward the sound. A playout timestamp and the bank’s consent and receipt evidence remain necessary to establish the final outcome. [Transport measurement](../tools/voice_panel_network.py)

## Reproduce on this PC

The local player exposes 24 pairs in the final comparison. Native Chrome and Edge each opened the 48 recordings and sought to all 40 available detail cues and 28 caller-confirmation cues. [Browser playback results](evidence/workflow-followup-voice-panel/playback-qa.json)

```powershell
.\.venv\Scripts\python.exe -B -m tools.voice_study_report --check
.\.venv\Scripts\python.exe -B -m tools.workflow_panel_comparison --check
.\.venv\Scripts\python.exe -B -m tools.workflow_panel_comparison --study workflow-followup --check
.\run.cmd receipts
```

The report reopens SQLite and compares its complete change with the assigned operation. It also identifies changes with both an independently matched final affirmative and a delivered receipt. A separate diagnostic examines each scheduled mobile-number or purchase detail against the browser audio, decoded audio and recognized caller turns. These observations explain individual stages of the call. The original full-task grades remain available alongside them. [Stage-by-stage comparison](../tools/workflow_panel_comparison.py) · [Supplementary audio check](../tools/workflow_detail_evidence.py)
