# Recovering a committed spoken receipt

The public all-live C018 call committed one twelve-month installment plan. Its first reply, the proposed terms, received an accepted render acknowledgment. Chrome also sent an acknowledgment for the terminal receipt. The server rejected that second acknowledgment and recorded an unverified delivery. [Original assessment](evidence/live-speech-receipt-after/result.json) · [Original server trace](evidence/live-speech-receipt-after/trace.jsonl)

| Measured quantity | Proposed terms | Terminal receipt |
| --- | ---: | ---: |
| Sender Opus activity span | 30,330 ms | 34,550 ms |
| Receiver-reported activity span | 30,340 ms | 32,970 ms |
| Activity span measured again from receiver FLAC | 30,340 ms | 32,960 ms |
| Active audio, sender / receiver report | 22,120 / 22,050 ms | 26,650 / 25,240 ms |
| Leading quiet on sender Opus / receiver first signal after turn start | 10 / 68.7 ms | 300 / 1,990 ms |
| Quiet tail on sender Opus / receiver acknowledgment | 60 / 140 ms | 110 / 140 ms |
| Receiver elapsed time from its first signal | 30,480 ms | 33,110 ms |
| 100-ms regions outside the existing tolerance | 0 of 304 | 109 of 346 |
| Audio-clock drift against browser performance time during the turn | 1.5 ms | 6.2 ms |

The terminal receipt’s signal span was 1,580 ms shorter in the receiver report, and its active audio was 1,410 ms shorter. Its first report supplied 33,110 ms against a minimum total elapsed time of 34,659 ms. The submitted proof identity matched, the tail was long enough, and the continuous stereo capture had no missing frames. Both replies fit within the 59-second source limit, the browser’s 60-second observation window and the sender’s 64-second observation ring. [Recomputed measurements](evidence/receipt-render-recovery/original-analysis.json)

Matching successive 2.4-second activity windows shows a changing offset through the first ten seconds of the receipt. During the final 22 seconds, the receiver’s activity pattern tracks the sender at an offset near 1.59 seconds. The browser sample clock and performance clock differ by 6.2 ms from turn start to proof challenge. The packet counter snapshot was empty following closure, and the original pre-Opus waveform was not retained. The underlying packet or decoder behavior and the words heard in the affected interval remain unresolved.

The first receipt acknowledgment arrived at 89.436 seconds on the server clock. The client reported its verification deadline at 99.286 seconds and closed the audio path. Its FLAC ends at 99.408 seconds on the capture clock. The server recorded the disconnected peer at 131.389 seconds on its own clock. [Original receiver capture](evidence/live-speech-receipt-after/browser.json)

## Recovery on a new call

The server retains a terminal receipt’s original synthesized PCM in memory when it matches the bank’s durable, undelivered receipt. A failed first delivery can trigger one replay over the same WebRTC audio track. The browser arms a new render attempt before the server sends any cached samples. The second attempt gets a fresh proof challenge and must meet the same private Opus comparison as the first. The logical bank receipt, proposal and committed state stay linked throughout.

Replay uses the remaining lifetime of the original call and its speech allowance. It adds no model or synthesis request. A second mismatch or exhausted allowance explicitly records unverified receipt delivery. Interruption, hangup and a lost route can end the attempt. The transaction is already committed, so replay never calls the bank to perform it again. Proposal read-backs keep their original confirmation rules.

## Native control evidence

Each control uses a local synthetic caller, a scripted model, a fresh copy of the public account and the production microphone, receiver and WebRTC paths. The two local audio clips come from the right channel of the retained real Aura call. The control sender resamples those retained samples to 24 kHz. A positive replay verifies transport of that defined source. It does not establish which words reached the listener during the original live call.

Each of the ten assigned calls ran to an observed bank and receiver outcome. Chrome 158.0.8127.37 and Edge 148.0.3967.70 each completed all five controls. All ten had exactly one authorized change to the seeded account. Four receipts reached verified delivery, including both cases with recoverable loss. The original transaction remained recorded in the other six calls. The controls made zero provider requests. [Native control manifest and counts](evidence/receipt-render-recovery/summary.json)

| Condition | Calls | Cached replays | Verified receipts | Receiver evidence |
| --- | ---: | ---: | ---: | --- |
| Intact receipt | 2 | 0 | 2 | Both first attempts passed |
| Three seconds muted on first attempt | 2 | 2 | 2 | Both initial attempts failed and fresh proofs passed on replay |
| Three seconds muted on both attempts | 2 | 2 | 0 | Both attempts failed in each browser |
| Caller speaks during replay | 2 | 2 | 0 | Both traces show interruption after speech appears on the caller channel |
| Caller hangs up during replay | 2 | 2 | 0 | Both traces show caller hangup before a second proof |

Every replay used the same cached 798,480 samples, or 33.27 seconds at 24 kHz. Each receiver mute covers three real seconds of post-gain audio, including over 2.9 seconds of checked digital silence. Each raw case contains the two-track recording, receiver sample clock, server trace, exact cache hash and final SQLite change. The hangup case saves the recording just before clicking Stop. The server trace records receipt replay followed by caller hangup. [Edge double-loss server trace](evidence/receipt-render-recovery/msedge/double/trace.jsonl)

The capture helper originally waited 15 seconds after clicking Stop for the server to finish writing its audit. That setting covered Chrome healthy, recover and double, and Edge healthy and recover. In Chrome double, the server marked the second delivery unverified at 131.596 seconds, received hangup at 134.011 seconds and wrote the final database comparison at 157.034 seconds. The helper’s 15-second wait expired during shutdown. Its cleanup retained the original stereo recording, client events, final server trace and control file. Regrading those files confirmed both rejected deliveries and the single original write. [Chrome double-loss trace](evidence/receipt-render-recovery/chrome/double/trace.jsonl) · [Chrome double-loss capture](evidence/receipt-render-recovery/chrome/double/browser.json)

The helper allowed 45 seconds for the subsequent Edge double and for both browsers’ barge and hangup calls. This wait starts after the recorded interaction and leaves the browser play-out deadline and original call budget in force. The capture history identifies each recording by its control file hash. [Acquisition history](evidence/receipt-render-recovery/capture-history.json)

Recomputing the original acoustic comparison and regrading the ten control cases require the archived evidence. A fresh native case uses a new local directory and an existing local production web build. After capturing all ten cases in a new directory, `python web/check_receipt_pcm_replay.py --seal --root <directory>` binds them to that build and its compiled call page.

```sh
python -m tools.receipt_render_analysis
python web/check_receipt_pcm_replay.py --check
python web/check_receipt_pcm_replay.py --browser chrome --case recover --root results/local/receipt-render-example
python -m unittest tests.test_cached_receipt_playout tests.test_webrtc_media tests.test_voice_server -q
```
