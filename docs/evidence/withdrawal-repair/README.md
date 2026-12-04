# A cancellation within the promised second

The caller asked for a twelve-month installment plan, heard the entire proposal, said “Yes, I confirm,” then began “No, wait. Please cancel that installment plan.” Both native Chrome calls used the same four-second cancellation WAV, local speech synthesis and scripted model responses. The browser recorded the caller and rendered agent on a shared sample clock. The real agent, WebRTC transport and SQLite bank ran in both calls. Neither call used a human slot or provider credit.

| Measured from the stereo recording or bank | Original | Repair |
| --- | ---: | ---: |
| End of voiced yes to first sustained cancellation audio | 860.67 ms | 850.00 ms |
| Change committed | 1 | 0 |
| Completed change receipts | 0 | 0 |
| Cancellation identified from the decoded microphone audio | No | Yes |

In the original, the normal 300 ms onset detector skipped the short first “No.” It detected a later part of the utterance after the bank had written the change. The caller interrupted the spoken receipt. The closed-set recognizer split the negative into two unresolved chunks. In the repair the agent recognized a new onset 296.638 ms into its 599.756 ms remaining wait, revoked the proposal, then answered the cancellation. The final SQLite diff was empty. [Original event trace](before/trace.jsonl) · [Repaired event trace](after/trace.jsonl)

Only while waiting on a spoken affirmative does the v1 agent shorten Silero’s onset requirement to three 32 ms speech frames. It restores the ordinary 300 ms rule at a quiet boundary, preserving the ongoing utterance. The confidence and minimum volume thresholds stay the same. For the closed-set test recognizer, consecutive previously unresolved chunks can identify the negative only when their combined decoded waveform matches the complete recorded cancellation. Their boundaries, source occurrences, digests and comparison scores remain in the raw record. This recognizer is used for the synthetic browser pilot. Production speech uses the provider’s actual transcription. [Native regression](../../../tests/test_withdrawal_onset.py) · [Recorded endpoint chunks](after/speech.json)
