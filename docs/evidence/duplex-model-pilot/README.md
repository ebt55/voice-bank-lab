# Terminal receipt audio across the 18 assigned calls

**All 12 conversion calls produced terminal browser audio closer to the independently recorded C018 receipt than to either proposal recording.** All 18 assigned calls had a complete terminal recording. The two comparison phrases use the same purchase and terms, and the conversion receipt lasts 29.69–29.70 seconds from first to last active window. [Per-call scores, frame bounds and capture hashes](receipt-audio-similarity.json) · [Pilot design and outcomes](../../DUPLEX-MODEL-PILOT.md)

| Terminal recording | Calls | Similarity to independent receipt | Similarity to independent proposal | Similarity to same-call preceding proposal |
| --- | ---: | ---: | ---: | ---: |
| Completed conversion | 12 | 0.9866 to 1.0000 | −0.0002 to 0.0109 | 0.0021 to 0.0162 |
| Withdrawal reply following a proposal | 5 | 0.0003 to 0.0005 | 0.0006 to 0.0008 | 0.0003 to 0.0013 |
| Reply without any proposal, slot 13 | 1 | −0.0026 | 0.0041 | No preceding proposal |

The reference is the earlier ordinary C018 call, recorded independently of the 18 paid model calls using the same local synthetic agent voice. Its browser output contained the proposal on turn 1, frames 531392–1947872, and the completed receipt on turn 2, frames 2157632–3582752. Frame intervals start at the first active right-channel window and exclude the end frame. [Reference browser clock](../spoken-receipts/ordinary/browser.json)

For every call the verifier checks the FLAC and journal digests against the saved capture and checks the decoded stereo PCM against the worklet hash. The last received assistant start and completion bound the terminal turn. Within each such turn, independent 10 ms measurements at 0.004 full-scale RMS identify the first and last active right-channel windows after the browser's render gain. The bank audit and final SQLite diff identify conversions. The proposal attached to the converted transaction identifies the preceding completed turn, including the replacement proposal in corrected calls. All six calls with zero changes were scored against the independent recordings.

The score compares patterns in nine frequency bands over 100 relative times across the full utterance and weights the normalized correlation by the ratio of shorter to longer duration. These measurements distinguish the recorded receipt and proposals. They provide no individual-digit recognition or human-comprehension measure. [Verifier](../../../tools/receipt_audio_similarity.py) · [Shared spectral score](../../../tools/duplex_evidence_review.py)

The CI command reproduces the comparison offline from the original captures using one CPU worker.

```powershell
python -m tools.receipt_audio_similarity --check
```

To generate a separate report, supply a fresh filename.

```powershell
python -m tools.receipt_audio_similarity --out .work/receipt-audio-replay.json
```
