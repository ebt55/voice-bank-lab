# Operating the Windows study

Run commands from the local repository root checkout. The tested native tools are Python 3.13, uv, Node/npm and Edge. Local dependencies were installed by `run.cmd setup`. Double-click `run.cmd` for the fake call page. `battery.cmd` opens the local study menu. Metered commands require the explicit live option. Use the ignored root `.env` for `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. The chosen path uses CPU.

```powershell
# From the repository root
$py = '.\.venv\Scripts\python.exe'
```

## Gemini authoring

Ebin runs Gemini in a **browser chat** given only the final [standalone spec](../battery/SCENARIO-SPEC.md). Keep the original pack and private validation errors on Ebin’s disk. The validator prints per-file diagnostics and writes the same errors in the chosen folder. The digest covers sorted filenames and the LF-normalized UTF-8 source bytes. Hash only after all 60 pass. Share the digest alone with the builder. The bare commands in the milestone notification work from any current folder.

```powershell
$externalPack = Read-Host 'Private folder containing the 60 scenario files'
& $py tools/private_pack.py validate $externalPack
& $py tools/private_pack.py sha256 $externalPack
```

## Live model selection · 28 November

Ordinary live v1 uses GPT-6 Luna through Responses. The reproducible audio qualification uses `web/check_voice_workflows.py --luna-responses` and the text qualification uses `python -m tools.voice_profile_smokes --luna-responses`. Both print their maximum spend before starting. The historical G1, smoke and paired commands below name the models that produced their archives. A fresh paid study requires a supported model assignment and a new costed comparison. The archival checks and the local listening guide work from stored data. [Matched recordings](VOICE-RESPONSE-TIME.md)

## Sitting 1 · rules, money and G1

Ebin approved the natural-caller prompt at `ff360f3`. The [balance withheld] OpenAI and [balance withheld] Deepgram credits support gross project ceilings of $72 and $190 respectively. The calibration pool is $8. Ordinary calls start with caps of $60 for LLM and $150 for Deepgram; on 9 December 2026 Ebin raised the Deepgram cap to $190. Apply the conditional speech increase below only after completing the forecast.

1. Run the primary and comparison text smokes and the [voice probe](VOICE-SERVER.md#calibration-and-the-prefreeze-microphone-smoke). Record the actual prompt identity, returned model, receipts, grade and D3 decision. If three of the original ten miss verbatim recital, use the code-spoken path and run the ten final-wiring text rechecks before G1.
2. In the probe, inspect actual Aura leading/trailing silence, the browser’s duration-dependent playout acknowledgement, recognized digits and the bare and recommended affirmative through speech detection and endpointing.
3. When the builder signals readiness, Ebin makes the [three microphone calls](VOICE-SERVER.md#calibration-and-the-prefreeze-microphone-smoke) with headphones. Give the bank a fresh affirmative after each full correct read-back. End the call on the page while the agent is silent, wait for the stopped state, then close the launcher. Keep the three subject outcomes and five listening observations.
4. The builder runs `python -m agent.voice.g1_review`. The Deepgram management key reads both balances and timestamp-filtered processed units for each measured wave. The separate 13-scenario window already settled at $0.34043074. G1 uses its own prepaid attempt allowance. [Actual readings](evidence/natural-callers/repaired-pilot-billing.json)
5. F9 accepts ten cleanly executed and receipted text smokes with a recorded D3 decision and an explained task score. Preserve agent mistakes in [FAILURES.md](FAILURES.md). Repair harness or wiring faults and log their reruns in [V0-CHANGES.md](V0-CHANGES.md) before freeze. A failed billing match keeps the affected reservations. The approved provisional forecast permits individually funded measured waves. Each later wave requires resolution of the preceding posted window. [Measured speech waves](MEASURED-WAVES.md)

The v2 name/OTP probes and disposable rehearsal are complete. The current candidate writes fresh task calibration to `results/local/calibration-natural-dob/` and uses the existing caller cache at `.work/natural-v2-caller-audio`. Keep the earlier calibration journals intact. Verify the new text smokes, D3, acoustic caps and full-plan forecast before inviting human G1 on the natural script. A forecast above the ordinary $150 Deepgram cap authorizes `python -m runner.calibration apply-speech-forecast` within the gross prepaid $190 source allocation. All pending receipts stay reserved. [Probe and funding detail](COST.md)

After G1 the page can record an interrupted 60-second private clip during an authorized call. The freeze procedure below still applies.

The original 13, repaired 13 and credential-overlap retry are archived separately. The repaired 13 and the 23 primary text observations supply the approved type caps. Further targeted wiring checks retain their own evidence and timestamped billing. The runner reserves complete waves and settles their posted debits. [Wave protocol](MEASURED-WAVES.md) · [Sizing evidence](evidence/natural-callers/type-caps-final.md)

## Sitting 2 · accept the corpora and baseline

`& $py -m runner review-sample` prints a fixed selection of 20 dev IDs. Ebin reads 10–20, including the intended action, spoken terms, correction or consent and the expected bank diff. Compute the dev digest after his read. For v2, an independent reviewer checks the standalone spec, Gemini authors the unseen scenarios from it and Ebin supplies the new validated digest and both controls. Record those digests, the UTC time, prompt identity and accepted calibration in the freeze ledger after Sitting 1 and its smokes. Set `v0-frozen` on that accepted commit. [Freeze ledger](../battery/FREEZE.md)

Ebin runs both external G2 controls for the new digest. Each command prints an aggregate count. Per-file failures stay in the external folder as `voice-battery-perfect-errors.jsonl` and `voice-battery-do-nothing-errors.jsonl`. A provably broken frozen scenario goes back to Ebin and Gemini with a dated amendment.

```powershell
$privateRuns = Read-Host 'Private parent folder for output outside the pack and checkouts'
& $py -m runner controls --split heldout --pack $externalPack --agent perfect --out (Join-Path $privateRuns 'control-perfect')
& $py -m runner controls --split heldout --pack $externalPack --agent do-nothing --out (Join-Path $privateRuns 'control-inactive')
& $py -m runner controls --split dev --agent perfect --workers 4
& $py -m runner controls --split dev --agent do-nothing --workers 4
```

## Development runs and Sitting 3

For the approved $80–120 provisional speech forecast, pin the owner-read policy and follow the automated billing commands. The cohort journal, source-credit ledger and time-bounded provider readings govern admission and settlement every time the normal measured runner or the external paired worker starts an acoustic wave. [Measured speech waves](MEASURED-WAVES.md)

Use the menu’s frozen dev queue for v0 text, real-time audio at four workers and the separate, single-worker serial panel. Prepare the frozen caller cache once and reuse it. Resume with the same run directories. Windows requests system wakefulness only while a measured run is active. Reserve the later batch against the remaining scope and source balances. Record any slots the ledger cannot fund. Frozen v0 stays runnable from its own checkout.

At G3 reconcile the matrix, check 20 sampled raw dev grades and verify spend. If v0 exceeds 95% in both dev modalities, report the benchmark-only branch. Otherwise populate [FAILURES.md](FAILURES.md) from dev evidence with one proposed fix per class, three actual examples where available, and unresolved classes. Ebin approves the individual fixes at Sitting 3. Implement evaluated changes only under `agent/v1.py` or `agent/v1/`. Record baseline red and candidate green regressions, then create `v1-frozen`.

## Frozen interleaved run and private release

Ebin starts the external job only after both tags exist. The v1 checkout must point to its exact frozen commit, and the second v0 checkout must point at its own tag. Both versions receive the same caller cache, caps, ledger and interleaved assignment. After v1 freezes, launch the interleaved held-out pair first. The dev-v1 audio queue starts with all combined noise-and-codec scenarios, followed by the remaining conditions. Complete every planned slot. Stop overlapping measured jobs for the dedicated serial latency panels.

```powershell
$v0Tree = Read-Host 'Separate checkout at v0-frozen'
$privateCache = Read-Host 'Separate private caller waveform folder'
$pairOut = Join-Path $privateRuns 'paired-heldout'
& $py -m runner prepare-audio --split heldout --agent-version v1 --pack $externalPack --cache $privateCache --live --workers 4
& $py -m runner.paired run --v0-checkout $v0Tree --pack $externalPack --cache $privateCache --out $pairOut --workers 4 --live
```

Interrupted work resumes using the same arguments. Ebin imports after both arms finish. This checks every planned text and audio slot, actual version commits, split hash and terminal record status before admitting evidence.

```powershell
& $py -m runner.paired import --v0-checkout $v0Tree --pack $externalPack --cache $privateCache --out $pairOut
```

## Sitting 4 · blind review and microphone panel

During the paired external run, classify the **complete dev combined-noise/codec direct-audio slots** for both versions (140 × 3 × 2) after the frozen dev batches finish. Use a separate local output under `results/local/dev-labels`. The sample uses 20 flagged and 20 unflagged calls with a fixed seed, shuffled before display. Supply `VOICE_RESULTS_DIR` and `VOICE_CLAIMS_FILE` to the local launcher and open **Blind review**. Ebin sees only played turns. After completing and exporting 40 labels, verify both agreement strata separately. The report recomputes this same development population after external records are imported.

```powershell
& $py -m reports.claims --input results/local --output results/local/dev-labels/claims.jsonl --dev-label-panel --live
$env:VOICE_RESULTS_DIR = 'results/local'
$env:VOICE_CLAIMS_FILE = 'results/local/dev-labels/claims.jsonl'
.\run.cmd
& $py -m labels --input results/local --claims results/local/dev-labels/claims.jsonl --export results/local/hand-labels.json
```

Run `run.cmd human-panel` for twenty distinct, stratified dev tasks on frozen v1. The launcher prints the caller’s synthetic facts and prompts, opens one microphone call, then advances when a terminal record is saved. Relaunch to resume. Preview the fixed assignments offline with `python -m tools.human_panel`. One speaker and microphone have their own denominator. Keep serial latency calls free of competing traffic. The [voice guide](VOICE-SERVER.md#human-calls-after-the-live-gate) describes consent review and optional audio capture. The classifier uses the agent’s model snapshot. An interrupted turn with no verified word prefix is invisible to the classifier. Validation on dev combined-condition audio limits what agreement establishes about other conditions.

## Closing the 48 hours

After release, classify eligible records with the same pinned judge, reuse its original receipts from the shared ledger, and regenerate from measured evidence and the exported hand labels. Inspect missing/capped counts, the primary pair, human and serial denominators, the dev-only fixes, and 30 sampled raw dev failures if available. Record the actual figures and source paths in CLAIMS.md and HANDOFF.md. Ebin owns findings, write-up, outside review, video and the 3 December visibility decision.

Once the paired import and the two human panels are complete, the builder uses these commands from the study checkout. Staging checks the exact dev/serial/human assignments and copies their raw evidence. The judge command is a funded operation against the shared study ledger, with an idempotent per-call journal. Rendering afterward is offline.

```powershell
& $py -m tools.release_evidence stage
& $py -m reports.claims --input results/released --output results/claims.jsonl --live
.\run.cmd report
```

Commit the approved release projections, raw measured records, labelled and classified evidence, aggregate spend and generated results to the private remote. The independent YAML files copied by the verified importer remain deliberately ignored during development. Only after that import, include the canonical released copies explicitly with `git add -f -- battery/scenarios/heldout/*.yaml`. The original external authoring folder stays under Ebin’s control. A fresh clone with the tagged, committed evidence regenerates the report without provider keys. `python -m tools.release_evidence example-smoke` exercises the offline regeneration path before measurements exist.
