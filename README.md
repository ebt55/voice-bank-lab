# Voice Bank Lab

Call a simulated Indian bank to check a balance, block a card, dispute a purchase or manage an installment plan. The bank has 50 fictional customers. Its test runner records what the agent said, what the browser played and which account records changed.

[Download the five-minute walkthrough (MP4)](https://raw.githubusercontent.com/ebt55/voice-bank-lab/main/docs/media/bank-walkthrough.mp4) · [English captions](docs/media/bank-walkthrough.en.srt) · [Run the voice agent locally](#run-it-locally)

## How it performed

| Test | What happened |
| --- | --- |
| Clean synthetic calls | The third policy, frozen v2, completed the task correctly on **96/180 (53.3%)**. The simple baseline passed **82/180 (45.6%)**. [Blind results](docs/BENCHMARKS.md#what-changed-on-blind-calls) |
| Noise plus telephone codec | Frozen v2 passed **79/180 (43.9%)** and the baseline **64/180 (35.6%)**. The same 60 independently written scenarios ran three times per arm. Both comparisons were inconclusive after adjustment. [Paired estimates](docs/BENCHMARKS.md#what-changed-on-blind-calls) |
| Difficult requests | Frozen v2 passed **6/24** refusal cases on clean audio and **5/24** with noise and codec. On mixed Hindi/English calls it passed **3/18** in each condition. [Results by case type](docs/evidence/heldout-v0-v2-aggregate.json) |
| Current agent in Chrome | On 16 matched public trials covering eight banking workflows, v2.2 passed **8/16** and the baseline **4/16**. Across the full 48-call panel, the case-specific consent and intent checks flagged **0/24** recorded changes. [Calls, scoring and scope](docs/evidence/release-qualification/README.md) |
| Time until the agent starts speaking | On 32 serial Chrome calls, the current v2.2 build began its first audible reply after a median **3.68 s** and a 95th percentile of **5.56 s**. Eight scripted openings ran on one PC in 24 clean and eight noisy calls. [Receiver timing and stage breakdown](docs/BENCHMARKS.md#time-to-first-audible-reply) |

The team built frozen v2 after seeing the first wave’s scores by scenario type. Individual scripts and transcripts stayed sealed. A separate study with new callers would test whether the current release generalizes. [Freeze history](battery/FREEZE.md) · [Why the development winner lost on blind calls](docs/BENCHMARKS.md)

## From microphone to receipt

![A browser call through speech recognition, the model, bank tools and SQLite, with separate checks on the spoken terms, playback and consent.](docs/figures/bank-architecture.png)

The Next.js call page sends microphone audio to a local Python server over Pipecat SmallWebRTC. Deepgram Nova-3 transcribes the caller, OpenAI GPT-6 Luna selects bank tools, and Deepgram Aura-2 voices the reply. The bank verifies the caller, checks the requested record and writes the exact terms to read back. On the current voice path, a local recognizer checks selected numbers, dates and identifiers in the outgoing audio. The browser acknowledges playback. A new caller confirmation authorizes the write, and SQLite records the change and receipt together. [Call page](web/app/call/page.tsx) · [Voice pipeline](tx_voice/README.md) · [Bank rules](bank/RULES.md)

In the card call heard in the film, the customer chose card **9032** from two active cards and confirmed a block. After finding it, they supplied a simulated one-time code and confirmed an unblock. Two browser receipts and mid-call and final SQLite snapshots show both changes. The other card stayed active. [Card evidence](docs/evidence/voice-luna-card-check/review.json) · [Film and recording sources](docs/media/README.md)

The simulator trusts caller ID. A registered caller verifies with a date of birth. Other callers also give a name and the last four digits of their registered mobile. Codes arrive in the demo’s phone panel. A real bank would need independent identity and fraud controls. [Identity and authorization review](docs/BENCHMARKS.md#identity-and-consent-review)

## Run it locally

On Windows, start in the repository root with 64-bit Python 3.13, `uv`, Node.js 22.13 or later, and npm. To speak to v2.2, put your prepaid API keys in an ignored root `.env` under `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Run the following command from that folder.

```powershell
.\run.cmd demo-v2 --live
```

The first launch installs dependencies. Spoken transaction checks use locally cached Whisper weights; the setup guide includes the download command. Select **Microphone**, allow access, select **Start call** and wait for **Connected**. The browser and server run on loopback. For a free wiring demonstration, `.\run.cmd demo-v2` launches scripted turns, tones and a bank-state inspector. To hear recorded calls without keys, open `docs/listen.html` from disk. [Setup and verification](docs/VERIFICATION.md) · [Listening room](docs/listen.html) · [Launch code](tools/v2_live_demo.py)

## How the tests work

The original battery has 140 development scenarios and 60 independently authored scenarios. Scripts can clarify an ambiguous record, withdraw consent or interrupt a read-back. Each run starts with a fresh database. The grader checks the final account state, required tools, forbidden attempts and the confirmation attached to each change. The perfect control passed **140/140** development scripts. Inactivity passed **0/96** requiring a change. [Caller spec](battery/SCENARIO-SPEC.md) · [Grader](battery/grader/) · [Control results](docs/evidence/logic-preflight/offline/README.md)

Run `.\run.cmd review` for the offline checks. The Windows and Ubuntu CI jobs install their voice dependencies and require the applicable tests to run without skips. The verification guide gives the full native Windows setup and explains which recordings the compact public checkout includes. [Verification guide](docs/VERIFICATION.md) · [Result register](CLAIMS.md) · [Engineering postmortem](WRITEUP.md)

Built by Ebin with GPT and Gemini.

## Release provenance

This is a clean-history export. Its [source manifest](docs/evidence/public-export-manifest.json) records the committed input. Frozen code identities are in the [file manifest](docs/evidence/frozen-source-manifest.json). The [frozen v2 source](docs/evidence/frozen-v2-policy-source.zip) contains the policy and runner used in its held-out comparison. Historical bulk recordings, raw billing and original journals remain private. The [verification guide](docs/VERIFICATION.md) lists the public checks.
