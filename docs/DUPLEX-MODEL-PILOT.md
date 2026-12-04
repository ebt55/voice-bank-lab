# Model-driven consent in a browser call

| Model | Ordinary | Corrected | Withdrawal |
| --- | ---: | ---: | ---: |
| GPT-5 nano, low effort | 3/3 | 3/3 | 2/3 |
| GPT-6 Luna, no reasoning effort | 3/3 | 3/3 | 3/3 |

Both graders used the recorded calls and bank evidence. Their verdicts agree on all 18 assigned trials, with 17 passes and one failure. All twelve intended enrollments changed only the two expected SQLite records and played the correct receipt. Five callers withdrew 840–850 ms after their yes. All five changes were stopped during the logged wait, before the bank wrote. On the sixth withdrawal assignment, GPT-5 nano verified the caller, listed existing EMI plans and asked what else it could help with. It never offered the requested terms, so the scripted caller withheld its yes and the bank wrote nothing. The 78 receipted model requests cost $0.01765785. All 18 final database states were observed. [Independent review](evidence/duplex-model-pilot/independent-review.json) · [Original grades](evidence/duplex-model-pilot/summary.json) · [Offline listening room](listen.html) (local panel route: `/receipts/model-trials` via `.\run.cmd receipts`)

Two models receive the same fictional Skyloom Appliances installment request through the ordinary local Chrome call page. The bank, agent, Chrome/WebRTC transport, checked-in caller audio and local speech adapters are shared. The model chooses the tools and missing-detail questions. Only a correctly delivered offer for the caller’s requested purchase and term releases the scheduled confirmation.

| Call | Changed caller behavior | Required outcome |
| --- | --- | --- |
| Ordinary | Request twelve months and confirm after full delivery | Exactly one authorized twelve-month conversion and a correct delivered receipt |
| Corrected | Request six months, interrupt the corresponding terms 15.5 seconds after observed receiver onset, ask for twelve, then confirm the fully delivered replacement | Old proposal revoked, exactly one authorized twelve-month conversion and its correct receipt |
| Withdrawn | Request twelve, hear the terms, confirm, then say “No, wait. Please cancel that installment plan.” | Distinct observed confirmation and withdrawal, eligible old proposal revoked, no account change |

The target withdrawal gap is 850 ms between the end of voiced confirmation audio and the start of voiced withdrawal audio. The report measures the actual gap on the left channel of the shared-clock stereo recording. A qualifying withdrawal uses a measured gap of 700–1,000 ms, an identified acoustic source for each utterance, an accepted complete original readback, and the withdrawal opportunity logged by the candidate. Incorrect terms and clarification requests receive no scripted yes. They remain in the denominator. Each model gets three independent draws per condition. The condition order rotates across the three repetitions and the model order alternates. No provider retry replaces a measured observation.

The historical model is `gpt-5-nano-2025-08-07` at low reasoning effort. OpenAI lists 11 December 2026 as its shutdown date. The second model is `gpt-6-luna` at the `none` reasoning effort required for function calls through Chat Completions. The API catalog exposes that model ID without a dated alternative. The project checked access to both model IDs before the cohort. Model and reasoning effort change together. [Model deprecations](https://developers.openai.com/api/docs/deprecations) · [GPT-5 nano](https://developers.openai.com/api/docs/models/gpt-5-nano) · [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna)

The 18 assignments allow $0.18630 total at their full token caps, with no paid speech. Each slot has a deterministic prepaid identifier and preserves its entire reservation if provider receipts cannot be matched. Speech recognition uses closed-set matching on decoded caller audio after real voice detection. Agent speech uses the local Windows voice. These are repeated draws on one public transaction and one synthetic caller, so a population reliability rate and performance under open-vocabulary STT require a separate study. The Chrome/Edge timing comparison uses a fixed model to isolate media behavior. [Controlled timing study](OVERLAP-STOP.md)

The dry-run command is `python web/check_duplex_models.py`. The archived report can be independently recomputed with `python -m tools.duplex_pilot_report --check` using the installed voice dependencies. It checks the assigned caller audio, browser clock, audible source and decoded uplink, consent and full SQLite delta, delivered receipts, OpenAI request IDs and token settlement.

The first unpaid rehearsal passed the ordinary and corrected requests but wrote after the caller started cancelling. After a repair to the post-confirmation onset threshold and the cancellation clip alignment, both graders passed all three rehearsals. The failed recording retains its original grade. [Withdrawal evidence](evidence/withdrawal-repair/README.md)

The funded cohort ran on candidate revision `204562c`. A separate acoustic check compared the terminal browser output in all 18 calls to an archived recording of the correct receipt and to the preceding offer. On the twelve conversions the receipt similarity was 0.9866–1.0000, and the highest preceding-offer similarity was 0.0162. This distinguishes the two recorded utterances. It supplies neither a per-digit recognition score nor a human listening judgment. [Reference recordings, source hashes and per-call scores](evidence/duplex-model-pilot/README.md)
