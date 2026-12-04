# The same 13 callers through text and speech

The original comparison changed two things together. It moved from public development callers to independently authored callers, and from text to audio. This diagnostic keeps the callers fixed while changing what the agent receives.

## Results

| What the agent received | Frozen v0 first attempt | Frozen v1 first attempt | v0 / v1 passes after the permitted retry |
| --- | ---: | ---: | ---: |
| Authored text | 10/13 | 11/13 | 10/13 · 11/13 |
| Prerecorded recognized text | 6/13 | 5/13 | 6/13 · 5/13 |
| Clean live audio | 3/12 graded, 1 unavailable | 5/13 | 3/13 · 5/13 |

The 78 assignments produced 79 attempts. The unavailable first grade was an infrastructure fault. Its clean-audio retry completed and failed the task. Both policies passed fewer of the same cases on live audio than on authored text. The large v1 loss observed in the blind evaluation did not recur on these 13 familiar clean calls. The small sample includes only one repeat per policy and input, so the relative ranking here is descriptive. [All arms, paired outcomes and first divergences](results.json) · [Regradable bank and caller records](simulator-records.jsonl.gz)

V1 passed five cases in each of the last two modes, with two cases passing in both. Two independently chosen sets of five among 13 would share about 1.92 cases on average. That calculation is a reference for the size of the overlap. With one trial per mode we cannot attribute individual changes to the input channel. On the ambiguous-card case, v1 failed the clarification and final-state checks with prerecorded recognition, then passed on the live audio path. On the fee-policy case both agents passed both text modes. V0 exhausted its input-token allowance on live audio, and v1 exhausted its speech-character allowance. A transcript error alone cannot explain those observed terminal events. [Per-case evidence](results.json)

For v0 versus v1 the first-attempt discordant pairs were 2–3 on authored text, 2–1 on recognized text, and 2–4 on clean audio, with one audio pair unavailable. Each pair is one case, and the two policies can fail for different reasons on that case. [Paired analysis implementation](../../../tools/summarize_matched_input.py)

## Design

All ten public smoke cases and the three longer public development cases from the supported-model sizing cohort were enrolled. Each of the two frozen policies faced all 13 in each input mode. The plan scheduled one repeat, with a separately funded retry allowed for infrastructure faults. The assignment order and source selection were committed together in `aa4f618` before recording, recognition or inference. The acquisition runner was introduced at `6248c85` and used the decimal-cap fix in `865511c` for the live runs. `86a705b` subsequently updated the runner’s review path and the summary. The advance commitment covered the assignments and speech protocol. The analysis code evolved after that commitment. [Prospective assignments](assignments.json) · [Speech protocol](protocol.json)

| Input to the policy | How the caller is represented |
| --- | --- |
| Authored text | The scripted words go straight to the model and bank interface. |
| Prerecorded recognition | Each reachable caller line is synthesized, recognized once by Nova-3, and supplied as text whenever either agent reaches that line. Independent caller intent stays with the original script. |
| Live clean audio | The same clean waveform enters the streaming speech interface anew for each conversation. The agent speaks, the caller follows the resulting dialogue, and the bank records the outcome. This is direct PCM injection. |

The agents share GPT-6 Luna, the bank, tool and grading contract, seven approved per-type caps, and the public branching scripts. The live jobs are serial. Each agent can take a different dialogue branch. Recognizing a complete source line can produce a different transcript from the live streaming recognizer, which also decides when a turn ends. The prerecorded recognizer was requested by its Nova-3 alias. The service revision behind that alias was not recorded. This comparison separates observable behaviors across modes. It cannot identify a single cause for the earlier blind ranking reversal.

## Caller audio and billing

The 96 reachable nodes use 86 distinct voice-and-text inputs. Of the 86 waveform files, 78 matched their earlier WAV checksum, three used an existing rendering of the same words and voice, and five were generated with the historical OpenAI tts-1 caller voice for this diagnostic. The two policies share the prospective audio in every case. Expanding dates and digits changed the five new sources from 523 authored characters to 782 synthesized characters. [Per-node text, WAV and transported PCM hashes](recognized.json)

Pre-recognition matched all 86 request identities and 458.742 processed seconds. A query padded by 90 seconds on either side of the local interval captured the provider timestamps for all 86 and contained zero unrelated requests. The posted recognition charge was $0.04331306, plus $0.011730 for the five new voice lines. Conversation speech used a separate billing window. Its **$0.431814780** posted debit covered 623.449 processed seconds and 12,323 synthesized characters across 27 acoustic attempts. Of 56 official requests, 55 matched a recorded ID. One STT request uniquely matched the failed attempt’s submitted counters inside the original window. Three zero-character synthesis connections had no official request. All 78 terminal model receipts totaled $0.115058200. The failed first attempt has an additional model reservation of $0.004822600. The known project cost was **$0.601916040**, or **$0.606738640 including the full unresolved reservation**, within the approved $2.50. [Aggregate bill](billing.json) · [Cost limits and metering](../../COST.md)

## Reproduce the observations

Run the following from the checkout with its Python dependencies. The first command checks the recognized manifest against the sealed protocol. The second regrades the retained synthetic bank evidence, including capped assignments, and recomputes each paired comparison and the first differing tool decision or caller branch. The third reconciles the published cost arithmetic.

```console
python -B -m tools.matched_input_speech check
python -B -m runner.matched_input_pilot check
python -B -m tools.matched_input_accounting --check
```

The private owner ledger retains provider evidence. The anonymous blind aggregates belong to the two earlier frozen waves. [Frozen benchmarks](../../BENCHMARKS.md)
