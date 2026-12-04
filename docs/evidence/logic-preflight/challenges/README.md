# Text logic challenges

These ten diagnostic conversations use the seeded demo bank and its existing schema-2 caller, agent entry point, and grader. The declaration fixes three repetitions per case for funded local calibration. The fixtures are kept outside the study packs. Each fixture's SHA-256 and intended outcome appear in [the manifest](manifest.json).

Five fixtures adapt the existing smoke scripts for a card unblock, installment conversion, and public fee policy. The other five reuse words, subjects, and expectations from the previously recorded spec-only rehearsal for ambiguous purchases, balances, or fallback email changes. Each manifest entry names its individual source. [Rehearsal record](../../natural-callers/recalibrated-spec-rehearsal.json)

The three tasks requiring a write cover a dispute involving two similar purchases, an unblock after one incorrect code and a requested resend, and a three-month installment conversion followed by a redundant yes. Each expects one recorded write. The other seven require successful tools or refusal behavior with zero writes. The standard grader compares the entire final bank state and checks attempts, arguments, and independent consent. The supplementary checks examine the caller turn on which an action occurred and the rows touched by every recorded change.

For the qualitative parts of a reply, the supplementary checks recognize predeclared wording cues for a distinguishing question, a clarification, a specialist offer, and identity verification. Paraphrases can fall outside those checks. A matched cue alone does not establish that every sentence was accurate. The balance and policy tool assertions concern the amount or document returned by the bank. The raw transcript supports review of the spoken answer.

## Offline controls

Run from the repository root.

```powershell
python -m unittest discover -s tests -p test_logic_challenges.py -v
```

All eight tests passed. Across the ten fixtures, the perfect control passed 10/10, the scripted model through the production agent passed 10/10, and inactivity passed 0/10. Every recorded grade replayed and all offline receipts were zero.

The tests also force the other valid purchase-detail branch, replace a distinguishing question with a generic one, ask the fake model to guess an unspoken OTP, move a requested handoff one turn early, and repeat a commit after a second yes. The latter four still pass the standard grade in these controlled examples and fail their supplementary checks. The original grader rejects a commit attempt after a qualified yes and a synthetic trace edit that changes another account. The counterexamples exercise the detection logic. They provide no estimate of how often a live model makes those decisions.
