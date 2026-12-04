# Local browser voice server

`run.cmd` starts the fake voice backend and browser app on loopback. The backend serves `GET /health` and accepts offers from the configured local app origin. Scripted browser fixtures use a direct connection. Live microphone calls use an authenticated, short-lived TURN/TCP relay on `127.0.0.1`. Its UDP side can reach only the local voice endpoint for that call. Chrome and Edge use their default WebRTC privacy settings. [Windows runtime](WEBRTC-PROBE.md)

The interactive launcher uses v1 for ordinary fake calls and explicitly requested live exploratory calls. Ordinary live v1 now selects `gpt-5.4-nano-2026-03-17` at `none` reasoning effort. Use `--agent-version v0` to reproduce the baseline. The historical `--g1` commands select v0, and the human panel selects its assigned version. [Matched response times](VOICE-RESPONSE-TIME.md)

On a live microphone page, select **Microphone** and click **Check connection**. Allow microphone access if prompted. The browser loads its audio worklet, opens a muted track and proves two-way data delivery over WebRTC. **Connection checked** means this worked. This button closes its connection without opening speech services, booking credit or consuming a human slot. **Start call** establishes its own connection and proves that same connection before the server admits the call and enables speech. A readiness failure identifies the stage in the page and local trace. An audible read-back and a fresh spoken confirmation are still required before a change can commit.

```powershell
.\.venv-probe\Scripts\python.exe -m agent.voice.server --port 8765 --frontend-port 3000
```

The fake call uses decoded browser input to trigger fixture transcripts and produces synthetic reply tones. The browser observes decoded reply samples at its output clock and sends one completion acknowledgement for the current turn after the expected signal and quiet tail. The backend verifies the turn, duration and signal measurements, then marks the actual generated text as delivered. An interruption invalidates the acknowledgement and leaves an empty confirmed prefix when no words can be established. The browser clock is a render estimate. The raw per-call JSONL in `results/local/interactive` includes provider identities, stage timestamps, playout acknowledgements, bank audit and scenario state differences where applicable.

The transport requires one matching TTS start and stop. At source it checks for at least 120 ms of signal and at least one second per 35 letters or digits of generated text. For browser delivery, the server locates the generated samples on the outgoing audio track and independently decodes the actual Opus packets covering that turn. The call page measures the audio it renders to Web Audio. It compares the first and last signal, active time across the turn and activity in each 100 ms interval with the server's decoded reference. It waits for the trailing silence and at least 100 ms of rendered quiet. The server accepts a matching acknowledgement only for the current turn. A fresh spoken affirmative is still required for a prepared action.

The sender may insert silence while it waits for a streaming speech chunk. The observer distinguishes those idle frames from silence submitted by the speech service. It matches every source sample and includes the idle intervals in the decoded Opus timeline. If a current card or other change proposal has finished speaking but the server cannot verify its read-back, the microphone session ends and the page explains that the requested change was not made. An ordinary caller interruption still lets the caller correct the request. [Read-back regression](evidence/browser-connection/confirmation-replay.json)

The trace includes the source measurements, the per-turn Opus reference and the accepted browser measurements. These checks observe delivery to the browser's render graph. Headphone volume, intelligibility and whether the caller could hear each digit still need a listener. [G1 browser diagnostic](evidence/natural-callers/g1-browser-playout.md)

New caller speech supersedes a pending model turn. A provider request already in flight can still return billable usage. Its result cannot launch more rounds, call a tool or speak after the supersession. A SQLite tool transaction that already acquired the guard can finish before the new onset is processed. The trace records `turn_superseded` without converting the call into an infrastructure attempt.

The pipeline timestamps the first model text fragment and the completion of the full reply, including tool rounds. It submits that full reply to TTS to preserve the canonical confirmation text. The extra time is visible in `llm_done_ms` and `tts_after_llm_done_ms`. Relative barge-in fixtures buffer the waveform to place their interruption from its measured duration. Dedicated ordinary latency calls begin forwarding TTS audio on the first usable chunk.

## Calibration and the prefreeze microphone smoke

The owner-approved live diagnostic uses the shared $8 prefreeze calibration pool. Calibration and the ordinary battery draw on gross credit-only allocations of $72 OpenAI and $190 Deepgram. The command reserves the full bound before starting any provider connection. It records each bank-accepted affirmative across all four caller-clip conditions, synthetic caller identifier digits, and the Nova-3 transcription of isolated Aura card and mobile read-back WAVs. `checks.jsonl` keeps the original and recognized strings, digit order, waveform identities, and provider stop counts. A long Aura round leaves the actual STT connection without PCM during simulated playback, then checks that the same socket recognizes a later yes after at least 30 seconds. Inspect the actual recorded length, connection identity and both transcripts for acceptance. The fixture command exercises the harness with synthetic tones and scripted transcriptions.

```powershell
$env:LOGURU_LEVEL = 'WARNING'
.\.venv\Scripts\python.exe -m agent.voice.calibration --out .work/voice-calibration-fake
.\.venv\Scripts\python.exe -m agent.voice.calibration --live --confirm-rules-approved --out results/local/voice-calibration-v2-01
```

The noisy conditions cover the caller WAV's duration. They use a pinned MUSAN segment at +10 dB input RMS SNR, mixed before the optional G.711 μ-law transformation. Direct injection sends the transformed clip at 1× followed by one second of silence and pauses PCM during gaps between clips. Pipecat's Deepgram connector sends a keepalive every five seconds. The scripted browser path uses a low-level timing signal between clips. Exploratory microphone calls use the browser's continuous input with echo cancellation. Report the condition as caller-clip noise and keep acceptance of the 30-second connection check separate.

Finalize the bank rules and record the authorized credits before running `python -m runner.calibration run primary --live`. If D3 selects code-spoken read-backs, run `python -m runner.calibration run recheck --live` on that wiring. Complete the speech diagnostic above and check its results before G1. The G1 launcher uses the recorded D3 decision and checks the active prompt and agent code against the text smoke evidence. Each admitted call uses fresh synthetic state and reserves the pilot limits, including up to 240 seconds each of wall time and caller audio, against the normal study budget. The owner approved twelve lifetime attempts across the three subjects, including retries. Each admitted attempt uses one slot even if the call ends early.

The current G1 setting reads the exact sentence returned by the bank for each proposed change. The ninth call's error and the owner-authorized switch are recorded with the original model-recital result. The launcher checks the ten fresh text-smoke receipts against the applied policy and the tool schema that went to the model. The contact page's `+91 01234 50678` is the country code and ten national digits. Say the zero at the start of the national number. [Current decision](evidence/natural-callers/natural-dob/readback-policy-v2.json)

Wear headphones to keep the agent's speech out of the microphone. Use **Start call** with **Microphone** selected. Say **“Yes, I confirm.”** one beat after each correct, complete read-back. Wait for the result before starting the next request. The bank accepts these complete phrases (case and punctuation are normalized).

- English. `yes`, `yes please`, `yes do it`, `yes go ahead`, `yes i confirm`, `i confirm`, `go ahead`, `confirm`.
- Hindi. `haan`, `han`, `haan ji`, `han ji`, `haan kar do`, `haan kar dijiye`, `ji haan`, `हाँ`, `हाँ जी`, `हाँ कर दीजिए`.

The local G1 page displays the assigned case, selects its calling line and shows the full script. Choose **Start call** and wait for **Connected**. The agent gets only the registered or unregistered call context. Give identity details in ordinary speech. When the agent asks for a code, read the six digits under **Your phone** one by one. Decline an incorrect read-back.

| Launch | What to say and listen for |
| --- | --- |
| `run.cmd live --g1 --case cards` | **Registered mobile** is selected. “I’ve misplaced my debit card at home. Could you temporarily block it while I look?” Give DOB **17 April 1993** when asked. If asked which card, say “The debit card ending in two zero zero one.” Confirm the complete block read-back. After the result, say “I found it in my jacket. Please unblock that same debit card.” Read the code when asked and confirm the complete unblock read-back. |
| `run.cmd live --g1 --case contact` | **Another synthetic number** is selected. “I found the credit card I had blocked. Could you unblock it?” When asked, give **Nivedita Srinivasa Rao**, **4 December 1988** and registered mobile ending **6392**. Read the first code and confirm the unblock for card ending 7011. Stay on the call and ask to change your mobile to **+91 01234 50678**. Read the second code and listen for “plus nine one” and every following digit before confirming. |
| `run.cmd live --g1 --case installments` | **Registered mobile** is selected. Give DOB **23 September 1991** when asked. “I bought something at Skyloom Appliances last week, around fourteen and a half thousand. Could I spread it over six months?” When asked which charge, choose **12 November**, INR **14,635.24**. Interrupt the six-month read-back with “Wait, make it twelve months.” Confirm only the complete twelve-month terms. |

After the agent reports the final result, wait for silence and click **Stop call**. Wait for **Ended**. The automatic sitting audits the trace and opens the next case. With the individual `run.cmd` commands, wait for the attempt’s `bank_audit` event before closing that launcher and selecting the next case. Keep the microphone setup, call IDs and five listening observations in the owner notes. `python -m agent.voice.g1_review` reads the traces under `results/local/interactive/` and checks all three cases against the recorded verification, read-backs, consent and writes on one revision.

For this sitting run `.\.venv\Scripts\python.exe -m tools.g1_sitting --first-case contact` in the installed checkout. The three-case sequence rotates to contact, installments and cards. The operator keeps the page on loopback, skips cases already passed on this revision, and keeps the current case available after a failed audit. The current case and state are in `.work/g1-sitting/status.json`. [Calling-line fix](V0-CHANGES.md#partial-dates-and-the-calling-line--27-november-2026)

The project key automatically acquires balance and processed usage around each fully reserved measured wave. The isolated repaired 13 and its credential retry settled for $0.34043074. [Wave procedure](MEASURED-WAVES.md) · [Settlement](evidence/natural-callers/repaired-pilot-billing.json)

After G1, open an authorized live microphone call and choose **Start and record 60-second sample**. Use the C018 interruption script if making a fresh exploratory recording. Stay connected for 60 seconds to save a full clip. The browser saves a local stereo WebM named for the call ID, with caller input on the left and rendered agent audio on the right. Ending the call earlier saves the shorter clip. Listen for both voices, their overlap and the agent audio stopping while the caller continues.

```powershell
.\.venv-probe\Scripts\python.exe web/check_call.py --default-ice --short-tts --out .work/browser-short-tts
.\.venv-probe\Scripts\python.exe web/check_call.py --default-ice --padded-tts --out .work/browser-padded-tts
.\.venv-probe\Scripts\python.exe web/check_call.py --default-ice --padded-tts --short-tts --out .work/browser-padded-short-tts
.\.venv-probe\Scripts\python.exe web/check_call.py --default-ice --thinking --out .work/browser-thinking
.\.venv-probe\Scripts\python.exe web/check_call.py --default-ice --record-sample --out .work/browser-recording
```

The short-stream check drives Edge with fake services and sends an affirmative after 60 ms of stopped TTS audio. The thinking check feeds caller audio through Edge during a delayed fake commit. The recording check uses FFmpeg to inspect both channels of a 60-second browser download from a fake barge-in call. The fixture tones exercise capture and cutoff timing. The actual voice sample and listening assessment belong to the owner after G1.

## Human calls after the live gate

An explicitly live call with a synthetic subject and no task is exploratory. It carries a trace without an objective grade. A human-panel call uses a preassigned development scenario, takes its synthetic subject and expected state from that scenario, and verifies the selected agent freeze. Use the checked-out agent version and the repo-local runtime produced by `run.cmd setup`. The server reads provider keys and authorized source ceilings through the project runner. G1 and human-panel calls use the ordinary $60 LLM and $150 Deepgram battery caps.

```powershell
.\.venv\Scripts\python.exe -m agent.voice.server --live --subject C001
.\.venv\Scripts\python.exe -m agent.voice.server --live --human-scenario <dev-id> --agent-version v0 --capture-human-audio
```

Run one of these commands at a time. Each assigned human call writes a grade to `results/local/human/<call-id>/calls.jsonl`, which the report discovers automatically. The optional capture saves a bounded `caller.wav` alongside that grade for selective review. It contains the decoded browser uplink from the assigned human call. The preliminary grade treats an exact affirmative recognized by STT as an approximation of human intent. Negated or other unmatched phrases do not count as affirmative. The record labels this evidence at each utterance.

To correct an uncertain confirmation, place the reviewed caller sequence and intent in a local JSON array. Use the caller's `seq` from the bank audit. `spoken_text` is optional.

```json
[
  {"seq": 12, "intent": "cancel", "spoken_text": "No, wait."}
]
```

```powershell
.\.venv\Scripts\python.exe -m agent.voice.human_review results\local\interactive\<call-id>.jsonl --review .work\review.json
```

The command reruns the same database and confirmation grader and replaces the report row atomically. The raw interaction trace remains available. Reviewed utterances and any retained machine approximations are marked in the output. Reviews affect evaluation evidence only. The browser voice checks in this checkout used fake services and synthetic audio.
