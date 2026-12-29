# Documentation

Start with the first table. The other sections are reference material and dated study reports.

## Start here

| Document | What it answers |
| --- | --- |
| [Front page](../README.md) | The short version: one failure anyone can hear, the main result and how to run it |
| [Results, checks and limits in full](OVERVIEW.md) | Every table and caveat of the study, what blocks a write, the architecture and all limits |
| [Benchmarks and disclosures](BENCHMARKS.md) | Every measured cohort with its code version, denominator, uncertainty and caveats |
| [Result register](../CLAIMS.md) | Each featured finding with its population and the artifact a reviewer can check |
| [Failure evidence](FAILURES.md) | Failure classes from public and development calls, open ones included, and how each is reproduced |
| [Verify locally](VERIFICATION.md) | Installation, offline checks and which recordings the compact public checkout includes |
| [Engineering postmortem](../WRITEUP.md) | Why the development winner lost on independently written callers, and what changed |
| [4 December release checks](evidence/release-qualification/README.md) | The eight-workflow Chrome panel, live text checks and direct-audio calibration for the released v2.2 |

## How the agent works

| Document | Topic |
| --- | --- |
| [Transactional voice guardrails](../tx_voice/README.md) | Spoken-number audit, playback acknowledgement, consent hold and currency rendering |
| [Bank rules](../bank/RULES.md) | What the model is told about verification, record selection, codes and commits |
| [Voice cascade and offline checks](VOICE-PIPELINE.md) | The Pipecat frame pipeline from microphone to synthesized reply |
| [Local browser voice server](VOICE-SERVER.md) | The loopback server, browser app and live microphone sessions |
| [Spoken transaction receipts](SPOKEN-TRANSACTIONS.md) | How an accepted change becomes a receipt the caller can check |
| [Recorded transaction spans](TRANSACTION-TELEMETRY.md) | OpenTelemetry spans beside the SQLite changes |
| [Caller audio conditions](AUDIO.md) | Noise at +10 dB SNR, the 8 kHz G.711 μ-law codec and the audio cache |
| [Native Windows WebRTC probe](WEBRTC-PROBE.md) | Transport check between the browser and the Python process |
| [Architecture decision record](DESIGN.md) | Dated design decisions, including the cascade and the study designs |

## How the tests and studies run

| Document | Topic |
| --- | --- |
| [Scenario specification](../battery/SCENARIO-SPEC.md) | How branching caller scripts are written and graded |
| [Freeze record](../battery/FREEZE.md) | Which policies were frozen, when, and what the builders had seen |
| [Fresh-caller results](FRESH-RESULTS.md) | v2.2 against frozen v0 on 1,920 fresh calls: the result, where the gap sits and what it does not show |
| [Rerun with larger caps, stopped](FRESH-RERUN.md) | The plan for rerunning the same 240 scenarios with larger per-call caps, locked privately on 9 December, and where the run stopped |
| [Fresh-caller evidence](evidence/fresh-study/README.md) | Anonymous slots, both scorers' aggregates, the independent check and the post-hoc files, with commands |
| [Independent caller comparison](FRESH-STUDY.md) | How the 1,920-assignment fresh-caller study was authored, qualified, run and reported |
| [Call budget](COST.md) | Funding limits, reservations and settled costs |
| [Measured speech billing](MEASURED-WAVES.md) | How measured waves reserve, settle and reconcile provider charges |
| [Operating the Windows study](OPERATOR.md) | Local operator commands for the measured runs |
| [Pipecat Evals smoke replay](PIPECAT-EVALS.md) | Exporting smoke fixtures to Pipecat's scenario format |
| [Figures](figures/README.md) and [film notes](media/README.md) | How the figures and the walkthrough were made, and which calls they show |

## Dated study reports

| Document | Topic |
| --- | --- |
| [Interrupting a spoken proposal](OVERLAP-STOP.md) | How long old-offer audio continued after a barge-in, before and after the receiver change |
| [Time to a useful bank reply](VOICE-RESPONSE-TIME.md) | Earlier latency comparisons across model profiles |
| [Consent, response time and a full card call](CONSENT-AND-LATENCY.md) | An earlier four-call timing comparison and a card block and unblock |
| [When receiver evidence changes a bank decision](DELIVERY-COMPARISON.md) | Clipped offers that the sender-only policy would have accepted |
| [A Chrome call with live speech services](LIVE-SPEECH-RECEIPT.md) | An installment call through live recognition and synthesis |
| [Recovering a committed spoken receipt](RECEIPT-RENDER-RECOVERY.md) | Receipt playback after a rejected acknowledgement |
| [Recovering a caller's yes on a noisy line](NOISY-CONFIRMATION.md) | Missed speech onsets on noisy affirmatives and the repair |
| [Caller identity on matched voice calls](IDENTITY-VOICE-PANEL.md) | Verification grounded in the caller's own turns |
| [Contact changes and record selection](WORKFLOW-VOICE-PANEL.md) | Contact changes, record selection and caller clarification on the 24 public identity calls |
| [Branching callers and receiver authorization](BRANCHING-VOICE-STUDY.md) | What the receiver guard changed on branching calls |
| [Model-driven consent in a browser call](DUPLEX-MODEL-PILOT.md) | Two decision models with shared speech adapters |
| [Conversation logic after transcription](LOGIC-QA.md) | Text reproductions of logic failures seen in voice calls |
| [Review repairs and qualification](REVIEW-RESULTS.md) | Matched text and voice results after the review repairs |
| [Changes after the v0 text baseline](V0-CHANGES.md) | Dated change log for the shared runtime and policies |

## Project history

| Document | Topic |
| --- | --- |
| [Status record](../STATUS.md) | Dated milestones and release checks |
| [Release and provenance](PUBLIC-RELEASE-PLAN.md) | How the clean public export is built and verified |
| [M0 evidence and decisions](history/M0-CHECKS.md) | Documentation checks from 19 November 2026 |
| [Development caller review](history/DEV-READ.md) | The fixed 20-file development sample |
| [Earlier reviewer guide](history/REVIEWER-HANDOFF.md) | The reviewer entry points before this index |
