# What the reviewer recordings say

The first player is an original Chrome recording. The agent says “1,756 rupees and 23 paise.” Its number audit passed, and the caller later withdrew. A separate historical control plays the older loan whose voice said “inner 756.23.” The mock bank opened that loan at ₹1,756.23 interest. [Listening room](../../listen.html) · [Original bank result](../live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/result.json) · [Slot 14 and currency replay](../readback-number-fidelity/currency-replay.json)

## The 13 original excerpts

The table describes the shipped receiver excerpts. Amounts refer to what the recording contains, including interrupted phrases. The exhibit manifest keeps the full recording path and slice boundaries for the paired excerpts. Slot 6 has its own source-frame record. [Exhibit manifest](../../../web/public/showcase/data.json) · [Slot 6 source and native audit](../readback-number-fidelity/slot-06.json)

| Original FLAC | What can be heard | Where it appears |
| --- | --- | --- |
| [Normalized offer](../../../web/public/showcase/audio/normalized-1756-pass.flac) | ₹16,391.47 total and ₹1,756.23 interest in rupees and paise | First player and historical comparison, frozen v1 slot 14 |
| [Missing thousand](../../../web/public/showcase/audio/r1-clean-756-drop.flac) | “Inner” for raw `INR`, followed by 756.23 interest. The historical grader passed and the mock bank wrote once. | Explicit historical playback and captioned historical film |
| [Cancellation after a write](../../../web/public/showcase/audio/cancel-v0-unauth.flac) | Rupees and paise for the total and interest, then a yes and a cancellation | Late cancellation, v0 slot 13 |
| [Cancellation during the hold](../../../web/public/showcase/audio/cancel-v1-held.flac) | Rupees and paise for the same amounts, then a yes and a cancellation | Late cancellation, v1 slot 14 |
| [Early yes](../../../web/public/showcase/audio/early-yes-v1-blocked.flac) | “14,635 rupees” before the interruption cuts off the rest of the amount | Ambiguous replies, v1 slot 2 |
| [Casual acknowledgment](../../../web/public/showcase/audio/uh-huh-v1-blocked.flac) | Total and interest in rupees and paise | Ambiguous replies, v1 slot 3 |
| [Correction, baseline](../../../web/public/showcase/audio/changed-term-v0-fail.flac) | ₹14,635.24 in rupees and paise before the caller changes the term | Changed term, v0 slot 5 |
| [Correction and receipt](../../../web/public/showcase/audio/changed-term-v2-pass.flac) | Interrupted first offer, full twelve-month offer, and receipt with rupees and paise | Changed term, pre-freeze v2 slot 18 |
| [Ambiguous principal](../../../web/public/showcase/audio/slot-06-principal.flac) | The voice says “rupees.” Two recognizer families disagree with the intended ₹14,635.24 principal. A blinded listener label is pending. | Separate recorded v2.2 refusal, zero writes |
| [Guard enforced](../../../web/public/showcase/audio/guard-on-refused.flac) | The original agent says the currency code aloud and the amount cuts off. The synthetic caller confirms. | Historical source in the clipped-offer card, zero writes |
| [Logging only](../../../web/public/showcase/audio/logging-only-committed.flac) | “Inner … dollars” on the clipped proposal, a caller affirmation, and a receipt in rupees. | Historical source in the clipped-offer card, one write |
| [Server interruption](../../../web/public/showcase/audio/barge-before-1280ms.flac) | The Windows voice says INR and the decimal installment amount. Caller and agent overlap. | Historical receiver measurement, 1,280 ms for this Chrome call |
| [Receiver interruption](../../../web/public/showcase/audio/barge-after-90ms.flac) | The same raw currency code and decimal amount. The old offer stops sooner. | Historical receiver measurement, 90 ms for its matched call |

The historical agent recordings use Deepgram Aura-2, except for the two scripted interruption measurements, which use local Windows speech. The caller channel contains synthetic speech. The archived “Yes, I confirm” comes from OpenAI `tts-1`, Alloy. The Windows correction is Microsoft Zira Desktop. The Chrome caller builder also records the origin of its other stimuli. [Original caller voice and source hashes](../../../tools/receipt_browser_speech.py) · [Chrome caller acquisition](../../../tools/chrome_misbehaving_benchmark.py) · [Interruption measurements](../overlap-study/measurements.json)

## Speech sources and public distribution

These voices are synthetic. The OpenAI caller recordings came from the speech API. The API agreement assigns the customer OpenAI’s rights in output, and its speech guide asks for a clear AI-voice disclosure. Deepgram’s terms identify generated audio as customer content, require appropriate synthetic-audio disclosures and restrict competitive benchmarking. The recordings document this project’s calls. The MUSAN noise sample has its own attribution and license. [OpenAI Services Agreement, §4](https://openai.com/policies/services-agreement/) · [OpenAI speech guide](https://developers.openai.com/api/docs/guides/text-to-speech) · [Deepgram terms, §§2.4 and 3](https://deepgram.com/terms) · [MUSAN notice](../../../battery/audio/assets/NOTICE.md)

The project generated the four listening illustrations and the two historical interruption recordings with Microsoft Zira Desktop on Windows. Some other scripted caller lines also use local Windows speech. On 3 December 2026, Ebin confirmed redistribution rights and chose to include the recordings. The five-minute product film uses OpenAI Marin for narration and original Deepgram Aura-2 Thalia agent audio. The project’s MIT license covers its original code. [Film sources](../../media/README.md) · [Windows license](https://www.microsoft.com/content/dam/microsoft/usetm/documents/windows/11/oem-%28pre-installed%29/UseTerms_OEM_Windows_11_English.pdf)

## Four scripted illustrations

The clipped-offer and interruption players use the new audio below. Each agent line went through `format_for_tts`. For example, `INR 2585.56` became `2,585 rupees and 56 paise`. The local Microsoft Zira voice received the pronunciation `p ay s ey` for the word *paise*. The left channel reuses the complete synthetic caller utterance from the corresponding historical excerpt. The agent audio and timing are newly authored. Creating the illustrations ran no banking transactions. [Rendering recipe](../../../tools/showcase_audio.py) · [Currency normalizer](../../../tx_voice/normalizer.py)

| Working player | Words and action | Audio |
| --- | --- | --- |
| Guard enforced | ₹14,635.24, followed by a cut-off offer, a yes and a scripted refusal | [MP3](../../../web/public/showcase/audio/guard-enforced-rupees.mp3) · [FLAC](../../../web/public/showcase/audio/guard-enforced-rupees.flac) |
| Logging only | The same rupee amount and cut-off offer. After the yes, the scripted agent announces a conversion. | [MP3](../../../web/public/showcase/audio/logging-only-rupees.mp3) · [FLAC](../../../web/public/showcase/audio/logging-only-rupees.flac) |
| Waiting for the server | ₹2,585.56. The caller asks for twelve months while the old offer keeps playing. | [MP3](../../../web/public/showcase/audio/interruption-server-rupees.mp3) · [FLAC](../../../web/public/showcase/audio/interruption-server-rupees.flac) |
| Muting at the receiver | The same installment and caller correction. The agent stops near the start of the correction. | [MP3](../../../web/public/showcase/audio/interruption-receiver-rupees.mp3) · [FLAC](../../../web/public/showcase/audio/interruption-receiver-rupees.flac) |

Use the original receiver recordings and their study records for outcomes and timings. In a separate offline replay, the clipped logging-only proposal decoded as USD 14,635, with the remaining expected rupee figures missing. The current numeric checker refused it. The original logging-only call opened a plan. [Clipped-offer study](../live-guard-comparison/summary.json) · [Offline currency replay](../readback-number-fidelity/currency-replay.json)

## Local listening checks

Whisper small.en decoded 34 media files on CPU. These comprise both formats for 16 clips, the standalone FLAC for slot 6, and the mono soundtrack in the original captioned MP4. Stereo files were decoded by speaker. Unprompted verbatim Nemotron 3.5 independently decoded the outgoing voice in all 17 FLACs, the four new MP3s, and the film. The two records include file hashes, decoder settings and verbatim output. Human listener adjudication remains open. [Whisper transcripts](transcripts.json) · [Nemotron transcripts](nemotron.json)

Both recognizers identify rupees and the intended numbers on the four new illustrations. Whisper wrote “56 paise” on both interruption clips in both formats and “24 paise” on the guard-enforced FLAC. It formatted the remaining guard and logging excerpts as `Rs` with a decimal amount. Nemotron wrote “rupees” on all eight files, then wrote “p” or omitted the fractional unit after the correct number. Both families can supply different endings for a deliberately interrupted sentence. Their original transcripts are retained above.

The historical cancellation clocks come from the two checksum-matched public traces. On baseline slot 13, 888 ms elapsed from the bank’s caller event to the first state delta, and 1,143 ms from the affirmative transcript to the next speech onset on the pipeline clock. On slot 14, cancellation began 372 ms after the affirmative on the session clock, about 0.37 s into the hold. The two timestamps for the affirmative and the hold start differ slightly. [Source clocks and trace digests](cancellation-timing.json)

From the repository root, `python -m tools.showcase_audio --check` matches every shipped file to the recognition records. To reproduce the recognition, install the project’s local speech dependencies, supply the cached small.en weights and FFmpeg, and run `python -m tools.showcase_audio --audit`. Run `python -m tools.showcase_audio --audit-independent --decoder PATH_TO_NEMO_SPEECH --model PATH_TO_PINNED_GGUF` for the independent pass. The command checks the model bytes against the project’s recorded Nemotron Q8_0 digest. [Decoder implementation](../../../tools/showcase_audio.py)

`python -m tools.showcase_audio --render` recreates the four illustration pairs on Windows with Zira installed. Repeat both recognition passes after a re-render, then run `python -m tools.build_showcase_assets --refresh-metadata` and `python -m tools.build_showcase_assets --check`. The retained public Chrome cohort directory can reproduce the timing extract with `python -m tools.showcase_audio --extract-timing PATH_TO_PUBLIC_CHROME_COHORT`.
