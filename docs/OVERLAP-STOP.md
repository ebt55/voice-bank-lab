# Interrupting a spoken installment proposal

The caller requests a six-month installment plan for a fictional purchase, hears the old term, interrupts and asks for twelve months. The second proposal requires its own completed browser readback and a fresh affirmative. This study measures how long the old audio continues after the caller starts speaking, and checks what the bank ultimately writes.

## Corrected calls

| Browser | Before, three repetitions | After, same three inputs | Before → after median |
| --- | --- | --- | --- |
| Chrome 158.0.8127.37 | 1,280, 1,270, 1,270 ms | 90, 90, 90 ms | 1,270 → 90 ms |
| Edge 148.0.3967.70 | 1,310, 1,280, 1,250 ms | 90, 100, 100 ms | 1,280 → 100 ms |

The median paired reduction was **1,180 ms** across six matched pairs, with a range of 1,150–1,220 ms. All six had old-agent audio active in the measured caller-onset window in both versions, with zero missing stereo frames. Every pair had identical caller WAV hashes, relative schedules and intended agent PCM hashes. All twelve corrected calls revoked the six-month proposal, committed precisely one twelve-month conversion and played a receipt whose amounts matched SQLite. These repetitions cover one recorded correction on one Windows PC. [Paired observations](evidence/overlap-study/summary.json) · [Per-call measurements](evidence/overlap-study/measurements.json)

**First Chrome pair.** The caller is on the left and the agent is on the right. In the baseline recording, sustained caller speech starts at 27.550 s and the old voice continues to 28.830 s. In the candidate, sustained caller speech starts at 27.591 s and the old voice ends at 27.681 s. The canonical server interruption message arrived 1,271 ms after caller onset in both calls. The candidate logged a receiver hold at 90 ms and muted the rendered audio while the canonical voice pipeline finished handling the correction.

The first Edge pair measured 27.601–28.911 s before and 26.801–26.891 s after. Both recordings received the canonical server interruption 1,308 ms after measured caller onset.

## Completion and false cuts

| Outcome | Baseline | Receiver candidate |
| --- | ---: | ---: |
| Recorded / assigned | 10 / 10 | 10 / 10 |
| Corrected calls with the single correct write and played receipt | 6 / 6 | 6 / 6 |
| Ordinary calls completed without a false cut | 2 / 2 | 2 / 2 |
| Nuisance calls completed without a false cut | 2 / 2 | 2 / 2 |
| False receiver holds / control calls | 0 / 4 | 0 / 4 |
| Rejected commit attempts / all attempted commits | 0 / 10 | 0 / 10 |

The tap reached the recorded microphone at 0.100–0.103 RMS in all four nuisance calls, with agent output active in all four 10 ms tap windows each time. The fan measured 0.01795–0.01799 RMS, overlapping active agent output in 51–53 of its 55 windows per call. The baseline and candidate both completed the readback and delivered the final receipt in every nuisance call. The original PCM digests and bidirectional loopback Opus counters verified for all 20 recordings. No assigned call was retried. [Chrome candidate control](evidence/overlap-study/after/chrome/01/nuisance/measurement.json) · [Edge candidate control](evidence/overlap-study/after/msedge/01/nuisance/measurement.json)

## Measurement

Chrome and Edge run separately on the same Windows PC. Each version gets three corrected calls in each browser. Each browser also gets one uninterrupted call and one call with two deliberate nonspeech sounds. The caller audio sources, bank seed, intended readbacks and relative interruption schedule are fixed. The correction starts 15.5 seconds after the browser first detects rendered speech. The synthetic model makes the same tool decisions throughout. STT matches known clips at real Silero endpoints. Windows System.Speech generates the agent audio and the browser carries both directions over loopback WebRTC. The physical speaker is muted. [Fixed protocol](evidence/overlap-study/protocol.json)

The stereo FLAC preserves the caller input on the left and the remote output after the browser’s gain control on the right. Both channels share the same 48 kHz AudioContext clock. Starting at the scheduled correction buffer’s first frame, the analysis divides both channels into 10 ms windows. Caller onset is the start of the first three consecutive windows with RMS at least 0.012. Old-agent stop is the end of the last remote window with RMS at least 0.004 before the replacement turn. Its difference from onset is reported at 10 ms resolution. An onset in a natural pause is reported separately. An unobserved clock interval disqualifies that timing value. [PCM analysis](../tools/overlap_measurement.py)

The ordinary control requests twelve months from the start. The nuisance control sends a 40 ms decaying tap at 2.05 s of playout and a separate 550 ms fan-like sound at 5.05 s. The fan’s input RMS is 0.018. Both actions are measured against the recorded waveform. The affirmative has the same source in both controls and follows the complete sender reference. Each control requires zero premature receiver holds, full delivery and exactly one twelve-month conversion with the correct receipt. The two sounds in a single call share a result. [Browser harness](../web/check_overlap_timing.py)

## Reproduction

Eight additional archived synthetic utterances were replayed through the actual receiver worklets in clean, noise, μ-law and combined conditions. The receiver held on 60/64 overlaps. A short Hindi *haan* accounted for the four misses after μ-law compression. Two out of 96 controls with no overlapping caller speech also triggered a hold, each on a different noise segment. This separate test measures a detector decision on PCM. The native recordings above measure the audio that actually continued in Chrome and Edge and the resulting bank transaction. [Condition table, input reuse and limitations](evidence/overlap-study/acoustic-panel/README.md)

We kept the released detector after testing a secondary speech classifier. On the original signals the candidate reached 64/64 genuine holds and 0/96 false holds. On six reserved synthetic utterances it reduced false holds from 6/72 to 1/72, but detected 42/48 ordinary overlaps and 13/24 caller-plus-echo overlaps. The released detector detected 48/48 and 23/24. The independent offline replay reproduced all six result files byte for byte. [Reserved results, earlier variants and exact reproduction](evidence/overlap-study/acoustic-candidate/README.md)

A full recreation uses the archived five-file overlay and two local checkouts at commit `171f716d65c864a34f82f1881678fa7ea36cb832`. Apply the overlay to the candidate checkout. It contains the four media changes and the caller observation helper. Build each loopback client with `npm run build` in its `web` directory using the pinned local dependencies. Both arms use the baseline bank, agent and fixed tool decisions. [Receiver build](evidence/overlap-study/receiver-build.json)

```powershell
python web/check_overlap_timing.py --phase before --product <baseline-checkout> --out <new-study-directory>
python web/check_overlap_timing.py --phase after --product <candidate-checkout> --out <new-study-directory>
python web/check_overlap_timing.py --out <new-study-directory> --summarize
python web/check_overlap_timing.py --check
python -m unittest tests.test_overlap_measurement -v
```

Each assigned directory keeps original stereo audio, decoded uplink, browser clocks, speech provenance and server trace when the call produces them. An existing directory records an attempt and is never overwritten. The offline summary reads the audio and bank audit again. The paired timing denominator includes only matching stimuli that actually overlap. Receipt and control counts include all recorded attempts.

Each call opens a fresh browser, peer, bank and voice pipeline. The eight standard baseline calls ran through the original standalone driver in fresh Python and Next.js processes. The dedicated collector reuses its outer process for the candidate and the nuisance calls. The timing window starts during active playback, after source generation and setup. The ZIP comparison verifies the same bank, agent, fixture and voice core in both arms. A development client was superseded after a late-affirmative test and had zero native after-arm attempts. [Source comparison](evidence/overlap-study/source-comparison.json) · [Superseded build](evidence/overlap-study/superseded-candidate.json)
