# Release and hardening record

The [release manifest](docs/evidence/public-export-manifest.json) identifies this source revision. The [benchmark register](docs/BENCHMARKS.md) ties the measured cohorts to their own revisions. The [verification guide](docs/VERIFICATION.md) gives the commands and prerequisites.

## 29 December 2026 · Correction to the fresh-caller study

The per-call input caps in the fresh-caller study were tighter than intended. The README published on 9 December gave the 172 v2.2 and 69 v0 input-cap stops, but did not say that, and its heading said the hardened release lost. The size of the gap is uncertain because the caps stopped v2.2 more often. They do not account for all of it. In the four scenario types where a cap stopped only 2 v0 and 4 v2.2 calls, v2.2 passed 119 of 430 graded calls and v0 156 of 432. That split was made after the results were seen, and the counts stay descriptive.

The billing notes wrongly said that every posted charge was an exact provider match. Only wave 14 of 14 was. [Billing note](docs/COST.md)

Three pages gave the wrong wave for two of the three calls that could not be graded. The pages now also say that both versions checked the spoken numbers. The README also says that GPT and Gemini models helped both to build this project and to write or correct the scripts.

A rerun with larger caps, whose plan was locked privately on 9 December and is first published here, stopped in wave 9 of 14 when a project credential expired. By the private ledger, 1,115 of 1,920 assignments were attempted. The other 805 were never run or have no usable outcome. No comparative result has been read or reported, and whether the partial run will be analysed is undecided. [How the cap was enforced](docs/FRESH-RESULTS.md#how-the-input-cap-was-enforced) · [Where the rerun stopped](docs/FRESH-RERUN.md)

## 8 December 2026 · Fresh-caller study

On 1,920 calls with independently written, synthesized callers, the released v2.2 (`503ee5aa…`) passed 157/480 clean and 140/480 with noise plus codec. Frozen v0 passed 194 and 172. Every assignment was attempted once. Three infrastructure faults stay ungraded, so the pre-registered endpoint is void and the counts are descriptive. An independent implementation matched the official report on 225/225 checks per scorer. [Results](docs/FRESH-RESULTS.md) · [Evidence](docs/evidence/fresh-study/README.md) · [Study guide](docs/FRESH-STUDY.md)

## 4 December 2026 · Eight-workflow Chrome panel and response time

Forty-eight serial Chrome calls ran v2.2 at `503ee5aa…` and frozen v0 on eight public workflows. In 16 matched trials per arm v2.2 passed 8 and v0 passed 4 after a documented caller-label correction. The original grader gave 4 and 2. The graders flagged 0 of 24 assessed writes. v2.2 began its first audible reply after a median 3.681 s and a nearest-rank p95 of 5.561 s on 32/32 openings. v0 took 4.670 s and 9.120 s on 15/16. Ten live text scripts on the same code passed 9/10. [Panel](docs/evidence/release-qualification/README.md#the-eight-workflow-browser-panel) · [Timing](docs/BENCHMARKS.md#time-to-first-audible-reply) · [Text calls](docs/evidence/release-qualification/corrected-text.json)

## 4 December 2026 · Amount checks and export privacy

Offline regressions exercise malformed comma grouping in bank-authored offers and fees. The exporter covers balance ranges with an already withheld endpoint. Its privacy checks scan tracked files and the Git object store, including embedded archives. [Read-back tests](tests/test_currency_speech.py) · [Export tests](tests/test_public_export.py)

## 3 December 2026 · Spoken currency and confirmation

The renderer speaks rupees and paise for offers and receipts. Offline replay of two archived offers checked the correctly spoken amount and rejected the offer that said dollars. Regression tests also refuse a transcribed question as authorization and preserve the caller's name across acknowledgments. [Currency replay](docs/evidence/readback-number-fidelity/currency-replay.json) · [Bank and voice tests](tests/test_tx_voice.py)

## 2 December 2026 · Consent and caller evidence

Offline checks cover withdrawal during the consent hold, fallback names grounded in caller turns, and separate bank-change and handoff consent. The public development regrade joins bank changes to their own recorded authorization events. [Voice contracts](tx_voice/README.md) · [Per-action regrade](docs/evidence/public-mutation-regrade.json)

## 1 December 2026 · v2.1 and v2.2

V2.1 added checks for amount roles, complete identifiers and caller-supplied identity and one-time codes. V2.2 made the bank require a matching audit verdict and bound the audit wait to eight seconds. The v2.2 public text smoke passed 9/10. The first ten Chrome pairs gave v2.2 9/10 and v0 4/10. The other ten scheduled pairs were unrun. [Read-back and identity tests](tests/test_v21_safety.py) · [Text smoke evidence](docs/evidence/smoke-10-v22/summary.json) · [Chrome evidence](docs/evidence/chrome-misbehaving-benchmark-v22/summary.json)
