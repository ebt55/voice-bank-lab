# Spoken transaction receipts

The candidate turns an accepted bank change into a receipt the caller can check. It also records which terms the browser rendered before the caller agreed. The listening guide opens locally with `run.cmd receipts`. Its four cases run through the same voice-server, WebRTC, tool loop and bank entry points as an interactive call.

## Recorded results on 28 November

Six matched Chrome and Edge interruptions measured 1,250–1,310 ms of continued old speech before the receiver change and 90–100 ms afterward. Both the corrected twelve-month enrollment and the delivered receipt passed on all twelve calls. Four ordinary or nuisance controls also completed in each arm. A separate unpaid rehearsal found an unwanted write when the caller withdrew within one second of “yes.” The matched repair left the database untouched. [Timing study](OVERLAP-STOP.md) · [Original and repaired withdrawal](evidence/withdrawal-repair/README.md)

**Real-model browser call.** A recorded caller asked for a twelve-month plan in Chrome. The live OpenAI model chose the tools, the browser acknowledged the bank's terms, and a later caller recording confirmed them. One SQLite change and its delivered receipt passed the independent checks. Four provider requests settled at $0.00089880 with zero Deepgram charges. Speech recognition was closed-set matching against actual received audio, with local speech synthesis. This was one ordinary call. [Bank, transport and receipt assertions](evidence/spoken-receipts/model-browser/result.json) · [Provider settlement](evidence/spoken-receipts/model-browser/settlement.json)

The following four calls use fixed model decisions to hold the interaction constant across playback conditions.

| Recorded Chrome call | Sender and fresh-consent policy | With browser evidence | Actual writes |
| --- | --- | --- | ---: |
| Six months interrupted, replaced by twelve, then confirmed | Allow twelve | Allow twelve | 1 |
| Twelve months fully delivered, then confirmed | Allow | Allow | 1 |
| Yes during twelve-month terms | Decline | Decline | 0 |
| Receiver loses the read-back after 7.5 seconds, yes after sender finishes | Allow | Decline | 0 |

The last three use identical caller WAVs. The sender comparison requires its final RTP audio evidence before caller onset. A synthesizer can finish queueing a thirty-second read-back in milliseconds. On the corrected call the caller started the amendment at 27.58 seconds of the stereo file. Old audio remained active until 29.00 seconds. The replacement completed at 62.99 seconds and the caller started the yes at 63.97 seconds. SQLite linked the purchase to one 12-month EMI. Its receipt gives eleven installments of ₹1,365.96 and a final ₹1,365.91, totaling ₹16,391.47. The worker recorded zero unobserved stereo samples across these four calls. [Original case data and audio](evidence/spoken-receipts/corrected/) · [Machine-readable listening guide](evidence/spoken-receipts/index.json)

A separate recorded-Aura card check ran on native Chrome and Edge. Both complete read-backs led to one write each. Each browser refused its three interrupted or clipped cases. Three earlier healthy runs were falsely refused while diagnosing the browser clock. Chromium sometimes delivered two genuine output buffers bearing the same timestamp, followed by a two-buffer clock advance. The receiver now retains both buffers and checks the next timestamp. The original unsuccessful runs remain inspectable. [Cross-browser calibration](evidence/spoken-receipts/playout-calibration/README.md) · [Earlier installment failure](evidence/spoken-receipts/clock-regression-corrected/)

The real-model text pilot ran all ten public scripts with one new draw per script. The candidate passed 9/10, made seven authorized changes and delivered seven matching receipts. On the miss it correctly refused to unblock a retired card, queued a specialist after the caller asked, and skipped the required card-list lookup. Forty-one OpenAI requests settled at $0.00852095. The baseline had 27 passes in 30 historical draws on the same scripts. Both observed task scores are 90%. The comparison does not estimate a population-wide improvement. [Anonymous rescoring and per-scenario results](evidence/spoken-receipts/model-smokes/comparison.json) · [Call records](evidence/spoken-receipts/model-smokes/calls.jsonl) · [Settlement](evidence/spoken-receipts/model-smokes/settlement.json)

## Follow the transaction

1. The model selects a bank tool. The bank verifies eligibility and stages an exact proposed change. The model can ask for missing information. A pending proposal has bank-authored terms.
2. The server retains measurements of its encoded downlink. The receiver measures audio at the browser output and returns its own observation against a per-turn challenge. The bank accepts the complete wording only after the server checks delivery. Speech over the terms invalidates the pending proposal.
3. Server-side voice detection labels each caller utterance. A recognized affirmative binds to a fresh source and the latest delivered proposal. On the candidate voice path a confirmation also allows one second from the estimated end of the caller's speech for a withdrawal, plus the detector's onset interval. The remaining wait is recorded. A detected new utterance supersedes the pending turn. The persistent bank transaction serializes authorization, the updated rows and the receipt.
4. The receipt uses the changed SQLite rows. Amounts stay in integer paise. An installment receipt accounts for the different final payment when rounding requires it. The bank records whether the receipt itself completed playback. Replaying an existing commit retrieves its saved result.

```mermaid
sequenceDiagram
    participant C as Caller and browser
    participant A as Voice agent
    participant B as SQLite bank
    A->>B: Prepare six-month plan
    B-->>A: Exact terms
    A-->>C: Play six-month terms
    C->>A: Interrupt and request twelve months
    A->>B: Invalidate first proposal and prepare replacement
    A-->>C: Play complete twelve-month terms
    C-->>A: Independent output measurement
    C->>A: Fresh spoken confirmation
    A->>B: Commit latest eligible proposal
    B-->>A: Committed rows and saved receipt
    A-->>C: Speak the actual schedule
```

## Examine the evidence

Run commands from the repository root with its configured Python. The shipped guide is precomputed from the original recordings.

```powershell
.\.venv\Scripts\python.exe web\check_receipt_journey.py --recheck --out docs\evidence\spoken-receipts
.\.venv\Scripts\python.exe -m tools.receipt_studio --check --verify-source
.\.venv\Scripts\python.exe -m tools.inspect_transaction docs\evidence\spoken-receipts
.\.venv\Scripts\python.exe -m tools.inspect_transaction docs\evidence\spoken-receipts\model-browser
.\.venv\Scripts\python.exe -m tools.inspect_transaction docs\evidence\spoken-receipts\model-smokes\calls.jsonl
.\.venv\Scripts\python.exe -m tests.offline_controls
```

The two tracks share one browser audio clock. The left channel contains synthetic caller audio. The right channel contains the rendered downlink. The fixed-clip recognizer compares the actual decoded uplink to the stimulus library. The bank and its persistence, real-time voice detection, TURN transport, Opus codec and receiver are real. Speech synthesis and model decisions in these four recordings are fixtures. The model pilot uses independent real OpenAI text conversations. Each raw case has its own recorded source hashes, received audio, events, verification assertions and database diff.

The two comparison policies run **read-only** on the same observed attempted commit. Both require exact generated terms, fresh subsequent caller input after sender completion, correct target and no intervening amendment. The second also requires successful rendering at the receiver before the yes. The first policy's decisions are counterfactual. Only the bank column counts actual mutations. The experiment includes ordinary completion and a correction to expose unnecessary refusals alongside invalid attempts. Receiver-side muting is an audio-delivery fault. Its position is recorded in browser sample frames.

The preserved caller-side records are public development scenarios with fictional details. A cooperating client that measures output cannot establish physical hearing, comprehension, speaker identity or the behavior of an untrusted client. The bank trusts simulated caller ID and one-time codes shown on the call page. A fallback caller can verify with facts someone else might know. Foreclosure and installment conversion have no OTP. The fixed clips exercise specific journeys. Evidence of differences across models, callers or real networks requires independent runs.

## Related work

OpenAI’s Blossom Store example already shows how to discard stale work after an interruption, require fresh acceptance and produce a replacement receipt. EVA-Bench evaluates complete voice conversations with validated simulated callers. This project asks a narrower question about a transaction when generated terms, receiver output and a caller’s yes diverge. An identical caller recording and a read-only decision from each policy make that difference inspectable. [Blossom Store implementation](https://github.com/openai/openai-cookbook/blob/main/articles/sop_to_voice_agent_builder.md) · [EVA-Bench paper](https://arxiv.org/abs/2605.13841)

## Reproduce on the installed Windows machine

`run.cmd setup` prepares the local native dependencies and production Next build. Chrome and an offline Windows System.Speech voice are used for fresh browser recordings. The runner does not request physical microphone input.

```powershell
.\.venv\Scripts\python.exe web\check_receipt_journey.py --browser chrome --out .work\new-receipts
.\.venv\Scripts\python.exe -m tools.receipt_studio --root .work\new-receipts
.\.venv\Scripts\python.exe web\check_receipt_inspector.py --browser chrome
.\.venv\Scripts\python.exe -m tools.receipt_model_pilot
```

The final command is a dry run. A live invocation uses the existing credit-only journal. Relaunches resume the same fixed assignment. The dev and smoke controls, simulated audio and listening guide use no provider credit.

The separate model-browser driver accepts a dry run or read-only reconciliation of its single paid slot. Its dedicated ticket can fund one original call. The committed result includes the actual request IDs and token totals matched on the ledger. Across the ten text calls and one browser call the additional settled OpenAI spend was $0.00941975.
