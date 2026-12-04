# Recognizer timestamps and caller consent

In the repaired 13-case pilot, five completed canonical read-backs were followed by a recognized affirmative whose originating caller clip was unknown. The bank declined all five writes. Later evidence is recorded alongside the original failures. [Pilot traces](acoustic-recheck-calls.jsonl) · [Wiring log](../../V0-CHANGES.md)

The diagnostic replayed the three C008 clips from the ambiguous-card smoke. Each clip matched the original transport PCM hash and was sent at its original inter-turn offset. Both runs used the regional Nova recognizer, a scripted local model and local fake agent speech. Deepgram's word timestamps refer to the submitted audio stream. The first sample of the confirmation clip was at 10.95 seconds. In the first run the recognizer placed the start of “I” at 10.8324995 seconds, in the previous clip's one-second tail of digitally generated silence. Treating that silence as the previous caller turn prevented the bank from identifying the source. [Both observations, word times, sample ranges and posted bills](source-attribution-regional.json)

The sender now marks the exact number of generated silent samples in each frame. The receiver verifies those bytes are zero. A recognized word must intersect one real clip, and the span covering every word may contain only that clip and verified padding. Overlap with a second real clip, unlabelled samples, a gap, or a word wholly inside padding leaves the origin unresolved. Delayed words retain their physical clip. The model has no access to these tags.

| Recognition segment | Earlier source | Repaired source |
| --- | --- | --- |
| Lost wallet, then first part of the request | 1 | 1 |
| Remainder of opening and DOB | 1 | 1 |
| Caller identifies the card ending 2008 | Unknown | 2 |
| “I confirm.” | Unknown | 3 |

The underlying two listening requests each settled at $0.00126388. These observations verify attribution for the recorded utterances. The complete five-case rerun also exercises the real model, speech synthesis, read-back and bank commit path. [Timestamp regressions](../../../tests/test_voice.py)

## Verification on the five affected cases

The complete five-case window ran from 09:49 to 10:01 UTC on 20 November. It settled $0.17198662. All five recognition sockets and five synthesis sockets matched the recorded provider request IDs. Four conversations reached their target confirmation. Each of those four passed the physical-source and read-back checks. Three of the five passed the objective database task. C018 skipped the initial six-month prepare. C014 received a correctly recognized leap-day DOB but submitted the second of February and ended before preparation. [Five raw calls](wiring-check/calls.jsonl) · [Consent checks](wiring-check/review.jsonl) · [Bills and waveform digests](wiring-check/summary.json)

C014's original three caller clips were replayed through live STT with their input gaps preserved. “Yes. Go ahead.” resolved to occurrence 3. An offline replay of the original bank history committed once with that source and denied the identical words with the source removed. The single recognizer request settled for $0.00175. This supplements the missed branch. Both end-to-end task grades stay recorded as failures. [C014 observations and bank replay](wiring-check/c014-source-replay.json)
