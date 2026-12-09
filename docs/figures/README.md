# Product and evaluation figures

The [bank architecture diagram](bank-architecture.png) follows a spoken turn, an account change and a graded call. Its [editable vector source](bank-architecture.svg) carries an accessible text description. The [animated Chrome preview](bank-call-demo.gif) shows the local scripted card-unblock fixture. It is a historical v1 capture, and its header still shows the project's former name, Voice Agent Battery. The [product film and source notes](../media/README.md) identify the separate calls heard in the walkthrough.

## Historical benchmark figures

[Policy comparison](text-to-voice.png) · [Animated ranking](text-to-voice.gif) · [Blind confidence intervals](blind-audio.png) · [Confirmation path](confirmation-path.png)

## Reproduce the figures

The headline reads the scenario-weighted change and raw pass counts from `ranking-reversal.json`. Public text has 136 complete scenario pairs. Blind audio has 60 scenarios with three repeats per arm and condition. The interval chart uses same-wave paired estimates, pointwise 95% scenario-bootstrap intervals and Holm-adjusted paired t-test p-values. [Figure data](../evidence/ranking-reversal.json) · [Recompute the inputs](../../tools/ranking_reversal.py)

From the repository root, use the reporting environment with Matplotlib 3.11.1 and Pillow. The shipped files were rendered with Pillow 13.0.0. These commands write a separate local copy for comparison.

```powershell
python -B -m tools.ranking_reversal --check
python -B -m tools.render_ranking_figures --out .work/ranking-figures
```

The renderer selects the original Segoe UI, Georgia and Consolas family when available. Otherwise it uses Matplotlib’s bundled DejaVu fonts. `--portable-fonts` selects DejaVu explicitly. The headline still is 1280×760. The 960×570 GIF has a 4.77-second loop and holds on the fully labeled result. The interval still is 1856×1174 and the confirmation-path diagram is 1280×840. Font and library versions can affect raster bytes. [Renderer](../../tools/render_ranking_figures.py) · [Reporting dependencies](../../reports/requirements.txt)

## A 71-second edit

| Timeline | Picture and sound |
| --- | --- |
| 00:00–00:11 | Play the complete historical receiver excerpt at its original speed. First put “Original error · raw currency abbreviation” on screen. The engine says something like “inner” and drops a thousand from the interest. Let the viewer hear it. The captioned film is a historical render titled with the project's former name, Voice Agent Battery. [Captioned original](../../web/public/showcase/media/incident-with-captions.mp4) · [English cues](../../web/public/showcase/media/captions.vtt) |
| 00:11–00:22 | Reveal the two amounts. The voice said ₹756.23, the bank recorded ₹1,756.23 interest, the caller said yes and the original grader passed. Show the 12-month plan and its `interest_paise = 175623` field. [Original simulated bank result](../evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/result.json) |
| 00:22–00:35 | Play the separate Chrome offer with rupees and paise. Label it as a different call. Its number audit passed and its caller later withdrew. The current system renders the currency in words before synthesis. [Normalized recording](../../web/public/showcase/audio/normalized-1756-pass.mp3) |
| 00:35–00:46 | Show what protects a bank change. The numeric checker listens to outgoing audio, the receiver acknowledges playback, and the caller confirms. In three controlled full-offer replays the original bad audio produced zero writes. Two faithful recordings produced one each. [Confirmation diagram](confirmation-path.png) · [Replay outcomes](../evidence/readback-number-fidelity/full-turns.json) |
| 00:46–00:59 | Show the paired ranking figure. The policy that won the public dev set lost on 60 independently written callers. In clean speech the baseline finished 128/180 and the tuned version 80/180 under limits sized on the baseline. [Ranking animation](text-to-voice.gif) · [Completion counts](../BENCHMARKS.md) |
| 00:59–01:11 | On the same 13 familiar callers, the baseline passed three clean live calls and the tuned policy five. The cause of the blind loss remains open. End on the local player with a small “By Ebin” credit. The viewer can listen and inspect the bank outcome. [Matched-input study](../evidence/matched-input/README.md) · [Listening room](../listen.html) |

For an interruption cutaway, the silent animation shows one historically measured Chrome pair. It is a historical render titled with the project's former name, Voice Agent Battery. The old proposal played for 1,280 ms after caller onset before the receiver change and 90 ms after. The reconstructed rupee examples in the reader have their own timing. [Measured interruption](../../web/public/showcase/media/interruption.gif) · [Receiver study](../OVERLAP-STOP.md)
