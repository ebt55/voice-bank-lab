# G1 cards confirmation and STT language

**Keep the closed affirmative matcher. For a caller who explicitly chooses English, compare Nova-3 English to the current multilingual recognizer on the same recordings.** G1 and the battery currently have no language selection. Both use Nova-3 multilingual so callers can switch between English and Hindi. The call metadata identifies a simulated phone line and conveys no language preference. [Study language decision](../../history/M0-CHECKS.md) · [Bank rules](../../../bank/RULES.md)

## What happened on the cards call

The speaker reports saying “Yes, I confirm”. At bank event 27, the recorded final was “Yes ఐ కన్ఫర్మ్”. The Telugu-script words are a phonetic rendering of the English phrase. Unicode normalization preserves those words. The bank classified the whole utterance as `other`. The trace records Nova version `2026-10-16.2` but has neither word-level language or confidence nor a retained microphone waveform for this utterance. Its transcript cannot establish what English-only STT would have returned.

Both prepared card blocks had already closed because their playback was interrupted (events 12 and 24). The matcher recognized three full English affirmatives (13, 25, 31) and a bare affirmative (17). The bank denied both attempted commits and the card stayed active. The private source is session `a609fb676ee54f28936c5fd9ecfa7970`, SHA-256 `e5f6fc89ba6ae70f0360aa4e5fc42069c97a7ed28ae796b1f83328846806d63b`. [Failure log](../../FAILURES.md#human-g1-cards-call--20-november-2026)

## Evidence for choosing the language setting

In the F4 probe the synthetic full English confirmation passed all four conditions on the multilingual recognizer. Bare “yes” passed in clean and noisy audio and produced no endpoint in the two codec conditions. Across the 96 conditioned caller checks, no final contained Telugu script. These four renditions of one synthetic speaker offer limited evidence about Ebin’s microphone. [F4 results](voice-probe/README.md)

Deepgram’s `language=en` restricts recognition to English. Nova-3 multilingual supports English, Hindi and Telugu, including switching languages within a stream. English–Hindi language hints bias detection and can still produce other languages. An explicit English selection would let the recognizer constrain its predictions before the consent decision. Dropping unknown words after “yes” or general transliteration would expand what can authorize an action. [Language selection](https://developers.deepgram.com/docs/language) · [Multilingual recognition and hints](https://developers.deepgram.com/docs/nova-3-language-prompting)

A deployment check for an English option should run the same declared English recordings through both recognition settings with identical VAD and audio conditions. Include full affirmatives, negation, reversal, questions and agreement to a different detail, plus Hindi–English controls to check routing. Count positive recognition and false authorizations separately. The bank rejects “can I confirm?” and “I confirm the date only”. Its existing punctuation normalization treats “I confirm?” as “I confirm.”. That limitation matters when interpreting any question control. The mixed-language and undeclared-language paths retain multilingual recognition.
