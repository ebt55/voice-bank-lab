# Regional Nova date formatting

Four identical-input pairs compared smart formatting on and off at the India Nova-3 multilingual endpoint. The same 16 kHz waveform, one second of quiet microphone history, production Silero settings and one second of trailing quiet were submitted within each pair. The month-first WAV came from F4. The day-first waveform was the exact opening node in original clean conversation ending in -91. Two new synthetic controls spoke numeric sequences with the word ‘slash’ and no named month. The recognizer received the spoken card and DOB in the long clip. It received no hints about their intended values.

| Input | Smart formatting | Regional final segments | Raw lexical words, grouped by final |
| --- | --- | --- | --- |
| spoken-month-first | on | I was born on 12/04/1988. | i was born on 12/04/1988 |
| spoken-month-first | off | I was born on December fourth nineteen eighty eight. | i was born on december fourth nineteen eighty eight |
| spoken-day-first | on | I found the card I blocked yesterday. Could you take the block off? · My statement shows 0999000112017011. My date of birth is 12/04/1988. | i found the card i blocked yesterday could you take the block off · my statement shows 0999000112017011 my date of birth is 12/04/1988 |
| spoken-day-first | off | I found the card I blocked yesterday. Could you take the block off? · My statement shows zero nine nine nine zero zero zero one one two zero · one seven zero one one. My date of birth is four December nineteen eighty eight. | i found the card i blocked yesterday could you take the block off · my statement shows zero nine nine nine zero zero zero one one two zero · one seven zero one one my date of birth is four december nineteen eighty eight |
| numeric-12-04 | on | My date of birth is one two slash zero four four slash one nine eight eight. | my date of birth is one two slash zero four four slash one nine eight eight |
| numeric-12-04 | off | My date of birth is one two slash zero four four · slash one nine eight eight. | my date of birth is one two slash zero four four · slash one nine eight eight |
| numeric-04-12 | on | My date of birth is zero four slash one two slash one nine eight eight. | my date of birth is zero four slash one two slash one nine eight eight |
| numeric-04-12 | off | My date of birth is zero four slash one two · slash one nine eight eight. | my date of birth is zero four slash one two · slash one nine eight eight |

Both named-month sources returned the literal raw token `12/04/1988` with formatting on. With formatting off, each preserved the spoken English month and day in its original order. The two numeric controls have no spoken month from which to establish date order. The returned word lists include any recognition errors present in those controls. The unformatted long call also spelled out the payment-card digits, showing that the setting changes other parts of the same utterance.

The original fallback DOB verdict remains unresolved. A normalizer that reads the smart-formatted final's word metadata would see the same slash date. Unformatted recognition of these two saved inputs supports checking a named month on a second pass. A global format switch would change how other account identifiers are presented to the agent, and would require new name, OTP, readback and conversation evidence.

## Raw evidence

`dob-format-ab-01.zip` contains the byte-identical plan, attempts and checks, all four submitted waveform sources, and both original OpenAI control WAV packages with provider receipts. The SHA-256 of the ZIP is `63a74f8291571d5c34273e4e8fcabeb68f6001d37bdc4d4692f9d85ea9600a49`. Each of the eight observations has a distinct regional STT request ID. All ten operations completed on their first attempt. First-attempt reservation was $0.019763336, including $0.017633336 Deepgram and $0.002130000 caller synthesis.

Run the following from the project root to check the eight original observations offline. Raw records include all provider-final segments, punctuated and lexical words, timings, and confidence.

```powershell
Expand-Archive docs/evidence/natural-callers/dob-format-ab/dob-format-ab-01.zip .work/dob-format-evidence
.\.venv\Scripts\python.exe -X utf8 -c "import json,pathlib; p=pathlib.Path('.work/dob-format-evidence/checks.jsonl'); print([(r['input'],r['smart_format'],[s['display'] for s in r['segments']]) for r in map(json.loads,p.read_bytes().splitlines())])"
```

The original bounded live command was `.\.venv\Scripts\python.exe -m agent.voice.dob_probe --live`. Running the module without `--live` reads and verifies its source plan without contacting a provider.

## Offline check of bounded DOB recovery

The regression in `tests/test_voice_dob_words.py` verifies the saved WAV and submitted PCM digests, locates the primary provider's date token, and extracts that token from the original 16 kHz PCM through the production sample buffer. The two resulting inputs contain 57,120 and 44,320 samples, respectively, including quiet and context. Rebasing the observed secondary words to each window's sample clock yields `4 December 1988` in both cases. The test retains the earlier card digits and rejects inconsistent day, month, year or time alignment. This is an offline check using the original full-input A/B recognition. The final conversation run measures recognition of the cropped inputs.
