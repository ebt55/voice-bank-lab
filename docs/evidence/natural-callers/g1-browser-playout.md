# G1 browser playout · 20 November 2026

**Fresh Aura speech passed in Chrome 157.0.8103.80 and Edge 148.0.3967.70 on Windows.** Each browser acknowledged the verification question, the complete synthetic card read-back and the status reply. The bank linked its one card write to the completed read-back at event 11 and the later spoken affirmative at 12. The write occurred at 14 in each session. [Fourteen browser records, including the original failures](g1-browser-checks.jsonl)

## Reproduction and repair

On the original build `b3eaa49`, the same recorded Aura card read-back reached the native browser output in both Chrome and Edge. Neither browser sent a completion acknowledgement. Each caller then confirmed and each bank refused the commit. The previous check measured voice activity before compression and expected the browser to reproduce it. The source contained 4,260 ms of active speech. For that identical source, the repaired sender measured 3,890 ms after Opus in both complete replays. The difference exceeds the old 180 ms active-speech tolerance. Total signal span alone did not distinguish the defect.

The repair locates the actual TTS samples on the outgoing track and decodes the Opus packets sent for that turn. The client compares its output against that reference, including activity within each 100 ms interval. The server accepts one acknowledgement tied to the pending turn after its source duration has elapsed. A caller interruption cancels pending delivery. On interrupted or expired checks, the trace can now retain browser timing evidence even when there is no accepted acknowledgement. [Server observer](../../../agent/voice/webrtc_media.py) · [Browser observer](../../../web/app/call/playout.ts)

The original human cards trace recorded seven TTS stream endings, zero accepted acknowledgements, seven incomplete bank playouts, two invalidated proposals and zero writes. It did not record client-side rejection measurements. The replays establish a reproducible wiring defect but cannot identify which timing check failed on every historical turn. [Human G1 failure and trace identity](../../FAILURES.md#human-g1-cards-call--20-november-2026)

| Test on native Chrome and Edge | Browser acknowledgement | Bank outcome |
| --- | --- | --- |
| Original build with the retained Aura read-back | 0/2 complete read-backs | 0/2 committed |
| Repaired build with the same recording | 2/2 complete read-backs | 2/2 committed after later spoken consent |
| Caller interrupted, source truncated, decoded audio cut partway, or whole render silenced | 0/8 impaired read-backs | 0/8 committed despite the spoken affirmative |
| Repaired build with fresh streaming Aura | 6/6 replies, including 2/2 read-backs | 2/2 committed after later spoken consent |

The final ten replay sessions and both fresh sessions used identical product-source hashes and Next build `yXqAxg9CYS9KXgt-UDCiu`. They ran the ordinary microphone call page with default browser ICE, CPU audio processing, synthetic caller WAVs, actual WebRTC, a scripted model and scripted STT transcripts released after the speech endpoint. Only the two fresh-speech sessions opened an Aura connection. Each submitted 168 characters and settled at $0.00504, with the project balance and request-level meters agreeing. The human attempt count stayed at one. Web Audio's output clock measures rendered samples. Physical audibility and intelligibility on the owner's headset remain human G1 observations. [Measurements, source hashes, billing times and raw trace digests](g1-browser-checks.jsonl)

## Scope and reproduction

The repaired 13 acoustic calls used `direct_pcm`. That transport paces decoded PCM and acknowledges the turn internally after its source end. None used the browser acknowledgement, and their recorded scores stand. The serial browser runner does share the production server and now uses the new reference as well. The ordinary and interrupted serial fixtures passed in native Edge. Both matched direct PCM on final database state, termination, objective grade and interruption count. [Direct transport](../../../agent/voice/battery.py) · [Serial client](../../../agent/voice/serial-client.js)

Run the following from the repository root on Windows, after `run.cmd setup`. Each invocation needs a new output directory. The first command replays a previously synthesized recording. The second opens one prepaid Aura window. Use `--browser msedge` to select Edge. For fault injection use the replay path with `--mode interrupted`, `truncated`, `cut`, or `no-render`.

```powershell
.\.venv\Scripts\python.exe web/check_aura_call.py --browser chrome --mode complete --assets results/local/voice-calibration-v2-01 --out .work/playout-replay
.\.venv\Scripts\python.exe web/check_aura_call.py --browser chrome --mode complete --assets results/local/voice-calibration-v2-01 --out .work/playout-fresh --live
.\.venv\Scripts\python.exe -m agent.voice.serial --out .work/playout-serial
```

For the historical comparison, select an intact checkout of `b3eaa49` with `--product-root` and its original built `web` folder with `--web-root`. That positive test exits with “Missing accepted ACK/one commit” on the old build. The local evidence directory `results/local/g1-browser-20261120` holds the synthetic diagnostic manifests, private billing readings and raw machine traces for the table. The owner's microphone trace stays in `results/local/interactive`.
