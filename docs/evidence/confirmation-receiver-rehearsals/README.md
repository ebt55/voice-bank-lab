# C029 receiver rehearsals

Both calls used a local Chrome WebRTC connection, a synthetic caller, a scripted model, waveform-based local transcription, and Windows speech synthesis. They made zero paid provider requests. The funded qualification has its own calls and grades. [Rehearsal comparison](comparison.json) · [Funded qualification](../live-confirmation-boundary/)

| Run | Card-selection question | Caller confirmation | SQLite and receipt |
| --- | --- | --- | --- |
| `bd4b55d` | Receiver reported a 5.334 ms clock gap. | Caller stopped before card selection. | Zero writes. |
| `87f374a` | Receiver confirmed complete delivery. | The noisy affirmative began 400.667 ms after the receiver acknowledged the bank terms. | One C029 debit-card block and a verified receipt. |

The first capture retained two additional output buffers with the same native timestamp. The successful rehearsal had no such consecutive repeats. Replaying the first capture isolates the receiver change. [Original files and hashes](before/manifest.json) · [Successful run and hashes](after/manifest.json) · [Recorded-clock replay test](../../../tests/test_receiver_clock_replay.py)

From the repository root, run `python -m tools.confirmation_receiver_rehearsals --check`. The check opens SQLite read-only, verifies the raw stereo captures and acquisition manifests, and recomputes the consent timing and receipt from the recordings.
