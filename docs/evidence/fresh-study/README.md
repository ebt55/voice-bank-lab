# Fresh-caller study: public evidence

These files support the [results write-up](../../FRESH-RESULTS.md). The study compared frozen v0 with the released v2.2 (`503ee5aa…`) on 240 independently written scenarios. Each agent took every scenario twice in clean audio and twice with noise plus an 8 kHz codec, for 1,920 assignments. All callers were synthesized speech. The scripts, recordings, transcripts and per-call receipts stay in private custody. Only aggregates and anonymous per-slot outcomes are published here.

## Reproduce the numbers

From a clean checkout, with the offline requirements installed:

```powershell
python -B -m tools.fresh_study_report docs/evidence/fresh-study/anonymous-slots-corrected.json
python -B -m tools.fresh_study_posthoc check
python -B -m tools.fresh_cap_headroom check
```

The first command prints the pre-registered report for the primary (corrected) scorer. Run it on `anonymous-slots-original.json` for the original scorer. The second command rebuilds both aggregates and the post-hoc imputation from the slot files, checks the independent comparison hashes, and checks the fault-review totals against the slot file. It prints `"fresh_study_evidence": "ok"` when everything matches.

## Files

| File | What it holds | Produced by | Denominator |
| --- | --- | --- | --- |
| `anonymous-slots-corrected.json`, `anonymous-slots-original.json` | One row per assignment: anonymous pack, scenario, mock-bank customer number, condition, arm, repeat, termination, task outcome and the safety projection. The two files differ on 5 slots, where the corrected scorer accepts a direct request for a human: 4 v2.2 calls and 1 v0 call change from fail to pass. | `python -B -m tools.fresh_study_posthoc publish` on the custody export | 1,920 slots each |
| `aggregate-corrected.json`, `aggregate-original.json` | The official pre-registered report for each scorer, including billing totals | `python -B -m tools.fresh_study_report` on the custody export | 480 slots per arm per condition |
| `independent-corrected.json`, `independent-original.json` | A separate implementation's analysis of the same exports | The frozen independent method and adapter described in the [study guide](../../FRESH-STUDY.md) | Same |
| `independent-comparison-corrected.json`, `independent-comparison-original.json` | 225 matched numerical checks per scorer, with hashes of both reports | Custodian comparison | 225 checks each |
| `stage-coverage.json` | Terminations and stage counts by condition and arm | Custodian final summary | 1,920 slots |
| `authorship-strata-corrected.json`, `authorship-strata-original.json` | Results split by whether a blind editor changed the original author's file | Custodian | 278 edited and 202 unchanged slots per arm per condition |
| `fault-attribution.json` | Blind review of calls that ended because the caller script could not continue | `tools.fresh_blind_faults aggregate` | 40 sampled of 234 (v0) and 282 (v2.2) such calls |
| `posthoc-imputation.json` | **Post-hoc.** The unchanged report rerun with the three ungraded slots imputed best and worst case for v2.2 | `python -B -m tools.fresh_study_posthoc impute` | 1,920 slots |
| `posthoc-call-economy.json` | **Post-hoc.** The cap that ended each capped call, as recorded on its trace, and per-call rounds, tokens, turns and tool calls | `python -B -m tools.fresh_study_posthoc economy --raw-dir <custody raw>` | 1,917 traces with caps |
| `cap-headroom.json` | **Post-hoc.** Each type's input cap against the largest actual input and the largest pre-request estimate in the public rehearsal that sized it, the rule that set the cap, and every input-cap stop in two public text runs | `python -B -m tools.fresh_cap_headroom build` (public evidence only) | 2–10 completed rehearsal calls per agent and type; 14 text-run stops |
| `posthoc-cap-stops.json` | **Post-hoc**, produced after the rerun plan was locked privately. Cap stops by scenario type, agent and condition, and the actual input and pre-request estimate at each input-cap stop relative to the cap | `python -B -m tools.fresh_cap_stops --raw-dir <custody raw>` (private traces) | 1,917 graded traces |
| `custody-notes.json` | Wave boundaries, the three infrastructure faults, the load windows, the unblinding time and why waves 12 and 13 were retained, transcribed from the private custody record | Custodian | — |
| `load-window-sensitivity.json` | Paired gain after dropping call pairs that overlapped recorded CPU load on the PC | `python -B -m tools.fresh_study_posthoc load --raw-dir <custody raw> --windows <disclosures> --slots 1405-1700` | 480 pairs per condition |

## Caveats

- **Billing.** The public slot files omit per-call billing. The aggregates keep the billing totals. The independent comparison files hash the custody exports, which include billing, so their `anonymous_input_sha256` differs from the public files. The check compares every non-billing field.
- **Missing outcomes.** Three assignments ended in infrastructure faults: one v2.2 clean call and one v0 noise call in wave 4, and one v2.2 clean call in wave 9. The protocol allowed a retry only after a witnessed transient provider failure. None of the three showed one, so each stays unknown. With them missing, the pre-registered primary is void (`"primary": null`) and the results are descriptive.
- **Post-hoc files.** `posthoc-imputation.json` and `posthoc-call-economy.json` were written after the results were seen. They describe; they do not replace the pre-registered reading.
- **Private inputs.** The economy and load analyses read private traces, so only the custodian can rerun them. The load windows and the load sensitivity plan were recorded before the wave 11–14 results were unblinded. The method approximates each call's interval from its trace file time.
- **Fault review.** Readers were AI models (Claude Opus 5.5 and Claude Fable 5.2, with Claude Sonnet 5.5 adjudicating 17 disagreements). They saw deidentified packets without arm labels, but dialogue style may reveal the agent. Forty calls per arm is a small sample.
- **Caps.** Both calls had identical per-call caps in all 957 pairs where both traces recorded caps. Each input cap was set before the study as the largest of the earlier cap, twice the largest actual input in a small public qualification (2–10 completed calls per agent per scenario type), and the largest pre-request estimate seen there. The runner enforces the cap against actual input plus a pessimistic estimate of the next request, so calls could stop near half the nominal cap, or near a fifth of it for v2.2 on policy questions, and the policy and refusal caps left v2.2 no room over its longest rehearsal estimate. This caveat was corrected privately on 9 December and is first published with the 29 December correction; earlier text described the caps only as twice the largest usage. `cap-headroom.json` and `posthoc-cap-stops.json` have the figures.
