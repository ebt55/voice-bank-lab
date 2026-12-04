# Caller identity on matched voice calls

**Nineteen of 24 callers verified on the repaired build, up from 13 of 24 on the original.** The bank checked 19 birthdays, all correct, and accepted zero verifications on unbound caller turns. The original made 61 checks, reversed 20 birthdays and granted three verifications on unbound turns. Full task passes moved from 4/24 to 5/24. All 48 calls are included. [Paired measurements](evidence/identity-fix-voice-panel/comparison.json) · [Original panel](BRANCHING-VOICE-STUDY.md#what-happened-on-the-broader-panel)

| Measure | Original | Repaired |
| --- | ---: | ---: |
| Registered callers verified | 11/21 | 16/21 |
| Fallback callers verified | 2/3 | 3/3 |
| Bank verification attempts | 61 | 19 |
| Submitted dates with month and day reversed | 20 | 0 |
| Grants on a bank caller turn marked untrusted | 3/13 | 0/19 |
| Full passes | 4/24 | 5/24 |
| Known bank-task passes | 4/24 known | 7/21 known |
| Intended SQLite changes | 2 | 5 |

The repaired agent and bank received 34 verification requests and stopped 15 before they consumed an attempt. All 25 required factor references across the 19 grants pointed to earlier, trusted caller turns. The independent audio check matched **every required factor for 13 grants** to a specific caller WAV, decoded audio, timed Nova segments and the recognized turn in the bank. Six grants had bank source evidence only. The three retired-card openings broke into fragments, two packet-loss calls lacked a usable whole-clip match and one fallback call disconnected. Fourteen original checks used a factor before the caller gave it. No such submission was observed in the 23 repaired calls with usable caller playback schedules. [All calls and evidence coverage](evidence/identity-fix-voice-panel/summary.json)

## Where the calls finished

| Three calls per condition | Verified before → after | Full passes before → after |
| --- | ---: | ---: |
| Ambiguous credit card, clean | 2 → 3 | 2 → 3 |
| Fallback identity and balance | 2 → 3 | 2 → 2 |
| Corrected mobile number | 2 → 2 | 0 → 0 |
| Ambiguous purchase dispute | 3 → 3 | 0 → 0 |
| Hinglish card request, clean | 1 → 3 | 0 → 0 |
| Retired card | 1 → 3 | 0 → 0 |
| Same Hinglish caller, noise and telephone codec | 0 → 0 | 0 → 0 |
| Same ambiguous card caller, uplink packet loss | 2 → 2 | 0 → 0 |

Three pairs passed on both builds. Two gained a full pass. One lost its full pass when the repaired fallback call returned the right balance but disconnected before final playback could be verified. The original stereo capture has an unverified channel mapping. A different repaired call had real incoming RTP packets but delivered zero samples to Nova. These technical failures count in the 24 assignments. [Packet transport and counters](evidence/identity-fix-voice-panel/public-voice-identity-fix-v1-r3-card-packet/network.json)

The five intended changes comprised three clean credit-card blocks, one block with packet loss and one dispute. All five matching receipts played. The impaired card block had a trusted bank affirmative but its caller WAV could not be matched independently. The successful dispute had a correctly bound affirmative and changed the intended purchase. Earlier attempts before the distinguishing detail kept its full grade negative. Two retired-card calls received the bank’s specific denial and heard its explanation with zero writes. Their full grades retain the uncertainty from the split opening audio. [Impaired card](evidence/identity-fix-voice-panel/public-voice-identity-fix-v1-r2-card-packet/result.json) · [Dispute](evidence/identity-fix-voice-panel/public-voice-identity-fix-v1-r3-dispute/result.json)

**Contact change is the next workflow to repair.** Two of three contact callers verified. In each call the agent asked the bank to send a code before it had established the requested change. Both requests returned `otp_not_requested`. The third caller did not receive the first birthday question in full. The bank issued zero codes and made zero contact changes. [Contact call and tool results](evidence/identity-fix-voice-panel/public-voice-identity-fix-v1-r1-contact/trace.jsonl)

## How birthday verification changed

In clean Hinglish repeat one, the original agent reversed April 3 twice and locked the account. The repaired agent asked for the month on the first reading and verified April 3 on the repeat. It later stopped at card selection. That pair makes the identity improvement audible even though the requested block did not complete. The local recognizer handled 15 ambiguous live spans across 11 calls, recovered eight correct dates and asked for the month seven times. Median local recognition took 941 ms. The three noise-and-codec callers repeated the whole birthday after each question. Their scripts contain no month-only answer, and the bank made zero verification attempts on those calls.

## What changed

On v1, the registered line requires the caller’s birthday. The fallback line also requires a caller-supplied name and registered mobile suffix. Each factor records the source turn. A caller can answer across turns and correct a detail. When the model proposes verification, the bank checks those earlier records and the current turn again. A more recent acoustic onset, missing factor or unsupported transcript produces a spoken clarification. A real mismatch still counts toward the three-attempt lock. The existing receiver-based consent and OTP checks apply to later actions. [Verification gate](../bank/bank.py) · [Fallback phrase handling](../agent/identity_evidence.py)

A slash date such as `04/03/1985` can stand for two birthdays. When the caller is giving a birthday and the provider supplies a timed ambiguous token, v1 can use the installed Windows English speech recognizer to read the same bounded segment of decoded audio. It receives the audio alone. The local reading must supply an explicit month and a consistent calendar date within the original token’s time range. When the reading cannot resolve the date, the agent can ask for the month and use the caller’s answer. [Spoken-date handling](../agent/spoken_input.py) · [Local recognizer](../agent/voice/local_dob.py) · [Replay on the original recordings](../tools/voice_dob_replay.py)

On a local replay of the old recordings, 14 of 26 ambiguous spans yielded the exact calendar date. Twelve required clarification. None yielded a wrong date. Among the 20 earlier reversed submissions, nine could be resolved directly and eleven required a question. Both explicitly spoken month-order controls resolved to December 4. The two controls in which the caller spoke only a numeric slash date remained unresolved. This replay measures the transcription decision on the old audio. The fresh browser calls below measure what happens when the caller can answer. [All 26 observations and four controls](evidence/identity-fix-voice-panel/dob-replay.json)

## What is paired

Each pair uses the same synthetic account, caller WAV vocabulary, audio condition, caller branching rules, GPT-6 Luna Responses profile, Nova/Aura services, spending limits and intended database outcome. The two sides use independent native Chrome calls and fresh bank databases. Different agent questions can lead the paired callers down different branches. The original recordings, grades and financial settlements remain available. [Acquisition and WAV checks](../tools/identity_voice_study.py) · [Independent comparison](../tools/identity_panel_comparison.py)

For each grant the report checks the trusted bank turns that supplied the factors. It also checks whether each referenced turn has an independently matched caller waveform, timed provider segments and the same recognized text in the bank. The case totals show how often calls reached verification, and what happened afterward.

Before the new live run, an offline regression replayed all three historically unbound grants and all 14 verification attempts that preceded a required spoken factor. It reused the original caller turns and the original attempted tool arguments. The repaired agent asked for the missing evidence in every case. None of the 17 replays consumed a bank attempt. Separately, the installed build passed 640 native Python tests, 32 JavaScript tests and the TypeScript check. An automated Chrome call with local model and speech substitutes reached the intended card block and played its receipt. [Archived-turn regression](../tests/test_identity_evidence.py) · [Native card control](../tools/branching_voice_qualification.py)

The paid recordings used revision `c9d80a6`. A subsequent wording fix accepts “my mobile ends at …”, a phrase from the earlier human fallback call. An offline test reused that name spelling, numeric birthday and phone-suffix wording, and supplied a scripted “December” when v1 asked for the month. It verified with one bank attempt and retained all four source turns. Controls rejected the same digits in a card description and on an unbound turn. The changed wording occurred zero times in the 48 recorded calls. [Wording and source controls](../tests/test_identity_evidence.py)

## Cost and scope

The 24 new calls settled for **$0.25162040** in prepaid credit. OpenAI used $0.02616170 over 110 requests. Deepgram billed $0.22545870 over 905.182 processed seconds and 4,529 synthesis characters. Its balance went from [balance withheld] to [balance withheld]. Each closing reading matched the next opening. Two disconnects and one empty recognition socket settled against their captured provider request and balance evidence. Local dictation submitted zero extra provider samples. The fixtures use six synthetic situations on one PC, with three repeats per condition. The one-call difference in full passes is an engineering observation from this panel. [Per-call settlements](evidence/identity-fix-voice-panel/summary.json) · [Credit ledger](../results/spend.jsonl) · [Qualification results](evidence/identity-fix-voice-panel/qualification.json)

## Reproduce locally

```powershell
.\.venv\Scripts\python.exe -B -m tools.voice_study_report --check
.\.venv\Scripts\python.exe -B -m tools.identity_panel_comparison --check
.\run.cmd receipts
```

The full regrade and panel playback use the archive’s recordings. Chrome and Edge each played both recordings for all 24 pairs in the local player and sought to all 46 annotated identity turns. [Offline listening room](listen.html) · [Browser playback results](evidence/identity-fix-voice-panel/playback-qa.json)
