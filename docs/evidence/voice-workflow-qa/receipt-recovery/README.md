# Native receipt recovery on 28 November 2026

Chrome 158 and Edge 148 each ran five synthetic calls over loopback WebRTC with v1. Each of the ten calls recorded one verified installment change. Four spoken receipts reached verified delivery, including two that completed on a second playback of the cached audio. The model and speech fixtures ran locally and made zero provider requests. [Sealed results](summary.json)

| Receiver condition | Calls | Writes | Cached replays | Verified receipts |
| --- | ---: | ---: | ---: | ---: |
| Healthy playback | 2 | 2 | 0 | 2 |
| Three-second mute on first playback | 2 | 2 | 2 | 2 |
| Three-second mute on each playback | 2 | 2 | 2 | 0 |
| Caller interrupted replay | 2 | 2 | 2 | 0 |
| Caller hung up during replay | 2 | 2 | 2 | 0 |

Three earlier attempts stopped after the bank verified identity and listed purchases. The fixture model had expected the caller’s message to be last and could not start from those tool results. All three recorded zero writes. After the fixture repair, one Chrome hangup attempt timed out at the caller selector before call admission. Its fresh run completed. [Acquisition history and hashes](capture-history.json)

From the repository root, use the voice Python environment to regrade the captured audio, browser events, server traces and bank changes.

```powershell
python -B web/check_receipt_pcm_replay.py --check --root docs/evidence/voice-workflow-qa/receipt-recovery
```
