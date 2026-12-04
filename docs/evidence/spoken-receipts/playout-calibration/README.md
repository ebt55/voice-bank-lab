# Recorded confirmation playback

These local Windows calls replay one bank-authored request to block the fictional debit card ending in 2001. A recorded caller supplies the date of birth and affirmative. Silero detects the speech boundaries. Fixture transcripts and a scripted model exercise the bank, WebRTC, Opus and browser output without a provider dispatch or a human microphone call. This fixture ends at the bank outcome. The recorded installment journey also plays the subsequent bank-authored receipt. [Corrected installment recording and trace](../corrected/)

The ordinary complete trial asks whether the later affirmative produces one write. Three controls interrupt the request early, cut the rendered audio partway, or remove the spoken tail. Each control requires an attempted commit and zero writes. A supplementary control silences the entire rendered reply. It uses a Web Audio recording as the caller input. The main four cases use Chromium's file-backed capture device and the authenticated loopback relay.

The server's Opus decoder supplies a private expected speech span, active duration, 100 ms activity bins and 10 ms active runs. The browser gets an opaque turn challenge. Its AudioWorklet measures the buffers it writes, including silence. Its receiver reports only windows crossed by the output clock. The server checks the turn, the signal measurements and the elapsed time before recording completed playback. The results describe the local digital output path. Physical listening quality and performance with live recognition or a live model require separate observations.

**The final native matrix passed 8/8.** Both complete calls committed and all six impaired calls left the card unchanged. In two additional silent-output trials, Chrome and Edge each observed zero active output windows and the bank refused both writes. In both complete calls on build `AMl_auNcqy0TkYIOoUVfD`, the bank recorded the played confirmation at event 9, the caller's affirmative at 10 and the single card change at 12. The figures below are milliseconds. The receiver measured zero uncovered intervals in both calls.

| Browser | Opus span / active | Receiver span / active | Observed quiet tail | Confirmed repeated clock stamps |
| --- | ---: | ---: | ---: | ---: |
| Chrome 158.0.8127.37 | 4,970 / 3,900 | 4,960 / 3,900 | 140 | 7 |
| Edge 148.0.3967.70 | 4,970 / 3,910 | 4,960 / 3,900 | 150 | 0 |

Three earlier eight-case batches each refused one complete recording. Chrome refused the full case in the first two batches. Edge refused it in the third. Each batch rejected all six impaired calls. An independent sample recorder then showed Chromium sometimes invoked the worklet twice with the same frame timestamp and advanced two quanta on the following invocation. Both invocations supplied audio buffers. The final receiver retains the second buffer and measures it only when the next native timestamp confirms the exact catch-up. An unresolved timestamp or a missing render quantum invalidates delivery.

The separate serial Edge command used generated acoustic fixtures. An initial run timed out on its first case and left the second unrun. After the clock fix both cases passed with four observed assistant turns each and one scheduled interruption across the pair.

The manifest records every command, denominator, available source digest and false refusal. The per-attempt data link each result to its raw local trace and report digests. The final trace excerpts include both measured and expected activity, the field names observed on the wire and the bank decision. The manifest also identifies the archived WAV inputs by checksum. [Manifest](manifest.json) · [Attempts](attempts.jsonl) · [Final trace excerpts](trace-excerpts.jsonl)

To repeat the four primary cases on both browsers, use a fresh local output directory. Run the local web build from `web`, then run these commands from the repository root.

```powershell
.\.probe-venv\Scripts\python.exe -c "from zipfile import ZipFile; z=ZipFile('docs/evidence/natural-callers/voice-probe/voice-calibration-v2-01.zip'); names=['agent-card.wav','caller-registered-dob-clean.wav','affirmative-14-clean.wav','caller-card-clean.wav']; [z.extract(n,'.work/playout-inputs') for n in names]"
.\.probe-venv\Scripts\python.exe web/check_confirmation_replay.py --browser both --case all --assets .work/playout-inputs --out .work/confirmation-playback-repeat
```
