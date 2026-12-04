# Deepgram account usage through the [balance withheld] opening

The project's recorded Deepgram submissions cost **$1.065850 at list price**. The owner reported a [balance withheld] starting credit, exclusive use by this project, and a **[balance withheld]** opening balance for the repaired calibration cohort on 20 November 2026 at 08:59:37 UTC. The displayed account drop was **$0.78**. The metered list total exceeds it by **$0.285850**, satisfying the owner's rule for supporting evidence for the tariff bound. The account-wide comparison cannot establish the amount billed for an individual run. That decision uses the isolated cohort and its closing evidence.

| Pre-opening activity | Deepgram tickets | Rounded Nova seconds | Aura characters | List USD |
| --- | ---: | ---: | ---: | ---: |
| Original voice probe | 89 | 215 | 860 | 0.058767 |
| Warm microphone replay | 66 | 198 | 0 | 0.030360 |
| Mobile readback replay with smart formatting off | 1 | 12 | 0 | 0.001840 |
| Name probe, all four waves and replacements | 296 | 1,304 | 0 | 0.199947 |
| OTP probe, both waves and replacements | 420 | 2,100 | 0 | 0.322000 |
| Natural-callers voice probe | 101 | 369 | 866 | 0.082560 |
| Original 13 clean conversations | 13 | 305 | 10,419 | 0.359337 |
| DOB probe, both formatting settings and numeric controls | 8 | 72 | 0 | 0.011040 |
| **Total from the underlying units** | **994** | **4,575** | **12,145** | **1.065850** |

The local meters recorded 65,634,560 mono 16 kHz samples, or 4,102.16 seconds of PCM. Rounding each of 990 STT connections up to a whole second yields 4,575 seconds. At $0.0092 per minute, multilingual Nova-3 contributes $0.701500. Aura-2 contributes $0.364350 at $0.030 per 1,000 submitted characters. The displayed group amounts are rounded independently. Summing the historical meters' upward rounding to integer nanodollars yields $1.065850344. The $0.000000344 difference is arithmetic rounding.

## Coverage and limits

- All 994 pre-opening ledger tickets with a positive Deepgram reservation matched an actual submission record and had one ledger attempt apiece. The audit counts 977 distinct diagnostic STT request IDs and six diagnostic TTS socket IDs. A warm replay, a replacement or the same WAV sent with a different formatter counts again when it has a fresh provider request ID. Nested cumulative keepalive samples, parent request IDs referenced by replays, cached assets, and mirrored archive rows contribute no extra units.
- The original 13 conversations retain complete local meters per socket and ticket. Their 13 STT connections have no saved provider request IDs. The audit cross-checks each call against both SQLite journals and the archived call record. The 47 generated replies contain 10,372 characters. Their one trailing character per Speak submission gives the recorded 10,419, including interrupted speech. The four Speak submissions in each voice probe include the long readback and its short follow-up. Both sets match their recorded Aura character totals. Individual provider Speak IDs and individual provider charges for these calls are unavailable.
- The one failed historical caller WAV was an OpenAI synthesis failure before STT. The historical G1 startup preflight recorded zero consumed slots before and after. The pre-opening ledger contains no G1 speech ticket. Prior text smokes used hosted language models, caller-cache preparation used OpenAI, and the archived Edge and local playout/VAD checks used fixtures or existing WAVs.
- Every known Deepgram ticket in scope has unit evidence. The local records cannot prove the absence of off-journal provider requests or show account-side adjustments and posting delays. Any such units or adjustments remain unquantified. The owner reported that the account served this project exclusively. The audit excludes the entire repaired run and all subsequent activity. It uses no provider API data.

## Reproduce

The script reads the original synthetic project results, archived evidence and SQLite files in read-only mode. It validates samples, characters, ticket identity, mirrored evidence and repeat handling before printing the report. The recorded ticket-set digest is `2a0330302a22729c30ed44bb6fe1b37e82383409c5383801066e78e92b65f84f`. The submission identity-and-units digest is `7b2ab81ed79a4523baa84ac38efd2bf89af40c2b987551ebc174f94456e17244`.

```powershell
.\.venv\Scripts\python.exe tools/audit_deepgram_opening.py --root .
```

The machine-readable report includes each wave, source hashes, and the owner's opening checkpoint. Its SHA-256 is `191b75eb9648e32739cf6a7d77ae2bebfb51717e91b1580c4603dde940c16d60`. [Audit result](deepgram-lifetime-opening.json) · [Read-only audit script](../../../tools/audit_deepgram_opening.py)
