# Offline receiver interruption candidates

**Retain the released receiver.** On six reserved caller recordings, the final candidate prevented five false holds on 72 controls. It also missed six genuine overlaps on the standard schedules and ten more when real caller audio was mixed with speaker echo. The release detected all sixteen. [Verified counts, case IDs and replay digests](verification.json)

| Receiver rule | Development supported / 64 | Development false / 96 controls | Reserved supported / 48 | Reserved false / 72 controls | Caller plus echo supported / 24 | Caller plus echo mistimed / 24 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Released receiver | 60 | 2 | 48 | 6 | 23 | 1 |
| Raw speech probability | 64 | 22 | 42 | 10 | — | — |
| Raw probability or corroborated release | 64 | 22 | — | — | — | — |
| Speech probability after echo subtraction | 64 | 19 | 42 | 11 | 14 | 10 |
| Require corroboration after detecting an echo path | 64 | 0 | 42 | 1 | 13 | 1 |

The two raw variants tied on development counts. The prespecified rule advanced the first. The extra 24 caller-plus-echo trials were specified for the two echo-aware variants. A supported hold requires a window of genuine caller and agent activity in the preceding 120 ms. A mistimed hold fires without that evidence even though the trial contains overlap elsewhere. [Raw rules](protocol.json) · [Echo subtraction](residual-protocol.json) · [Corroboration rule](coupled-protocol.json)

## Where the outcome changed

All experimental rules recovered the four development misses on the short Hindi *haan*. Classifying the microphone directly still produced 22 false holds on echo-only trials. Subtracting an estimate of speaker leakage from the microphone reduced that count to 19. The final rule required concurrent evidence from the released detector and the residual speech classifier once the speaker path had been measured, eliminating those development errors. [Raw development decisions](development/rows.jsonl) · [Echo subtraction decisions](residual-development/rows.jsonl) · [Final development decisions](coupled-development/rows.jsonl)

On the six reserved cues, the final rule missed *go ahead*, *haan ji*, *ji haan* and *yes do it* in noise plus μ-law. Three misses began during agent speech and three began in a natural pause before genuine overlap. It prevented two false holds after agent speech ended, two on background alone and one on echo plus noise. Both receivers still held on one echo-only control. Among the 42 standard overlaps both detected, the median paired timing change was 0 ms, with individual changes from 140 ms earlier to 160 ms later. [Raw reserved decisions](reserved-scored/rows.jsonl) · [Final reserved decisions](coupled-reserved/rows.jsonl)

On the 24 caller-plus-echo trials, the ten additional misses had a measurable timing mismatch. The residual detector proposed a hold 10–120 ms after the release proposed one. The final rule required corroboration at the release's original instant. The 13 supported holds that both receivers made occurred at identical times. Both also fired once exactly at the first overlap boundary, before observing a complete concurrent window. [Residual decisions and score digests](residual-reserved/rows.jsonl)

## Inputs and reproduction

Development replayed all 160 original trials. The reserved set used six different, prespecified recordings of the same synthetic Alloy voice, a different recorded agent, separate synthetic fan and tap backgrounds at 10 dB input SNR, and filtered speaker echoes at 103 and 151 ms. Clean, noise, 8 kHz G.711 μ-law, and noise plus μ-law were scored. The 120 standard trials contain 99 distinct microphone waveforms. The 24 extra mixtures are distinct. Timing comes from 48 kHz PCM and causal 32 ms CPU speech-model updates. Live microphone acoustics, browser inference time, audio gain changes and transaction outcomes require separate measurements. [Archived development inputs](../acoustic-panel/README.md) · [Reserved input and model hashes](reserved-scored/manifest.json)

The first reserved preflight produced zero scores. Its agent waveform had a longest interior pause of 60 ms, below the specified 80 ms minimum. An archived rendition of the same sentence supplied 100 and 140 ms pauses. All three development result files matched their original bytes after this input change. A separate run then reproduced all six scored result files byte-for-byte. [Initial preflight](reserved/preflight.json) · [Input correction and driver snapshot digest](input-erratum.json) · [Verification](verification.json)

From the repository root with the local probe environment and Node available, run the following command with a fresh output directory. The runner uses one CPU thread for numerical inference and checks each row-file SHA-256 against its archived result. [Replay driver](../../../../tools/replay_receiver_candidates.py)

```powershell
.\.probe-venv\Scripts\python.exe -m tools.replay_receiver_candidates --out .work/receiver-candidate-repeat
```
