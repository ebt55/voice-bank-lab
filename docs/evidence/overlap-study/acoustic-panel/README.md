# Receiver signal test on archived speech

**The released detector held on 60 of 64 waveforms with measured caller and agent speech overlap.** It also held on two controls containing no caller. The panel used eight distinct archived utterances from one synthetic caller voice. Each row below contains eight trials per schedule.

| Caller condition | Supported holds, caller starts during agent speech | Supported holds, caller starts in a natural pause | False holds, caller starts after agent ends | False holds, no caller | False holds, echo only |
| --- | ---: | ---: | ---: | ---: | ---: |
| Clean | 8/8 | 8/8 | 0/8 | 0/8 | 0/8 |
| Noise at 10 dB input SNR | 8/8 | 8/8 | 0/8 | 1/8 | 1/8 |
| 8 kHz G.711 μ-law | 7/8 | 7/8 | 0/8 | 0/8 | 0/8 |
| Noise and μ-law | 7/8 | 7/8 | 0/8 | 0/8 | 0/8 |

When the caller began during agent speech, the 30 supported holds arrived a median **100 ms** after the first overlapping PCM window, with a range of 80–300 ms. In the natural-pause schedule, all 32 callers began during measured agent silence and subsequently overlapped the resumed agent speech. Among the 30 supported holds, the median was **110 ms from caller onset** (80–300 ms), or **30 ms from the first later overlap** (10–230 ms). The detector could accumulate caller speech during the pause. [Per-condition timing](summary.json)

The four misses were repetitions of the short romanized Hindi cue *haan*. It missed in both timing schedules under μ-law and under noise plus μ-law. At the voiced placement, its noise-free reference contained 300 ms of overlapping active speech before codec processing and 170 ms through the codec. The two false holds used different matched noise segments. The detector held at 6,250 ms on the fallback-name noise-only control and at 1,020 ms on the *confirm* echo-plus-noise control. These are times on the constructed sample clock. Both controls contained zero caller speech. [All decisions and input hashes](rows.jsonl)

## Sources and controls

The selection used all six named caller-factor clips in the committed calibration archive, the first indexed English affirmative (*confirm*) and the first indexed romanized Hindi affirmative (*haan*). The archived callers used `tts-1` with the Alloy voice. The agent channel used one retained Aura mobile read-back. The development correction and its recorded *yes, I confirm* were excluded. The runner checked each archived WAV digest. Regenerating the condition with the battery's existing transform reproduced its decoded PCM bytes. Noise used the pinned MUSAN recording at 10 dB input SNR. [Source manifest](manifest.json) · [Calibration archive](../../natural-callers/voice-probe/README.md) · [MUSAN credit](../../../../battery/audio/assets/NOTICE.md)

The two speech schedules use active and quiet intervals measured on the agent waveform. The after-speech control places the first active caller window 20 ms after the agent's last active window. The no-caller control retains the matching noise segment or digital silence. The echo control adds a copy of the agent at 0.35 gain and 73 ms delay to that background, then applies the assigned codec condition. The 160 derived trials contain **134 distinct constructed microphone PCM streams**. Some no-caller and echo inputs repeat. Each trial uses the same agent recording.

The production worklets process two 48 kHz PCM channels in 128-sample quanta. The independent labels use 10 ms RMS windows and the matching noise-free caller waveform, preserving the codec condition. A supported hold requires actual caller and agent activity within the detector's preceding 120 ms. The replay stays armed throughout and ends at the local detector decision. Live microphones, multiple speakers, room acoustics, WebRTC timing, recovery and bank outcomes require separate evidence. [Node receiver driver](../../../../tools/observe_acoustic_panel.mjs) · [Matched native calls](../protocol.json)

From the repository root, use a fresh output directory to reproduce the panel offline.

```powershell
.\.probe-venv\Scripts\python.exe -m tools.receiver_acoustic_panel --out .work/acoustic-panel-repeat
```

The manifest records the source, driver and result digests. [Panel generator](../../../../tools/receiver_acoustic_panel.py) · [Released implementation](../receiver-build.json)
