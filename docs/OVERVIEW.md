# Results, checks and limits in full

The [front page](../README.md) gives the short version. This page keeps the details, the tables and the main caveats.

## Fresh callers: the hardened release passed fewer tasks, under caps tighter than intended

v2.2 (`503ee5aa…`) is the model-first rebuild with the hardened write checks. Both versions ran the spoken-number audit and refused a change when the numbers differed; v2.2's bank also refuses one when the audit is missing. v2.2 met frozen v0 on 240 new scenarios that Gemini and Kimi wrote in separate sessions given only the scenario specification, with blind GPT-6.2 Sol editors correcting 139 of them. The packs stayed in private custody. That is 1,920 calls with synthesized callers, each attempted once, in clean audio and with noise plus an 8 kHz codec.

| Calls | Frozen v0 | v2.2 |
| --- | ---: | ---: |
| Passed, clean (of 480) | **194** | **157** |
| Passed, noise plus codec (of 480) | **172** | **140** |
| Reached the end (of 960) | 550 | 440 |
| Stopped by a per-call cap (of 960) | 131 | 200 |
| Unsupported bank changes | 0 of 311 | 0 of 236 |
| Handoffs queued without recorded caller consent | 138 of 158 | 2 of 15 |

Eleven calls, 5 v0 and 6 v2.2, lack complete evidence on bank changes and handoffs, so the last two rows do not fully cover them.

Fewer v2.2 calls reached the end. The per-call input-token cap ended 172 v2.2 calls and 69 v0 calls, and 168 of v2.2's 200 capped calls stopped before any write was proposed.

**The input caps were tighter than this project first reported.** Before each model request the runner adds the call's actual input so far to a pessimistic byte-length estimate of the next request, and stops the call if the sum passes the cap. In the study's own traces, v2.2's input-cap stops on policy questions came when its actual input was a median 21% of the nominal cap. Each cap was the largest of the earlier cap, twice the largest actual input in completed rehearsal calls, and the largest pre-request estimate seen. For policy and refusal scenarios that left v2.2 no room over its longest rehearsal estimate, against 14% and 8% for v0. So the size of the gap is uncertain.

**The caps do not account for all of the gap.** In barge-in, correction, mixed Hindi and English, and multiple-request scenarios a cap stopped only 2 v0 and 4 v2.2 calls, yet v2.2 passed 119 of 430 graded calls there and v0 passed 156 of 432. That is 37 of the 69-pass deficit. The split by scenario type was made after the results were seen, and these counts are descriptive. Dropping every pair with a capped call still leaves v2.2 behind by 6.1 points clean and 6.9 with noise, but that subset is selected by how calls ended. [Cap stops by type](evidence/fresh-study/posthoc-cap-stops.json) · [Cap room by type](evidence/fresh-study/cap-headroom.json)

**The rerun with larger caps did not finish.** Its plan was locked privately on 9 December, before any rerun call, and is first published here. It stopped in its ninth of 14 waves when a project credential expired. 1,115 of its 1,920 assignments were attempted. The other 805 were never run or have no usable outcome. Those two counts come from a private ledger, so they cannot be checked from this repository. No comparative result has been read or reported, and whether the partial run will be analysed is undecided. [What was planned and where it stopped](FRESH-RERUN.md)

Three calls ended in infrastructure faults and stay ungraded. That voids the pre-registered endpoint, so these counts are descriptive. Filling the three gaps in v2.2's favour still puts it 7.3 points behind clean (95% interval −12.3 to −2.1) and 6.7 behind with noise (−12.1 to −1.3).

A pass needs the right database state, tool calls and consent, and 234 v0 and 282 v2.2 calls ended when the scripted caller could not continue. The study compares whole releases. It does not show whether the write checks or the conversation changes cost those calls. Separating them needs an ablation on a new pack, which has not been run. [Results, scorers and caveats](FRESH-RESULTS.md) · [Evidence and commands](evidence/fresh-study/README.md)

## What blocks a write

The model proposes and the bank decides. A change commits only when all five hold.

1. **The bank wrote the terms.** The model can only ask the bank to prepare a change for a verified caller. The bank's tools check eligibility and author the exact read-back.
2. **The spoken numbers match.** A local CPU Whisper recognizer transcribes the outgoing agent audio and checks amounts, dates, terms and identifiers against the bank's terms. A missing, failed or unfinished audit voids the proposal. The audit deadline is 8 s.
3. **The whole offer played.** The browser acknowledges completed playback. An interrupted proposal needs its own completed read-back and a fresh yes.
4. **The caller said yes afterwards.** Only a fresh affirmative to the completed read-back counts. The voice path then holds for 1.0 s plus 0.3 s of onset allowance, and a new onset, a question or a withdrawal stops the commit.
5. **One code, one change.** Card unblocks and contact changes need a verified simulated one-time code, which covers one committed change. SQLite records the change and its receipt together.

[Voice transaction layer](../tx_voice/README.md) · [Bank rules](../bank/RULES.md) · [Interruption study](OVERLAP-STOP.md) · [Identity and consent review](BENCHMARKS.md#identity-and-consent-review)

## From microphone to receipt

![A browser call through speech recognition, the model, bank tools and SQLite, with separate checks on the spoken terms, playback and consent.](figures/bank-architecture.png)

The Next.js call page sends microphone audio to a local Python server over Pipecat SmallWebRTC. Deepgram Nova-3 transcribes the caller, OpenAI GPT-6 Luna selects bank tools, and Deepgram Aura-2 voices the reply. Keeping these stages separate lets a reviewer see the transcript, the tool decision, the exact proposed terms, the synthesized audio, the playback event and the resulting database state for each turn. [Call page](../web/app/call/page.tsx) · [Voice pipeline](../tx_voice/README.md) · [Design decision](DESIGN.md)

In the card call heard in the film, the customer chose card **9032** from two active cards and confirmed a block. After finding it, they supplied a simulated one-time code and confirmed an unblock. Two browser receipts and mid-call and final SQLite snapshots show both changes. The other card stayed active. [Card evidence](evidence/voice-luna-card-check/review.json) · [Film and recording sources](media/README.md)

The walkthrough below was recorded before the fresh-caller study. It is edited from separate earlier runs, including v1 calls, rather than one v2.2 call. [Film notes](media/README.md)

[![Five-minute walkthrough: a card block and unblock, a purchase dispute and the checks behind each call](media/walkthrough-cover.jpg)](media/bank-walkthrough.mp4)

[Download the MP4 (19 MB)](https://raw.githubusercontent.com/ebt55/voice-bank-lab/main/docs/media/bank-walkthrough.mp4) · [English captions](media/bank-walkthrough.en.srt) · [Run it locally](../README.md#run-it-locally) · [All documentation](README.md)

## v2.2 on familiar public scripts

Before the fresh study, v2.2 looked better than v0 on scripts the team had seen. These rows use the released code and calls run one at a time on one Windows PC, with synthesized callers for the voice rows. They did not predict the fresh result.

| Check | Result | Evidence |
| --- | --- | --- |
| Eight banking workflows in Chrome, clean and with noise plus codec | v2.2 passed **8/16** matched trials and v0 **4/16** (4/16 and 2/16 before a documented caller-label correction). | [48-call panel](evidence/release-qualification/README.md#the-eight-workflow-browser-panel) |
| Unwanted account changes in that panel | The graders assessed 24 writes, 18 by v2.2 and 6 by v0, and flagged **0**. | [Per-call records](evidence/release-qualification/browser-balanced.json) |
| Time to the first audible reply | v2.2: **3.68 s median, 5.56 s p95** on 32/32 openings. v0: 4.67 s and 9.12 s on 15/16. On the 15 openings with usable timing for both agents, the medians were 3.32 s and 4.67 s. v2.2 stage medians: 1.12 s from the caller stopping to the final transcript, 2.31 s for the model and bank decision, 0.09 s to the first synthesized audio and 0.31 s of browser playout. | [Timing and clocks](BENCHMARKS.md#time-to-first-audible-reply) |
| Ten public text scripts | **9/10** passed, and all ten ended normally. | [Per-call records](evidence/release-qualification/corrected-text.json) |

## Earlier blind callers: frozen v1 and v2

Before v2.2, two frozen policies met 60 independently written scenarios, three repeats per arm, in clean audio and with background noise plus an 8 kHz telephone codec.

| Comparison | Baseline v0 | Compared policy | Holm-adjusted p |
| --- | ---: | ---: | ---: |
| v1, the public text winner (+32.6 points there), clean | 81/180 | 45/180 | 0.004 |
| v1, noise plus codec | 65/180 | 23/180 | 0.0002 |
| Frozen v2, the model-first rebuild, clean | 82/180 | 96/180 | 0.141 |
| Frozen v2, noise plus codec | 64/180 | 79/180 | 0.141 |

The policy that won the development tests lost on blind audio. Frozen v2 passed 14 more clean and 15 more noisy calls than v0, but neither difference survives correction (Holm-adjusted p = 0.141 for both). Its builders had also seen the first wave's totals by scenario type before the second wave reused the same pack. It passed 6/24 refusals clean and 5/24 noisy, and 3/18 mixed Hindi and English calls in each condition. [Intervals and caveats](BENCHMARKS.md#what-changed-on-blind-calls) · [Results by case type](evidence/heldout-v0-v2-aggregate.json) · [Postmortem](../WRITEUP.md)

## Limits

- **Simulated identity.** The bank trusts caller ID. A registered caller verifies with a date of birth, and other callers add a name and the last four digits of their mobile. Codes appear in an on-page phone panel. A real bank needs independent identity and fraud controls.
- **Synthetic callers on one PC.** Measured calls use synthesized voices following scripted branches. Human development calls in late November are described in the failure log and change notes, separately from the synthetic results. The noisy condition mixes recorded noise at +10 dB SNR and applies an 8 kHz G.711 μ-law codec as a signal transformation, not a phone network.
- **What the audit cannot hear.** It checks numbers, dates, terms and identifiers. Action polarity (block versus unblock), merchant names and what a listener understood are outside it. Without blinded listening labels, its false-accept and false-reject rates are unmeasured.
- **Familiar scripts mislead.** Twice a gain on scripts the team had seen reversed on new callers: v1 after development text, and v2.2 after the 16-trial Chrome panel. The second comparison is not like for like. The panel allowed every call 96,000 input tokens and none of its calls hit a limit. The fresh study allowed 23,375 to 93,946 by scenario type, and its caps stopped 331 calls.
- **Rigid scripted callers.** A scripted caller ends the call when the agent asks something its script cannot answer. On fresh callers that ended 234 v0 and 282 v2.2 calls. A blind review of 40 per agent leaned towards the scripts for v2.2, but it used AI readers and a small sample.
- **A closed list of yeses.** The bank accepts a fixed set of normalized affirmatives such as "yes", "go ahead", "yes I confirm" and "haan ji". "Yeah", "correct" or "yes, block it" do not count, and the agent must read the terms again. The scenario specification limits scripted callers to that list, so the tests do not measure how often natural phrasing fails.
- **Hard cases stay hard.** In the v2.2 panel neither agent passed a dispute, contact-correction, mixed Hindi and English or retired-card refusal trial (v2.2 0/16, v0 0/8). [Failure classes](FAILURES.md)

## How the tests work

The original battery has 140 development scenarios and 60 independently authored scenarios. Scripts can clarify an ambiguous record, withdraw consent or interrupt a read-back. Each run starts with a fresh database. The grader checks the final account state, required tools, forbidden attempts and the confirmation attached to each change. The perfect control passed **140/140** development scripts. Inactivity passed **0/96** requiring a change. [Caller spec](../battery/SCENARIO-SPEC.md) · [Grader](../battery/grader/) · [Control results](evidence/logic-preflight/offline/README.md)

Run `.\run.cmd review` for the offline checks. It has 33 groups, including the Python suite, browser tests and evidence replays. In the compact public checkout, 17 groups need private bulk recordings or acquisition history and report as skipped, and the other 16 run. Public CI on Windows and Ubuntu installs the voice dependencies and fails if a required voice test is skipped. In the public checkout it leaves out 40 test modules that need private recordings or the private archive, including the consent-ordering and receipt-replay suites, and lists them when it starts. No CI job calls a paid provider. [Verification guide](VERIFICATION.md) · [Result register](../CLAIMS.md) · [Engineering postmortem](../WRITEUP.md)
