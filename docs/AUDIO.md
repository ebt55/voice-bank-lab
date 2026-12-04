# Caller audio conditions and cache

The audio battery accepts mono signed 16-bit PCM at 8, 16, 24 or 48 kHz. Read a cached WAV, apply one condition at its source rate and then resample the result for the execution path. Use 16 kHz for direct frames and 48 kHz for the browser. Applying the condition before selecting the transport sample rate keeps the source stimulus fixed across paths.

| Condition | Applied transform |
| --- | --- |
| `clean` | Preserve the source PCM |
| `noise` | Mix a seeded recording segment at +10 dB input RMS SNR |
| `codec` | Apply a 300–3400 Hz FIR bandpass, convert to 8 kHz, encode and decode G.711 μ-law, and restore the source sample rate and sample count |
| `noise_codec` | Mix the noise before applying the codec transform |

For each noisy line, select the start sample in the original noise WAV using its assigned integer seed. The mixer removes the noise segment's DC offset and sets its RMS relative to the entire clean line. If the mixture needs headroom, it applies one common gain to the signal and the noise. Evidence records the seed, source WAV SHA-256, native segment start and length, and measured SNR after PCM quantization and before band-limiting or μ-law. The codec is a signal transformation. [ITU-T G.711](https://www.itu.int/rec/t-rec-g.711-198811-i/en) · [ITU-T telephone band, P.342](https://www.itu.int/rec/T-REC-P.342-199608-S%21%21SUM-HTM-E.htm)

## Source recording and verification

The selected recording is MUSAN `noise/free-sound/noise-free-sound-0015.wav`, 1,459,918 mono PCM samples at 16 kHz. Credit MUSAN corpus authors David Snyder, Guoguo Chen and Daniel Povey. OpenSLR lists the collection under CC BY 4.0. Its Free Sound subset license identifies these recordings as public-domain selections. The pinned individual-file mirror gives SHA-256 `c085c2862cca722455a51c984bcc838e0f12650b556d6028bbe6f0b1387e97ed`, which was verified against the acquired WAV. [OpenSLR SLR17](https://www.openslr.org/17/) · [MUSAN paper](https://arxiv.org/abs/1510.08484) · [Free Sound subset license](https://huggingface.co/datasets/FluidInference/musan/blob/main/noise/free-sound/LICENSE) · [Pinned mirror SHA-256](https://huggingface.co/datasets/FluidInference/musan/commit/3edcfdf89b56dbe6a395ff29f9c29489e03d1321)

From the checkout with the project requirements installed, run:

```powershell
$noise = 'battery\audio\assets\noise-free-sound-0015.wav'
python -m battery.audio.verify --musan $noise --wav-dir .work\audio\musan-transforms --output .work\audio\musan-evidence.json
python -m unittest tests.test_audio_conditions tests.test_audio_cache -v
```

The verified MUSAN run used one generated one-second input and seed 319. Both noisy conditions measured 10.000 dB at the codec input within the displayed precision. The command emits four WAVs and their digests. The full verified output is saved with the documentation. The decoder and encoder also matched CPython 3.11's `audioop` for all 256 μ-law codewords and all 65,536 signed 16-bit input values respectively. [MUSAN run evidence](evidence/audio-musan.json) · [CPython reference implementation](https://github.com/python/cpython/blob/3.11/Modules/audioop.c)

The default verification mode uses seeded synthetic fixture noise and a generated dry waveform. Offline tests regenerate the four WAV hashes and check the measured input SNR against the golden evidence. These tests also exercise source-integrity checks, the μ-law mappings, the filter, the selected segment, and fake provider/cache behavior, including a simulated failed attempt and a cache hit. [Synthetic fixture evidence](../tests/fixtures/audio_conditions.json)

## Synthesis cache

Use `SpeechCache(root).get_or_create(SpeechRequest(text))` for a deterministic local fake. It generates a tone fixture. Construct `OpenAICallerSpeech(api_key=..., ledger=...)` explicitly and pass it as the cache provider for budgeted `tts-1` synthesis. Each cache entry contains the exact source WAV, submitted text, voice, model, speed, normalizer version, UTC generation time, available provider receipt and SHA-256. The request identity deduplicates cache hits across repeat, condition and version. The cache reserves the cost of the normalized input through the project's ledger before a live request. An uncertain attempt retains its reservation and requires a new ticket to retry. Code tests used an injected local response and made zero service requests. [OpenAI Speech API](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create)

`normalize_caller_text` preserves mixed-language wording while preparing explicit identifiers such as `ending in 0041`, ISO dates and INR-marked amounts for speech. For fields whose intent depends on the script, authors can use `spoken_digits`, `spoken_date` and `spoken_inr` directly. Live synthesis, pronunciation and code-switched intelligibility await the planned review.
