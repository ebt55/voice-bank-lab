# Voice Agent Battery

Call a simulated Indian retail bank from a browser. Its voice agent can check a balance, block a card, open a dispute or put a purchase on installments. It operates on **50 fictional customers** with their own cards, purchases and plans. A companion test runner places calls, records what played and checks what changed in the bank.

[Watch the five-minute product walkthrough](docs/media/bank-walkthrough.mp4) · [English captions](docs/media/bank-walkthrough.en.srt) · [Run it locally](#run-it-locally) · [Call recordings and sources](docs/media/README.md)

[![An actual Chrome run of the v1 offline card-unblock fixture. The browser shows the simulated code, caller approval and the resulting SQLite change.](docs/figures/bank-call-demo.gif)](docs/media/bank-walkthrough.mp4)

## One card, two receipts

In the original Chrome call heard in the film, a synthetic customer had two active credit cards. The agent asked which one to block. The caller chose **9032** and confirmed. When they found the card in a jacket, they read a code from the simulated phone and confirmed the unblock. A mid-call SQLite snapshot shows 9032 blocked and the other card active. At hangup, both cards were active and the browser had played two distinct receipts. [Follow the recorded call](docs/VOICE-RESPONSE-TIME.md#independent-card-follow-up) · [Inspect the database regrade](docs/evidence/voice-luna-card-check/review.json)

| What a caller can do | What the bank requires |
| --- | --- |
| Ask for a balance or a policy | Verify identity for balances. Look up public questions in the bank's policy documents. |
| Block or unblock a card, update an email or mobile number | Check the target. Unblocking and contact changes also require a one-time code. |
| Dispute a charge, convert a purchase to installments, pay off a plan early | Match the right record. Ask for a distinguishing detail when several fit, and a reason for a dispute. |
| Correct or cancel a request, ask for a specialist | Read back changed terms and get fresh consent. Queue a simulated handoff only when requested or accepted. |

The simulator trusts caller ID. A registered caller verifies with a date of birth. Other callers also supply their full name and the last four digits of their registered mobile. The one-time code appears in the simulated phone panel. These choices let you exercise the call flow locally. A real bank would need independent identity and fraud controls. [Bank rules](bank/RULES.md) · [Tool definitions](bank/tools.py) · [Identity and consent checks](docs/BENCHMARKS.md#identity-and-consent-review)

## From microphone to receipt

![A browser call through the speech services, model, bank tools and SQLite, with separate checks on spoken terms, playback and consent.](docs/figures/bank-architecture.png)

The Next.js call page connects to a local Python server over Pipecat SmallWebRTC. In live mode, Deepgram Nova-3 transcribes the caller, OpenAI GPT-6 Luna chooses tools and Deepgram Aura-2 speaks the reply. The bank checks eligibility and writes the exact terms of each offer. [Call page](web/app/call/page.tsx) · [Voice server](tx_voice/webrtc_session.py) · [Model and tool loop](tx_voice/adapters/bank_v2.py)

On the v2.2 voice path, faster-whisper checks numbers in the outgoing speech on CPU. The browser separately acknowledges playing the full offer. A later caller utterance must confirm it. With voice activity detection and the withdrawal window enabled, the agent allows 1.3 seconds to take back a yes. SQLite saves the change and its receipt in one transaction. [Consent and playback checks](tx_voice/README.md) · [Receipt code](bank/receipts.py)

## Run it locally

Open `docs/listen.html` from disk to hear the recorded voices and inspect their bank outcomes. For the interactive call page on Windows, start in the repository root with 64-bit Python 3.13, `uv`, Node.js 22.13 or later and npm installed. [Listening room](docs/listen.html) · [Setup and verification](docs/VERIFICATION.md)

```powershell
.\run.cmd demo-v2
```

The launcher prepares the local Python and web dependencies. Choose **Balance lookup** and select **Start call**. The default fixture needs no API keys. It plays tones, shows the scripted transcript and displays the tools and database changes. For metered microphone calls, `--live` uses the runner's funded preflight and reads `OPENAI_API_KEY` and `DEEPGRAM_API_KEY` from the ignored root `.env`. The browser and server bind to loopback. [Demo launcher](tools/v2_live_demo.py) · [Operator setup](docs/OPERATOR.md)

To reproduce the animated card preview, run `.\run.cmd fake --agent-version v1` and select **Confirmed card change**. The v2.2 live path additionally requires an acoustic check for a change. [Fixture and recording details](docs/media/README.md)

## How the agent was tested

**140 development scenarios and 60 independently authored scenarios** cover single and multiple requests, policy, refusals, corrections, interruptions and mixed Hindi/English speech. A caller can answer a clarifying question, change terms halfway through a read-back or withdraw just after saying yes. The code-reading branch waits for the bank to issue a code. The agent hears the caller’s lines. Expected database changes stay with the grader. [Caller specification](battery/SCENARIO-SPEC.md) · [Balance followed by a card freeze](battery/scenarios/dev/dev-multi-balance-then-freeze.yaml) · [Hinglish request to unblock a found card](battery/scenarios/dev/dev-hinglish-card-found-after-block.yaml)

Each call gets a fresh bank. Text runs exercise the decisions and tools. Direct-audio runs add the recognizer, with clean speech, background noise, an 8 kHz telephone-codec simulation or both impairments. Separate WebRTC runs add the real browser, so caller audio and returning audio share a receiver clock. The grader checks the entire account state, required tool arguments, forbidden attempts and the consent for each change. [Call runner](runner/calls.py) · [Grader](battery/grader/) · [Voice pipeline](docs/VOICE-PIPELINE.md)

| Question | Measured result |
| --- | --- |
| Does the grader distinguish action from inaction? | The perfect control passed **140/140** development scripts. Doing nothing passed **0/96** that required a bank change. Refusals are scored separately. [Control records](docs/evidence/logic-preflight/offline/README.md) |
| How quickly does the old voice stop when interrupted? | On one repeated correction, median old audio after caller onset fell **1,270 → 90 ms in Chrome** and **1,280 → 100 ms in Edge**, three matched pairs per browser. All 12 calls opened only the corrected twelve-month plan. [Receiver timing](docs/OVERLAP-STOP.md) |
| How long does a caller wait for a useful reply? | The first audible installment offer took a median **2.75 s** across three serial Luna calls with the same caller audio on one PC. [Opening measurements](docs/VOICE-RESPONSE-TIME.md#luna-after-the-purchase-and-birthday-changes) |
| Does the bank honor corrections and withdrawals? | Early assent, ambiguous replies, changed terms and cancellations exercised the consent checks. The measured v2.2 build passed **9/10** public Chrome cases, the baseline **4/10**. The first 20 of 40 planned calls ran. [Paired outcomes](docs/evidence/chrome-misbehaving-benchmark-v22/summary.json) |

One early installment call shows why the recorder matters. SQLite stored **₹1,756.23** in interest, the voice dropped a thousand rupees, and the original task grade passed. Replaying the full offer with the later checker blocked the faulty recording and accepted two faithful ones. The current renderer spells out rupees and paise. [Bank record](docs/evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/result.json) · [Original and corrected audio](docs/evidence/showcase-audio/README.md) · [Three replays](docs/evidence/readback-number-fidelity/full-turns.json)

Tuned v1 led the baseline by 32.6 percentage points on 136 complete development-text pairs, then fell behind by 20.0 points on clean audio and 23.3 with noise and codec on 60 independently authored scenarios. Each ran three times per policy and condition. Under limits sized on the baseline, v0 finished 128/180 clean calls and v1 finished 80/180. A separate 13-caller comparison favored v1 on familiar clean audio. [Scores and uncertainty](docs/BENCHMARKS.md) · [Matched-input comparison](docs/evidence/matched-input/README.md)

The team built the third policy, v2, after seeing the first wave’s scores by scenario type. The individual scripts and transcripts stayed sealed. On the same 60 scenarios, frozen v2 gained 7.8 points on clean calls and 8.3 on noisy calls over the baseline. Both comparisons were inconclusive (adjusted *p* = 0.141). The later v2.2 release has public-call and regression evidence. Its performance on fresh independent callers is still unknown. [Results by version](docs/BENCHMARKS.md#release-specific-results) · [Freeze history](battery/FREEZE.md)

After setup, `.\.venv\Scripts\python.exe -B -m tests.offline_controls` exercises the development and smoke callers against the local bank. `.\run.cmd review` runs the full verification suite. The paired ranking also reproduces with Python alone using `python -B -m tools.ranking_reversal --check`. [Engineering postmortem](WRITEUP.md) · [Evidence register](CLAIMS.md) · [Frozen versions and caller provenance](battery/FREEZE.md) · [Recording sources](docs/evidence/showcase-audio/README.md#speech-sources-and-public-distribution) · [MUSAN noise credit](battery/audio/assets/NOTICE.md)

Built by Ebin with GPT and Gemini.

## Release provenance

This is a clean-history export. Its [source manifest](docs/evidence/public-export-manifest.json) records the committed input. Frozen code identities are in the [file manifest](docs/evidence/frozen-source-manifest.json). The [frozen v2 source](docs/evidence/frozen-v2-policy-source.zip) contains the policy and runner used in its held-out comparison. Historical bulk recordings, raw billing and original journals remain private. The [verification guide](docs/VERIFICATION.md) lists the public checks.
