# Two live-speech C018 calls

**The repair bound the affirmative to the caller’s recorded audio and the bank made the intended conversion. Chrome’s terminal receipt observation failed verification. Both original end-to-end grades remain failures.** [Two-call stage report and original file hashes](report.json)

| Stage | Original call | After source repair |
| --- | --- | --- |
| Final live transcript source occurrences | Both unbound | Request 1, affirmative 2 |
| Exact twelve-month proposal | Playback accepted | Playback accepted |
| Later affirmative | Present in browser input, untrusted by bank | Present after playback, bound and trusted |
| Complete SQLite state | Zero changes | One conversion, exact purchase and installment rows |
| Terminal audio | Refusal playback accepted | Receipt generated from the correct facts, playback acknowledgement rejected |
| Terminal Chrome RTP counters | Both Opus directions recorded | Unavailable after peer disconnect |

On the second call, the separate browser-input and decoded server recordings matched the opening request and affirmative with spectral similarities of 0.9981 and 0.9918. The bank audit links the completed proposal at sequence 15 to the affirmative at 16 and the state change at 19. Commit result 21 contains the exact receipt. The final database diff matches the complete expected transaction, including the 1,365.91 rupee final installment and 16,391.47 rupee total. [After-repair trace](../live-speech-receipt-after/trace.jsonl)

The receiver submitted a 32,970 ms terminal signal span with 25,240 ms active, against a private expected span of 34,550 ms with 26,650 ms active. A separate measurement on the browser’s right-channel recording found 32,960 ms first-to-last activity and 25,290 ms active. The server rejected the observation before the connection closed. Decoded microphone PCM and browser output establish media in both directions. Final packet counts on the second call and physical listener comprehension remain unknown. [Original failed grades](../live-speech-receipt/result.json) · [After-repair failed grade](../live-speech-receipt-after/result.json)

A separate offline C018 control opened a temporary SQLite database, committed the conversion and marked its receipt playback incomplete. Requesting the same committed proposal again in that test session returned the identical receipt stored in SQLite. The bank still had one state change. Neither recorded call requested a replay. This control covers bank retrieval within one session. [Verifier and control](../../../tools/live_receipt_stages.py)

```powershell
python -m tools.live_receipt_stages --check
python -m unittest tests.test_live_receipt_stages
```
