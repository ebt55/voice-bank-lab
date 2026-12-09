# Measured speech billing

This runbook records how measured waves for the frozen policies reserve, settle and reconcile provider charges. Results for the waves that ran are in the [benchmark notes](BENCHMARKS.md). The fresh-caller comparison follows the same reserve-then-settle rule through its own operator. It finished on 8 December, with waves 12 and 13 retained in full by owner decision. [Fresh-caller guide](FRESH-STUDY.md) · [Results](FRESH-RESULTS.md)

## Public paired text diagnostics on Luna

The public development panel compares the historical v0 tool loop from `b081c47` with repaired v1. Both receive the same caller script and use the same bank, state grader and Luna Responses adapter. The model configuration is `gpt-6-luna` at `none` effort, default service tier, explicit uncached pricing and `store=false`. The provider returns request IDs, response IDs and usage for each billed round. The harness records those fields independently of either agent and regrades both arms from their SQLite state changes and caller evidence.

The public selection has seven scenarios, one per type. Of 140 existing dev scripts, 52 appeared by exact ID in the pinned public evidence, tests, code or review documents. The enrollment seed orders the other 88 by SHA-256 within type. Selection digest `6b907a4ae7de10a380a9826b200a27fcaca1973b5513cbc3b1060435b11a85bd` commits the exclusions, source paths and chosen scripts. This establishes exact-ID novelty within that public history. The corpus has already undergone deterministic controls and related scenarios share bank fixtures. Three repetitions yield 21 assignments per arm, with adjacent version pairs and alternating first arm. The model ceiling for all 42 attempts is $0.5502. Speech and caller synthesis each cost zero on this lane. [Public selection](../runner/paired_selection.py)

From the installed canonical checkout, the following commands qualify fixture routing and run one previously unattempted slot. Run the same final command to advance by one, or omit `--limit 1` to finish the remaining fixed assignment. An interrupted reservation stays held with an infrastructure outcome. The journal never resubmits it. The model and ordinary budgets remain subject to the installed credit-only ledger.

```powershell
python -B -m runner.paired_public qualify --suite dev
$devPlan = python -B -m runner.paired_public plan --suite dev | ConvertFrom-Json
python -B -m runner.paired_public run --suite dev --live --expect-plan $devPlan.plan_sha256 --limit 1
python -B -m runner.paired_public review --suite dev
```

The separate `smoke` suite pairs the ten original public scripts once per arm. Its 20 assignments can use at most $0.262 of model credit. Each suite keeps its own one-use admission, raw calls, canonical tickets and offline summary under `results/local/public-{dev,smoke}-paired-luna-text-v1`. A new source fingerprint requires a different enrollment. The two public cohorts stand on their own. Neither is part of the independent evaluation.

## Qualifying the supported model for the frozen study

Two local status commands report the acquisition files and owner freeze records without opening the independent caller directory. A present file can still fail the subsequent receipt or freeze validation.

```powershell
python -B -m runner.paired_qualification status
python -B -m runner.paired_frozen status
```

The original typed caps and Nano forecast belong to their recorded model. Luna uses the existing estimator on actual v0 Luna measurements from ten public text smokes, three previously declared long dev text scripts and the original thirteen clean direct-PCM sizing scripts. Both arms of the public smoke suite produce their own receipts. Every v0 sizing miss needs a trace-backed disposition in the existing failures table. The acoustic stage needs the prepared public caller cache, an isolated billing interval, and matching project readings and local submissions.

The proposal includes seven separate resource envelopes and all eligible measurements. A normal ending with complete receipts is eligible for sizing even when the task failed. Each type takes twice its measured maximum for each resource. A missing text or audio stratum takes that modality’s eligible pooled maximum for the affected dimension. The input envelope also covers the observed token preflight estimate. The proposal prices each typed slot at Luna rates, reports the two development-wave bounds and includes caller-cache and judge allowances. [Existing estimator](../runner/type_caps.py)

For an owner-authorized, funded calibration, `$publicSizingCache` points to the existing WAV cache for the ten smokes and three long dev cases. Each sizing attempt uses the existing public pilot ceilings of $0.0131 model credit and, for acoustic trials, $0.0925 speech credit. The existing journal and fresh reservation rules apply to retries.

```powershell
$smoke = python -B -m runner.paired_public plan --suite smoke | ConvertFrom-Json
python -B -m runner.paired_public run --suite smoke --live --expect-plan $smoke.plan_sha256
$text = python -B -m runner.paired_qualification plan --stage long-text | ConvertFrom-Json
python -B -m runner.paired_qualification collect --stage long-text --live --expect-plan $text.stage_sha256
$audio = python -B -m runner.paired_qualification plan --stage acoustic --cache $publicSizingCache | ConvertFrom-Json
python -B -m runner.paired_qualification collect --stage acoustic --cache $publicSizingCache --live --expect-plan $audio.stage_sha256
python -B -m runner.paired_qualification close
```

The default proposal command replays the archived evidence offline. On the completed acquisition, 22 of 26 rows had a normal ending and complete metering. The original score was 15/26. One frozen clarification check rejected a question grounded in both returned purchase dates. The three acoustic verification failures and one pre-OTP failure remain open, including a specialist handoff without consent. The proposal reports each original miss and its evidence class. [Original public evidence and adjudication](evidence/paired-luna-sizing-review/README.md)

```powershell
$proposal = python -B -m runner.paired_qualification propose | ConvertFrom-Json
$proposal.cap_table.estimates
$proposal.baseline_qualification
python -B -m runner.paired_qualification approve-caps --owner-accepted --expect-table fb25688dc9c982c806730a4f4b8b9367c6514af900832c3cc552e05b69b0f601
```

The accepted table has SHA-256 `fb25688dc9c982c806730a4f4b8b9367c6514af900832c3cc552e05b69b0f601`. Its resource proposal SHA-256 is `06f00013cb92d0e9109cb2a215aefb78b0bc68850f50b849478ba8321a7323da`. Either digest can bind the owner’s decision. The command writes only `agent/paired_luna_caps_approval.json`. A verified release profile belongs at `agent/paired_luna_profile.json` once baseline evidence and current funding qualify. The current cohort still fails that gate. The owner’s development read, independent author’s replacement pack, external control totals, registered corpus digests, baseline G1 and smoke acceptance, approved dev fix list and exact tags remain separate release gates. [Freeze ledger](../battery/FREEZE.md)

## Owner invocation for the supported matched study

Run the following locally from the installed qualified evaluation host. `$v0Tree` and `$v1Tree` are exact clean tagged policy checkouts, `$devCache` is the public dev WAV cache and `$externalPack`, `$privateCache` and `$pairOut` are the owner’s disjoint private directories. The v0 development commands belong to baseline evaluation. The coordinator runs after v1 approval. Workers execute the common qualified transport and verify the respective tagged policy, bank and grader against that host before spending. A historical checkout can supply policy without having the new runner installed in it.

```powershell
python -B -m runner.paired_frozen dev --version v0 --checkout $v0Tree --mode text --workers 1 --live
python -B -m runner.paired_frozen dev --version v0 --checkout $v0Tree --mode audio --cache $devCache --workers 1 --live
python -B -m runner.postfreeze --luna --v0-checkout $v0Tree --v1-checkout $v1Tree --dev-cache $devCache --pack $externalPack --cache $privateCache --out $pairOut --workers 1 --live
python -B -m runner.paired import --luna --v0-checkout $v0Tree --v1-checkout $v1Tree --pack $externalPack --cache $privateCache --out $pairOut
```

The first two Luna v0 development speech windows use the original 150- and 500-slot targets. The ledger counts each earlier study’s outstanding liability against available credit and keeps its posted history. On the shared Luna profile, the paired and v1 development queues alternate at the original condition barriers. A private version pair must fit together in the same window. Import checks raw receipts, replayed grades and the sealed caller WAVs before releasing complete results into the tagged v1 checkout. The supported comparison covers text and direct PCM. The separate browser-serial latency panel requires its own supported-model qualification. Earlier journals and import commands continue to use their original profiles.

The owner approved a provisional $80–120 Deepgram forecast. The runner uses $120 for forecast admission, alongside its measured model forecast and caller-cache allowance. Every wave must separately fit its full worst-case reservation. The limits are the posted project balance, the remaining ordinary speech and LLM budgets and the gross credit-only sources of $190 Deepgram and $72 OpenAI. The original acoustic pilot and all uncertain attempts keep their own liabilities.

## Pin after the calibration and freeze gates

```powershell
python -m runner.calibration pin --accept-primary --owner-read-waves
python -m runner.waves plan
```

The earlier primary profile used **27 of 36** conversations from its original text, recheck text and repaired acoustic journals. The later **GPT-6 Luna** comparison used **22 of 26** eligible public v0 observations. Its correction stratum had one eligible text call and zero eligible audio calls. Hinglish had zero eligible calls. Those dimensions used pooled maxima. Each profile pins its own cap table and evidence hashes. A retry reserves its type’s full allowance again. [Earlier cap calculation](evidence/natural-callers/type-caps-final.md) · [Luna sample and pooling by type](evidence/paired-luna-sizing-review/README.md)

The six untyped acoustic canaries are budgeted at the largest approved value for each dimension. The eight wiring/G1 slots are budgeted at the larger of those values and the fixed G1 envelope for each dimension. Live G1 continues to enforce its separate pilot limits. Including those allowances, the judge and caller cache, the full first-attempt bound is $270.942508508 Deepgram and $25.801844100 OpenAI. The provisional forecast and the funded-wave rule govern admission. A pilot debit below $0.25 can defer the tariff match to the first sufficiently large measured wave. Retain the pilot reservation in that case.

## Frozen development baseline

Prepare the frozen development caller cache as usual. The standard measured runner reads the billing API before launching audio and after all outstanding attempts finish. The same project key must have read access to balances and request usage.

```powershell
python -m runner measure --split dev --agent-version v0 --mode text --live
python -m runner measure --split dev --agent-version v0 --mode audio --live
python -m runner measure --split dev --agent-version v0 --mode serial --workers 1 --live
```

The first development speech window targets 150 calls, beginning with combined noise and codec. The second targets 500. Later windows take the remaining eligible slots that can be fully reserved. Retries need a fresh, funded ticket in the same window. A cutoff or interrupted worker resumes in the original journal using the same opening observation. A smaller ready cohort can finish in its own window. The fixed assignment and all repetitions are retained.

## After the v1 freeze

Prepare the private caller cache and both frozen checkouts, then run the coordinator from the v1 checkout. The existing held-out preflight and release checks still apply.

```powershell
python -m runner.postfreeze --v0-checkout $v0Tree --pack $externalPack --cache $privateCache --out $pairOut --live
```

Each held-out assignment keeps its two adjacent version slots and its original counterbalanced version order. The coordinator drains the held-out pair and development combined-condition cohorts, then the clean cohorts, then the single-factor conditions. It finishes development text and runs the dedicated one-worker serial panel without overlapping a measured queue. Held-out scenario content, outcomes and scripts stay inside the private journal until the complete paired import. The frozen human panel records a separate billing window for each microphone session.

## Posted readings and recovery

The runner records a time-stamped project opening balance, the cohort's end time, a closing balance and provider usage for the interval. It compares each available usage metric independently and checks the posted charge. When official usage and per-request dollars substantiate a contractual rate, it settles the actual project debit. A complete speech receipt can coexist with a missing model receipt. That attempt keeps its full model allowance.

The ledger persists each opening, assigned slot, retry ticket, usage observation and settlement. A second speech wave cannot dispatch while a previous window is open. Once the complete journal closes, its `speech-waves.jsonl` records the per-wave evidence for release and offline verification. To inspect aggregate progress or retry a delayed closing reading, use the window ID reported by the status command.

Every live speech worker holds a shared process lock for the duration of provider use. Opening and closing a measured billing interval take the exclusive lock. This lets multiple prepaid workers in the same wave run concurrently and prevents a previously reserved diagnostic or microphone call from starting inside the interval. The scheduler counts the 150 and 500 targets against development-v0 alone.

Automatic settlements retain fractional dollars. They allow for the reported precision of both balances and the accumulated rounding of itemized request dollars. A positive provider charge requires a positive posted debit. The original hand-read pilot balance retains its declared display precision. A posted match for the exact repaired pilot and a deferred pilot are recorded separately in the profile. Receipts link both UTC observations, the request interval, local meters and the posted charge. Private paired import checks them against the shared ledger, and the published manifest preserves the receipt-file hash.

```powershell
python -m runner.waves status
python -m runner.waves close WINDOW_ID
```

A missing meter, contaminated interval or unexplained balance difference preserves every hold in the affected window and stops further speech dispatch. Re-run the original measured command after the reading posts. Normal closure is idempotent. When the owner reviews an unresolved window and explicitly chooses to continue with every reservation held, record that decision with `python -m runner.waves retain WINDOW_ID --owner-authorized`. The remaining study must still fit the hard limits. A reservation refusal or a proposed cap change goes back to the owner.
