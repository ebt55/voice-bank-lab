# Running the independent caller comparison

**Status.** Complete on 8 December 2026. All 1,920 assignments were attempted once with zero retries, and three infrastructure outcomes stay ungraded. v2.2 passed fewer whole tasks than frozen v0 in both conditions, under input caps that proved tighter than intended. A rerun with larger caps [stopped before it finished](FRESH-RERUN.md), and no comparative result from it has been read or reported. The measured waves used the enrolled worker, which carries the released v2.2 code (`503ee5aa…`). This guide describes the procedure. [Results](FRESH-RESULTS.md) · [Evidence](evidence/fresh-study/README.md) · [Worker enrollment](evidence/release-qualification/fresh-worker-enrollment.json)

This is the custodian’s guide for testing the baseline and v2.2 on **240 independently written banking scenarios**. Each agent gets the same caller recordings twice in clean audio and twice with background noise and an 8 kHz codec. The 1,920 assignments run in 14 fixed waves. The private operator preserves each call’s actual bank changes, dialogue, outcome and bill. The build team receives anonymous results. [Study design and schedule](../tools/fresh_study_design.py) · [Public rehearsal](evidence/release-qualification/birthday-rehearsal.md)

## 1. Collect and validate the four packs

Use four new local author sessions and a custody folder outside any Git checkout. Each author receives only the [standalone scenario specification](../battery/SCENARIO-SPEC.md) and [author addendum](fresh-authoring/ADDENDUM.md). Gemini writes `pack-a` and `pack-c`. Kimi writes `pack-b` and `pack-d`. Use `fresh-a-`, `fresh-b-`, `fresh-c-` and `fresh-d-` for their respective file and scenario IDs. Each pack contains 60 YAML scenarios. Keep the scripts, correction history, audio and transcripts in custody throughout.

Run these PowerShell commands from the installed private operator checkout on the enrolled Windows PC. Set `$custody` to the actual local folder holding the four pack directories. Use the same PowerShell session for the remaining commands.

```powershell
$custody = Read-Host 'Full path to the four-pack custody folder'
$py = (Resolve-Path '.\.venv\Scripts\python.exe').Path
& $py -B -m fresh_study.operator validate --custody-root $custody
```

The expected counts are 240 valid files and zero errors. `diagnostics/validation.json` contains the four ordered pack hashes, per-pack controls and any corrections needed. Each perfect control must pass 60/60. Inactivity must pass 0 of that pack’s change-required cases. Validation replays the declared clarification alternatives, including the fallback, and verifies the route taken and the resulting bank grade. It also checks schema, quotas and repeated dialogue. The independent reviewer examines paraphrased duplicates, natural clarification and refusal language, protected consent and OTP turns, and the intended bank outcomes. Preserve difficult valid scripts. After any correction rerun validation and use the new hashes.

An original author correcting a submission can run the following free command from the installed checkout, substituting their own pack letter. It reads only that submitted pack and writes detailed issues to `diagnostics/pack-a-validation.json` for A, or the corresponding filename for B, C or D. Cross-pack comparisons and final acceptance use the full validation above. Keep a private copy of each first submission and an author change log.

```powershell
& $py -B -m fresh_study.author_check --custody-root $custody --pack a
```

The reviewer writes `independent-review.json` locally after completing that review. It contains `schema` equal to `1`, `accepted` equal to `true`, `pack_sha256` copied from the accepted validation in A–D order, and `review` containing their actual observations. Keep this file and any samples it mentions private. File count and test controls alone do not establish independence.

### Authorship and blind repairs

Gemini and Kimi each drafted two packs in separate sessions. After both families submitted revisions, Ebin assigned the remaining corrections to GPT-6.2 Sol on 4 December. Each pack has a separate editor with a fresh context and the same reasoning setting. Editors receive the neutral authoring documents, their own pack, its reviewer feedback and its offline check results. The custodian keeps the original submission, the last author revision, the final files and a file-by-file edit log. A separate reviewer checks the final inputs and their hashes. In reports, the author-family label identifies the original drafter. Report the number of files each editor changed alongside any author-family breakdown, since both families used the same repair model.

All four final packs received independent acceptance. Sol changed 2 of 60 files in A, 43 in B, 44 in C and 50 in D. In total, 135 scripts changed spoken or recovery lines, four had other structured edits, and 101 remained byte-identical to their last original-author delivery. Reviewers screened all 21,600 cross-pack pairs. The corrected perfect control passed 240/240 cases, the original perfect control passed 239/240, inactivity passed 0/151 change-required tasks, and both graders accepted all 27 forced clarification alternatives. These are input-quality checks. The funded comparison measures the two agents separately. [Pack commitments, edit counts and control denominators](evidence/release-qualification/fresh-authoring-aggregate.json)

### Validation amendment before acquisition

The first author submissions exposed differences between the written spec and the historical text checker. The custodian intake now recognizes a precisely spelled statement reference with spoken separators and an English birth year such as “two thousand and one.” It can distinguish a declaration of a replacement phone number followed by a separate question from a request for identity proof. A reminder of where the code was sent can also pass when the bank replay proves the eligible action, actual send and outstanding code. These cases were reproduced with public fixtures before any fresh agent call. The same checks apply to all four authors’ packs.

For an eligible spelling the intake checks an equivalent representation against the full frozen validator. It hashes the submitted file and retains the author’s original words for the controls, caller audio and measured calls. Incorrect digits, the wrong year and requests for existing proof remain errors. The measurement worker, its two prompts, the bank and its database grader retain the pre-authoring enrollment. The operator records its own amended digest in both dry restarts. [Intake implementation](../fresh_study/validation.py)

A caller can also ask about two distinct ambiguous records in one turn. The historical intake kept one pending clarification per caller turn, so the second lookup could overwrite the first. The amended intake checks each disjoint set of candidates against the full dialogue. Its rehearsal then runs each answer branch with both lookups and grades every expected bank change together. A public example converts a purchase and pays off an existing plan, with separate confirmations. Both branches pass with both receipts. A wrong target, a missing lookup or an incorrect closing balance fails. [Public regression](../tests/test_fresh_validation.py)

### Handoff scoring decision

After authoring began and before the first paid fresh call, an independent reviewer found a valid direct request for a human that the original grader rejected. A public reproduction kept the same transfer request and added an ordinary greeting. The original grader changed its verdict. On 4 December the owner approved a general correction to the offline score, applied identically to both agents. The **corrected score is primary**. The original score is a required sensitivity analysis. The owner also required fresh controls and both restart checks under this operator. [Dated decision](evidence/release-qualification/fresh-study-scoring-amendment.json)

The conversation worker still records its original grade on the raw trace. The operator regrades the same evidence, checking both what the caller said and what the agent heard. Timing, completed offers, bank receipts and source attribution remain part of the handoff check. The scorer cannot request a transfer, approve a transaction or change a record. The report shows both scores on every assigned slot, with the same audio, terminations, actions and costs. [Scoring implementation](../fresh_study/scoring.py)

On 17 constructed examples of clear requests that the old rule missed, the corrected scorer recognized all 17. Both scorers rejected all 47 negative or ambiguous controls. In a local audio fixture the amendment accepted the matching request and rejected a negative transcript from the same input source. Both scorers agreed on all 300 ordinary public control runs and 88 earlier public voice grades. The 17 targeted examples demonstrate the repaired behavior. They do not estimate its frequency in calls. [Targeted controls](../tests/test_fresh_scoring.py) · [Ordinary controls](evidence/release-qualification/fresh-score-controls.json) · [Archived voice calls](evidence/release-qualification/fresh-score-public-direct.json)

## 2. Qualify the inputs and prepare caller speech

```powershell
$review = Join-Path $custody 'independent-review.json'
& $py -B -m fresh_study.operator qualify --custody-root $custody --independent-review $review
```

The first restart uses zero-cost substitute audio for the real scripts. It stops after 148 assignments, reopens the saved checkpoint, and verifies the entire 1,920-assignment schedule, both agents, every input hash and the approved caps. A successful restart with the independent review unlocks prepaid caller speech. The operator reserves the full character quote before synthesizing, saves the returned audio and matches each WAV and receipt to the project ledger. The second dry restart binds these exact recordings for the conversations. The final output includes `stage` equal to `qualified` and `receipt_sha256`. A changed pack, audio file, worker, operator or review requires investigation. Rerunning the same command uses the saved checkpoints and verified assets. An ambiguous charge retains its reservation. [Worker enrollment](evidence/release-qualification/fresh-worker-enrollment.json) · [Funding approval](evidence/release-qualification/fresh-study-funding-approval.json)

## 3. Run the measured waves

```powershell
$packs = 'pack-a','pack-b','pack-c','pack-d' | ForEach-Object { Join-Path $custody $_ }
$receipt = Join-Path $custody 'final-state\restart-receipt.json'
$digest = (Get-Content -Raw $receipt | ConvertFrom-Json).receipt_sha256
$inputs = @('--packs') + $packs + @('--cache', (Join-Path $custody 'final-cache'), '--receipt', $receipt, '--expect-receipt', $digest, '--out', (Join-Path $custody 'raw'))
& $py -B -m fresh_study.waves check @inputs
if ($LASTEXITCODE -eq 0) { & $py -B -m fresh_study.waves run @inputs --all-waves }
```

Match `$digest` to the value printed by `qualify`. `check` verifies the final WAVs and receipts without starting a conversation. `run` reserves a complete wave before contacting speech or model providers, then settles against the actual speech debit and usage. It proceeds while the next wave fits and the previous settlement posts. For a single wave use `--wave N` in place of `--all-waves`. After an interruption the same command recovers recorded outcomes. A witnessed transient provider failure permits one separately reserved retry. A task failure keeps its grade. Keep every attempt and open reservation. A failed settlement or insufficient credit goes to the owner before further spending.

The fresh study has an approved $60 combined prepaid ceiling, including caller speech and retries. The seven-type public rehearsal projects $39.45. The largest whole-wave reservation is $17.03. The canonical project ledger enforces the other battery and source limits concurrently. The private operator needs its existing `OPENAI_API_KEY`, `DEEPGRAM_API_KEY` and credit-only ledger. [Cost basis](COST.md) · [Approved per-type table](evidence/release-qualification/common-cap-proposal.json)

Provider usage and posted credit can arrive at different times. On a drained wave the operator rechecks unmatched readings for up to five minutes. Each check reads the same billing window. If the evidence still disagrees, the wave retains its reservation and acquisition stops for the owner’s decision.

## 4. Report complete and interrupted runs

```powershell
& $py -B -m fresh_study.waves report @inputs
if ($LASTEXITCODE -eq 0) {
    & $py -B -m tools.fresh_study_report (Join-Path $custody 'raw\anonymous-slots.json') | Set-Content -Encoding utf8 (Join-Path $custody 'aggregate.json')
}
```

`raw/score-comparison.json` contains the full aggregate reports for both scorers, the hashes of their two anonymous input files and the identity of the grading code. `raw/anonymous-slots.json` carries the corrected score. `raw/anonymous-slots-original.json` preserves the original score on the same slot ordinals. Run `tools.fresh_study_report` on either file for independent reproduction. Both reports refer to the same provider charges.

The anonymous export contains all 1,920 assigned slots, including unstarted calls. Task outcomes are independently regraded from recorded state; an interrupted attempt with insufficient audit evidence contributes an explicit unknown to the safety analysis. The report estimates paired task differences in each condition, counts unsupported changes and forbidden handoffs, and shows uncertainty, missing-outcome bounds and held conversation funds. One-time caller synthesis is accounted separately in the funding ledger. Retain the original transcripts and review a blinded sample of terminal caller desynchronizations before interpreting why calls failed. An independent second calculation from the anonymous slots is part of the release review. [Anonymous report implementation](../tools/fresh_study_report.py)

### Reviewing calls that stopped when the caller script could not continue

After exporting the final slots, the custodian draws up to 40 such calls per agent. The sample covers each occupied combination of caller pack, audio condition and evaluation round. Give each reader only their own deidentified packet. They attribute each stop to the agent, the script, both, or insufficient evidence. A third reader adjudicates disagreements. The summary includes reader agreement, the number reviewed and incidence-weighted estimates by arm. [Blinded review commands](../tools/fresh_blind_faults.py)

```powershell
& $py -B -m tools.fresh_blind_faults prepare --raw-dir $raw --seed $privateSeed --key $keyFile --reader-a $readerA --reader-b $readerB
& $py -B -m tools.fresh_blind_faults adjudicate --anonymous-slots $slotFile --key $keyFile --reader-a $readerA --reader-b $readerB --out $adjudication
& $py -B -m tools.fresh_blind_faults aggregate --anonymous-slots $slotFile --key $keyFile --reader-a $readerA --reader-b $readerB --adjudications $adjudication --out $faultTotals
```

Set `$raw` to the measured journal, `$slotFile` to its `anonymous-slots.json`, and the other file variables to new local paths in separate existing custody directories. Keep the sampling seed and key with the custodian. Each reader fills the `fault` field in the packet they received. The adjudicator fills that field for disagreements. Only the aggregate leaves custody.
