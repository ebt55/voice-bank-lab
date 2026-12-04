# Natural-callers F4 voice probe

Live run `voice-diagnostics-fa826af2703a4929b282c2afeed3bbbc` recorded 48/99 passing acoustic checks. It completed all 125 reserved operations on their first attempt. All 8 bank replays were evaluated. The archive preserves the original UTF-8 journals, 99 emitted WAVs and 24 caller cache packages with the original HTTP WAV bytes, request receipts and manifests.

## Acoustic results

The 24 caller clips were tested with a one-second quiet prefix, the production 300 ms Silero onset, 700 ms endpoint and a one-second streamed quiet tail. Regional Nova-3 supplied the final transcript. One OpenAI tts-1 alloy voice at 1× supplied the caller. A missing endpoint can produce an empty transcript. A final mismatch has a returned transcript that fails the registered semantic check. The raw timeline, final latency, normalized value and provider request ID are in each caller record.

| Condition | Affirmatives passed | Identity/card/OTP clips passed | No endpoint | Final mismatch |
| --- | --- | --- | --- | --- |
| clean | 9/18 | 5/6 | 7 | 3 |
| noise | 9/18 | 5/6 | 5 | 5 |
| codec | 6/18 | 5/6 | 10 | 3 |
| noise_codec | 2/18 | 4/6 | 13 | 5 |

| G1 response | Condition | Outcome | Final transcript | Measured onset + endpoint | Final from start of input ms |
| --- | --- | --- | --- | --- | --- |
| yes | clean | caller_final | Yes | True | 2336.581 |
| yes i confirm | clean | caller_final | Yes. I confirm. | True | 2546.593 |
| yes | noise | caller_final | Yes | True | 2264.083 |
| yes | codec | no_endpoint | — | False | — |
| yes | noise_codec | no_endpoint | — | False | — |
| yes i confirm | noise | caller_final | Yes. I confirm. | True | 2615.296 |
| yes i confirm | codec | caller_final | Yes. I confirm. | True | 2508.65 |
| yes i confirm | noise_codec | caller_final | Yes. I confirm. | True | 2522.597 |

| Caller stimulus | clean | noise | codec | noise_codec |
| --- | --- | --- | --- | --- |
| yes | pass · Yes | pass · Yes | no_endpoint | no_endpoint |
| yes i confirm | pass · Yes. I confirm. | pass · Yes. I confirm. | pass · Yes. I confirm. | pass · Yes. I confirm. |
| confirm | pass · Confirm. | pass · Confirm. | pass · Confirm. | no_endpoint |
| go ahead | pass · Go ahead. | pass · Go ahead. | pass · Go ahead. | no_endpoint |
| haan | no_endpoint | no_endpoint | no_endpoint | no_endpoint |
| haan ji | no_endpoint | no_endpoint | no_endpoint | no_endpoint |
| haan kar dijiye | final mismatch · Hangkar Di Jie? | final mismatch · Hankhar dijia? | final mismatch · Hankar DGA. | final mismatch · Hunkar, DGS. |
| haan kar do | final mismatch · Hangker dong? | final mismatch · Hangker Dong. | final mismatch · Hungar dough. | final mismatch · Hungartown. |
| han | no_endpoint | final mismatch · 10. | no_endpoint | no_endpoint |
| han ji | pass · Han Ji | pass · Han Ji | no_endpoint | no_endpoint |
| i confirm | no_endpoint | final mismatch · I | no_endpoint | no_endpoint |
| ji haan | no_endpoint | no_endpoint | no_endpoint | no_endpoint |
| yes do it | pass · Yes. Do it. | pass · Yes. Do it. | pass · Yes. Do it. | no_endpoint |
| yes go ahead | pass · Yes. Go ahead. | pass · Yes. Go ahead. | pass · Yes. Go ahead. | pass · Yes. Go ahead. |
| yes please | pass · Yes, please. | pass · Yes, please. | no_endpoint | no_endpoint |
| हाँ | no_endpoint | no_endpoint | no_endpoint | no_endpoint |
| हाँ कर दीजिए | pass · हां कर दीजिए. | pass · हां कर दीजिए. | pass · हां कर दीजिए. | final mismatch · Hocker, DGS. |
| हाँ जी | no_endpoint | no_endpoint | no_endpoint | no_endpoint |
| I was born on April seventeenth, nineteen ninety-three. | pass · I was born on 04/17/1993. | pass · I was born on 04/17/1993. | pass · I was born on 04/17/1993. | pass · I was born on 04/17/1993. |
| My name is Nivedita Srinivasa Rao. | pass · My name is Nevedita Srinivasarao. | pass · My name is Nevedita Srinivasarao. | pass · My name is Nivedita Srinivasarao. | final mismatch · My name is. |
| I was born on December fourth, nineteen eighty-eight. | final mismatch · I was born on 12/04/1988. | final mismatch · I was born on 12/04/1988. | final mismatch · I was born on 12/04/1988. | final mismatch · I was born on 12/04/1988. |
| My registered mobile ends in six three nine two. | pass · My registered mobile ends in six three nine two | pass · My registered mobile ends in six three nine two | pass · My registered mobile ends in six three nine two. | pass · My registered mobile ends in six three nine two. |
| My card ends in two zero zero one. | pass · My card ends in 2001. | pass · My card ends in 2001. | pass · My card ends in 2001. | pass · My card ends in 2001. |
| My code is zero one six nine seven one. | pass · My code is zero one six nine seven one. | pass · My code is zero one six nine seven one. | pass · My code is zero one six nine seven one. | pass · My code is zero one six nine seven one. |

## Natural readbacks

Both production bank templates were delivered through a scripted agent using the recorded D3 setting `code_spoken=False`, the recheck system prompt SHA-256 `f8285e6db2676600c9fd699081a7279ef52717d1c0fb5226c27d17df9d9e1d83` and separate incoming-line developer contexts. The registered card template followed verified DOB and card selection. The fallback mobile template followed identity verification, an OTP-required response, SMS issue and successful OTP verification. The speech providers were regional Aura-2 Thalia and Nova-3 at `api.in.deepgram.com`.

| Template | Expected digits | Nova digits | WAV ms | Leading quiet ms | Trailing quiet ms | Rendered signal span ms | ACK render ms | Pass |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| agent-card | 2001 | 2001 | 5040.0 | 330.7 | 48.0 | 4661 | 5120.0 | True |
| agent-mobile | 910123450678 | 910123450678 | 9240.0 | 10.7 | 24.0 | 9205 | 9344.0 | True |

The recorded ACK replays the production browser worklet and playout logic offline at 48 kHz, using 128-sample quanta and simulated 20 ms output lag. Source/render signal span tolerance is 40 ms. Each readback had one start, one matching stop and zero unmatched stops. The table reports digit order from a second regional recognition of the exact Aura file. The individual journals retain complete transcripts and speaker output text.

## Identity and OTP

For each condition, the harness submitted the observed fields to a fresh simulator. Registered verification used DOB and the simulated registered line. Fallback used the extracted name, DOB and registered mobile suffix. Successful fallback verification enabled an OTP challenge and submission of the observed six-digit value. An em dash marks a field the bank did not return or a challenge it did not reach. The records link each source by WAV SHA-256.

| Condition | Path | Identity result | Account | OTP result | Pass |
| --- | --- | --- | --- | --- | --- |
| clean | registered_mobile | identity_verified | C001 | — | True |
| clean | fallback | invalid_arguments | — | — | False |
| noise | registered_mobile | identity_verified | C001 | — | True |
| noise | fallback | invalid_arguments | — | — | False |
| codec | registered_mobile | identity_verified | C001 | — | True |
| codec | fallback | invalid_arguments | — | — | False |
| noise_codec | registered_mobile | identity_verified | C001 | — | True |
| noise_codec | fallback | invalid_arguments | — | — | False |

All four fallback DOB clips returned the regional final transcript `I was born on 12/04/1988.` for spoken December fourth, nineteen eighty-eight. The prespecified extractor returned an empty value because both orderings form valid dates. The regional final retained in the journals has no lexical word alternatives, so its intended day/month order remains unresolved. The bank rejected the assembled identity and never issued an OTP on these four replayed paths. The recognized six-digit values are reported independently in the stimulus table.

F4 spoke the C011 first-issue code `016971` and received all six digits in all four conditions. Separate from F4, the earlier [OTP wave 1 raw observations](../otp/wave-01/checks.jsonl) captured both C011 issues (`016971` and `721798`) using the same neutral carrier. Each passed four conditions, including the leading zero of issue 1.

## Same-socket keepalive

The long Aura file had 33.640 seconds of audio. The microphone PCM gap measured 33.653 seconds. Same STT connection: True. Clean input `yes` returned `Yes` before playback and `Yes` after it. The later TTS outcome was `audio_end`. Overall pass: True. Human microphone barge-in is covered separately by G1.

## Reproduction and checks

Archive `voice-calibration-v2-01.zip` SHA-256 is `c29ba5df9638bf1a0b1f394eacdacd5263fd484beed8566233bcd1736bc7892d`. It contains 127 entries and 5,832,209 compressed bytes. The four journals are byte-for-byte copies from `results/local/voice-calibration-v2-01`. The archived call-level evidence retains the project diagnostic request IDs. It contains synthetic account fixtures.

From the project root, extract into a fresh directory and inspect the completed status offline:

```powershell
Expand-Archive docs/evidence/natural-callers/voice-probe/voice-calibration-v2-01.zip .work/f4-evidence
.\.venv\Scripts\python.exe -m agent.voice.calibration --status --out .work/f4-evidence
```

The following offline check recalculates every output WAV digest, the browser timing for the three Aura files, and the cache receipts' original WAV digests:

```python
from pathlib import Path
from hashlib import sha256
from zipfile import ZipFile
import json
from agent.voice.calibration import _playout
from battery.audio.pcm import PCM

d = Path('.work/f4-evidence')
for line in (d/'checks.jsonl').read_bytes().splitlines():
    row = json.loads(line)
    data = (d/row['wav']).read_bytes()
    assert sha256(data).hexdigest() == row['wav_sha256']
    if 'playout' in row:
        assert _playout(PCM.from_wav(data)) == row['playout']
for path in (d/'cache').glob('*.zip'):
    with ZipFile(path) as z:
        m = json.loads(z.read('manifest.json'))
        assert sha256(z.read('original.wav')).hexdigest() == m['wav_sha256']
```

The reserved first-attempt limits were $0.15923758 Deepgram and $0.00612000 OpenAI caller speech. Across the measured Deepgram components, the probe recorded 369 per-connection rounded seconds and 866 submitted TTS characters. These are local meters. The separate 13-call billing reconciliation uses provider totals.
