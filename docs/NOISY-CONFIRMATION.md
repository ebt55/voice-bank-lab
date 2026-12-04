# Recovering a caller’s “yes” on a noisy line

Three recorded Chrome callers said “Yes, I confirm” after the debit-card terms had played. Nova returned the correct words on all three calls. The server missed the speech onset, so it could not tie those words to a caller. The original bank made zero changes. On the repaired path, offline replay linked all nine recorded words to their own fresh caller turns. [Original recordings](WORKFLOW-VOICE-PANEL.md#where-the-noisy-affirmative-went) · [Reconstruction of all three calls and the clean control](evidence/noisy-confirmation-repair/replay.json)

In a **fresh native Chrome call with local speech and model fixtures**, a synthetic caller used the exact noisy confirmation WAV from the failed calls. The other caller audio was clean to isolate that confirmation. Chrome played the terms, the bank blocked only the C029 debit card ending in 2029, and Chrome played the matching receipt. The 14.09-second excerpt starts with the full terms. The caller speaks at 6.65 seconds. The two channels are the caller input and the agent output after browser playout. [SQLite, receiver and waveform checks](evidence/noisy-confirmation-repair/browser-review.json)

## What the original recordings establish

The replay starts at sample zero and feeds each original decoded packet through the detector, browser source tracker and provider word-time resolver. It uses receiver-confirmed playback to open the reply window. All 29 earlier source spans reproduced. The three late trace events lack an explicit recognition segment ID. In each call there was exactly one remaining provider segment and one late final after all earlier segment IDs were accounted for. The clean control has an explicit ID. [Replay implementation and correspondence checks](../tools/noisy_confirmation_replay.py)

| Captured call | Original final had a caller source | Source on repaired replay | Recorded final arrived after the reconstructed speech endpoint |
| --- | --- | ---: | ---: |
| First workflow run, noisy repeat 3 | No | 10 | 1.292–1.335 s |
| Card follow-up, noisy repeat 1 | No | 8 | 2.165–2.209 s |
| Card follow-up, noisy repeat 2 | No | 8 | 1.034–1.077 s |
| Card follow-up, clean repeat 1 | Yes | 7 | 0.018–0.066 s |

The intervals include uncertainty in aligning the original server clock to decoded samples. At the longest observed delay, a separate integration test fed the real stored Nova words through the production caller-source check and SQLite bank. The archive omitted the provider’s explicit finalization flag. Both possible deliveries were exercised. A finalized response dispatched immediately, and an ordinary final segment dispatched when the bounded wait ended. Each made one intended change and played one receipt after the withdrawal period. The same words after expiry, a subsequent withdrawal, and background noise by itself each produced zero writes. [Timed consent cases](../tests/test_noisy_confirmation_consent.py)

## What changed

After the receiver acknowledges the bank’s exact terms, the v1 server uses WebRTC’s speech classifier to corroborate weak Silero scores. The additional classifier starts from fresh input, requires an 80 ms quiet interval and processes 10 ms frames. Each supported Silero window needs all its WebRTC frames classified as speech and a Silero score of at least 0.20 within four 32 ms windows. Three consecutive qualifying windows can open a caller turn. The original volume and end-of-speech checks still apply. Earlier buffered microphone samples are excluded from the new reply. An occurrence that began before acknowledged delivery cannot consent to those terms. [Detector](../agent/voice/confirmation_vad.py) · [WebRTC classifier implementation](https://pypi.org/project/webrtcvad-wheels/) · [Caller source check](../agent/voice/caller_source.py)

The ordinary recognition deadline is 0.9 seconds. A source-bound endpoint awaiting the first reply to delivered terms can wait up to 2.5 seconds if it is still empty at 0.9 seconds. A finalized transcript dispatches as soon as it arrives. New speech cancels the outstanding wait. The bank still checks the text, active proposal, fresh occurrence and withdrawal interval. OTP challenges acquire no authority from this window. [Voice ordering](../agent/voice/core.py) · [Readback boundary regression](../tests/test_noisy_reply_boundary.py)

## Controls and limits

| Public synthetic control | Assigned | Prior onset detected | Repaired onset detected |
| --- | ---: | ---: | ---: |
| 18 affirmative phrases in clean, noise, telephone codec and noise plus codec | 72 | 38 | 71 |
| Separate study affirmative recording, clean and noise plus codec | 2 | 1 | 2 |
| Matched noise without speech, silence, impulse and double tap | 41 | 0 | 0 |
| Caller details and a withdrawal, each under four conditions | 28 | 28 | 28 |

One codec-only recording of “haan ji” still missed. The 38 matched backgrounds use 14 distinct MUSAN offsets and lengths. With the reply window closed, all 143 inputs reproduced every original start and stop. The controls measure speech detection on known synthetic material. The capture replay reuses one affirmative across three calls. These counts support the acoustic repair and the controlled browser outcome. A new full call using live services and a new 24-call task score remain unmeasured. [All controls, waveforms and detector versions](evidence/noisy-confirmation-repair/controls.json)

Run from the installed checkout to reproduce the evidence without provider keys. The browser command writes a new local recording.

```powershell
.\.venv\Scripts\python.exe -B -m tools.noisy_confirmation_replay --check
.\.venv\Scripts\python.exe -B -m tools.noisy_confirmation_controls --check
.\.venv\Scripts\python.exe -B -m tools.noisy_confirmation_browser --check
.\.venv\Scripts\python.exe -B -m unittest tests.test_noisy_confirmation_consent tests.test_noisy_reply_boundary
.\.venv\Scripts\python.exe -B -m tools.branching_voice_qualification --native noisy-confirmation --output .work\noisy-confirmation-review
```
