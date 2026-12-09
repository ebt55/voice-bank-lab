# Voice Bank Lab walkthrough

[Download the five-minute walkthrough](https://raw.githubusercontent.com/ebt55/voice-bank-lab/main/docs/media/bank-walkthrough.mp4) · [English captions](bank-walkthrough.en.srt) · [Architecture diagram](../figures/bank-architecture.png)

[![Inside a voice-enabled bank, the opening slide from the walkthrough. Download the MP4.](walkthrough-cover.jpg)](https://raw.githubusercontent.com/ebt55/voice-bank-lab/main/docs/media/bank-walkthrough.mp4)

The download is a 4 min 59 s H.264/AAC film. Open the MP4 in a local player. To display English captions, save the SRT beside it and select that subtitle track. The soundtrack includes four excerpts from recorded calls.

The film moves from a customer call to the bank tools, then follows the same product through its test runner. The screen capture, recorded voices and bank records come from these distinct runs.

| On screen or in the soundtrack | What the run established |
| --- | --- |
| Browser call page and animated preview | The v1 offline scripted fixture uses real WebRTC and a fresh bank. The page shows a simulated phone code and changes card 7011 from blocked to active. Its native audio consists of tones. Run `.\run.cmd fake --agent-version v1` and choose **Confirmed card change** to reproduce it. [Browser entry point](../../web/app/call/page.tsx) |
| Card selection, one-time code and final audible receipt | Three unretimed excerpts from the agent channel of the same supported-Luna Chrome call. The customer chose card 9032, blocked it and later unblocked it. A mid-call snapshot and the two delivered receipts establish both changes. [Call account](../VOICE-RESPONSE-TIME.md#independent-card-follow-up) · [Independent checks and source hashes](../evidence/voice-luna-card-check/review.json) |
| Purchase dispute | The original agent receipt names the 13 November Skyloom Appliances purchase at **₹14,485.24**. One dispute opened and one receipt played. The overall call failed because the source of an earlier identity transcript could not be established. [Recorded grade](../evidence/workflow-followup-voice-panel/public-voice-workflow-followup-v1-r1-dispute/result.json) · [Workflow comparison](../WORKFLOW-VOICE-PANEL.md) |
| Installment correction and timing | The receipt inspector shows a separate six-to-twelve-month correction. The browser interruption medians and the time to a useful installment offer come from different matched sets, with three repeats for each reported median. [Receiver measurements](../OVERLAP-STOP.md) · [Audible offer timings](../VOICE-RESPONSE-TIME.md) |
| Audio check and policy comparison | The current v2.2 adapter audits the numbers in outgoing audio and independently requires playout and consent. The recorded card and dispute examples used earlier v1 builds. Frozen comparisons and their caveats have their own denominators. [Current voice checks](../../tx_voice/README.md) · [Benchmark results](../BENCHMARKS.md) |

All accounts and voices are synthetic. The narration uses OpenAI Marin. The original agent excerpts use Deepgram Aura-2 Thalia. The screen recordings were captured from the local application. The earlier v1 animated fixture is a historical capture, and its header still shows the project's former name, Voice Agent Battery. [Earlier v1 animated fixture](../figures/bank-call-demo.gif) · [Recording source notes](../evidence/showcase-audio/README.md)
