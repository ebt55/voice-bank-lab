# Release and hardening record

The [release manifest](docs/evidence/public-export-manifest.json) identifies this source revision. The [benchmark register](docs/BENCHMARKS.md) ties the measured cohorts to their own revisions. The [verification guide](docs/VERIFICATION.md) gives the commands and prerequisites.

## 4 December 2026 · Amount checks and export privacy

Offline regressions exercise malformed comma grouping in bank-authored offers and fees. The exporter covers balance ranges with an already withheld endpoint. Its privacy checks scan tracked files and the Git object store, including embedded archives. [Read-back tests](tests/test_currency_speech.py) · [Export tests](tests/test_public_export.py)

## 3 December 2026 · Spoken currency and confirmation

The renderer speaks rupees and paise for offers and receipts. Offline replay of two archived offers checked the correctly spoken amount and rejected the offer that said dollars. Regression tests also refuse a transcribed question as authorization and preserve the caller's name across acknowledgments. [Currency replay](docs/evidence/readback-number-fidelity/currency-replay.json) · [Bank and voice tests](tests/test_tx_voice.py)

## 2 December 2026 · Consent and caller evidence

Offline checks cover withdrawal during the consent hold, fallback names grounded in caller turns, and separate bank-change and handoff consent. The public development regrade joins bank changes to their own recorded authorization events. [Voice contracts](tx_voice/README.md) · [Per-action regrade](docs/evidence/public-mutation-regrade.json)

## 1 December 2026 · v2.1 and v2.2

V2.1 added checks for amount roles, complete identifiers and caller-supplied identity and one-time codes. V2.2 made the bank require a matching audit verdict and bound the audit wait to eight seconds. The v2.2 public text smoke passed 9/10. The first ten Chrome pairs gave v2.2 9/10 and v0 4/10. The other ten scheduled pairs were unrun. [Read-back and identity tests](tests/test_v21_safety.py) · [Text smoke evidence](docs/evidence/smoke-10-v22/summary.json) · [Chrome evidence](docs/evidence/chrome-misbehaving-benchmark-v22/summary.json)
