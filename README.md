# Voice Bank Lab

[![Offline checks](https://github.com/ebt55/voice-bank-lab/actions/workflows/check.yml/badge.svg)](https://github.com/ebt55/voice-bank-lab/actions/workflows/check.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A voice agent for a simulated Indian bank. You call it from Chrome to check a balance, block or unblock a card, dispute a purchase, change contact details or turn a purchase into installments. The bank has 50 fictional customers, and the callers in the tests are synthetic voices.

## A call that passed its test with the wrong amount

A caller asked for a 12-month installment plan. The bank worked out ₹1,756.23 in interest. The voice said **₹756.23**. The caller said yes, the bank opened the plan at the higher amount, and the automated test passed. The test knew that the sound had played. It did not know what the sound said.

**[Watch the ten seconds that went wrong](web/public/showcase/media/incident-with-captions.mp4)** · [What the bank stored](docs/evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/result.json)

Now a second, local speech recognizer listens to the agent's own voice and compares the numbers with the bank's terms before a yes can count. Three complete recordings of that offer, each followed by the same scripted yes to a fresh bank, give this:

| Interest in the recording | Changes in the bank |
| --- | ---: |
| ₹756.23 | 0 |
| ₹1,756.23 | 1 |
| ₹1,756.23 | 1 |

You can repeat it on your own PC without an API key: `python -B -m tools.full_turn_replays --check` ([setup](docs/VERIFICATION.md)). It shows that this check stops this error. It does not say how often such errors happen.

## On new callers, the hardened version passed fewer tasks

Both versions took 1,920 calls from synthetic callers, half each. Gemini and Kimi wrote the 240 scripts in separate sessions, and GPT corrected 139 of them. Neither version was built with these scripts, but GPT and Gemini models had also helped to build this project. Both versions check the spoken numbers.

| Tasks passed | Original | Hardened |
| --- | ---: | ---: |
| Clean audio, of 480 | **194** | 157 |
| Noise and an 8 kHz codec, of 480 | **172** | 140 |

- Each call had a limit on model input. It was tighter than intended and stopped the hardened version more often, so the size of the gap is uncertain. A split made after the results were seen shows that the limits do not explain all of it.
- Three calls could not be graded. Under the study's own rules that cancels the planned statistical test, so these are plain counts.
- The bank recorded 311 account changes with the original and 236 with the hardened version. The graders flagged none of them as unsupported. Eleven calls lack complete evidence for that.
- A rerun with larger limits [stopped before it finished](docs/FRESH-RERUN.md). By the operator's record, nobody has read a comparison from it.

[Results](docs/FRESH-RESULTS.md) · [Tables and caveats](docs/OVERVIEW.md)

## How a change gets into the bank

The language model proposes, and the bank decides. The bank writes the exact offer. The spoken numbers must match it. The whole offer must have played, and only a new yes after it counts. Unblocking a card and changing contact details also need a one-time code. [The five checks](docs/OVERVIEW.md#what-blocks-a-write)

The page sends the microphone to a local Python server over WebRTC. Deepgram writes down the caller and speaks the replies, an OpenAI model picks the bank's tools, and SQLite holds the accounts. [Architecture](docs/OVERVIEW.md#from-microphone-to-receipt)

## Where it stops

- The number check does not notice a wrong merchant, or "unblock" said for "block".
- Nobody outside the project has tested it with their own voice.
- Identity is simulated. A real bank needs its own identity and fraud controls.

[All limits](docs/OVERVIEW.md#limits) · [Known failures](docs/FAILURES.md) · [Five-minute film, edited from several earlier runs](docs/media/bank-walkthrough.mp4) · [All documentation](docs/README.md)

## Run it locally

On Windows, start in the repository root with 64-bit Python 3.13, `uv`, Node.js 22.13 or later, and npm. To speak to v2.2, put your prepaid API keys in an ignored root `.env` under `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Run the following command from that folder.

```powershell
.\run.cmd demo-v2 --live
```

The first launch installs dependencies. Spoken transaction checks use locally cached Whisper weights; the setup guide includes the download command. Select **Microphone**, allow access, select **Start call** and wait for **Connected**. The browser and server run on loopback. For a free wiring demonstration, `.\run.cmd demo-v2` launches scripted turns, tones and a bank-state inspector. To hear recorded calls without keys, open `docs/listen.html` from disk. [Setup and verification](docs/VERIFICATION.md) · [Listening room](docs/listen.html) · [Launch code](tools/v2_live_demo.py)

## Who made this

Ebin set the goals, made the decisions and approved the spending. GPT (through Codex), Claude and Gemini wrote most of the code, tests and documents. Up to the 30 November freeze that was mainly GPT and Gemini; Claude's recorded commits start on 8 December. Most reviews were also done by AI models, so they are not independent human reviews. [Authorship and custody record up to the freeze](battery/FREEZE.md#authorship-and-custody-disclosure)

## Release provenance

This is a clean-history export. Its [source manifest](docs/evidence/public-export-manifest.json) records the committed input. Frozen code identities are in the [file manifest](docs/evidence/frozen-source-manifest.json). The [frozen v2 source](docs/evidence/frozen-v2-policy-source.zip) contains the policy and runner used in its held-out comparison. Historical bulk recordings, raw billing and original journals remain private. The [verification guide](docs/VERIFICATION.md) lists the public checks.
