# Fresh callers, rerun with larger caps: stopped before it finished

**Status, 23 December 2026.** This rerun did not finish. It stopped in wave 9 of 14 on 20 December because a project credential expired. That was an operator fault, not a failure of either agent or of a provider. The owner decided not to replace the credential. The plan was locked privately on 9 December 2026, before any rerun call, and is first published here, so its date cannot be checked from public history.

| Assignments | Count |
| --- | ---: |
| Planned | 1,920 |
| Attempted, including one v2.2 call that crashed | 1,115 |
| Started, then failed on the expired credential, with no usable outcome | 4 |
| Never started | 801 |

These counts come from the private ledger and run records. This repository does not contain the files needed to check them.

- **No comparative result has been read or reported.** By the operator's record, no grade has been read and nothing has been tabulated by agent.
- **What the operator did see.** A v2.2 call crashed in wave 2, for an unknown reason, and the operator knew it was v2.2's. While working out why wave 9 stopped, the operator also read the agent, condition and ending category of one call, and the ending categories of that wave's seven recorded calls. Between waves the operator read billing and infrastructure figures.
- **Load.** At least five waves (2 and 5 to 8) ran while the PC was in other use.
- **Whether the partial run will be analysed is undecided.**
- **The first run's results stand as published,** with their stated limits. [First-run results](FRESH-RESULTS.md)

## What the plan would make of the missing calls

The plan already covers missing calls. Every ungraded or unrun assignment is filled twice: once in v2.2's favour, where its missing calls pass and v0's fail, and once against it. A difference counts only if both fills agree in sign and in significance. Any other way of analysing the partial run, such as dropping the missing calls, would be post-hoc.

The rerun kept the first run's published schedule, so the missing calls can be counted by agent. The 805 are 201 v0 and 201 v2.2 calls in clean audio, and 201 and 202 with noise. The crashed call adds one v2.2 call in clean audio. That leaves 403 of the 960 calls in each condition to be filled, so the two fills would put the difference about 84 percentage points apart, or more.

To read "v2.2 lower" in either condition, v0 would need at least 203 more passes than v2.2 among the calls that have an outcome: 279 for v0 and 278 for v2.2, if every other recorded call has a grade, which has not been checked. "v2.2 higher" would need at least 202 more passes for v2.2. In the first run, over 480 calls per agent, the gaps were 37 passes clean and 32 with noise. v0 would have to pass at least 203 of its 279 calls, or 73%, even if v2.2 passed none, and in the first run it passed 40% of its clean calls and 36% with noise. So the plan's rule is very unlikely to separate the agents. If it reads "no difference detected at this size", that would mostly reflect the missing calls. It would not show that the agents are equal.

## What changed after the plan was locked

No agent, cap, scorer or schedule changed during the run. The rules for billing and for recording two unusual calls did change. The four amendments are kept privately and are summarised here.

| Date | Why it was added | What it does |
| --- | --- | --- |
| 9 December, before any rerun call | The plan wrongly said that near-empty recognition requests cost nothing. Each cost $0.00024. | Withdraws that rule. A wave can post at its total charge when the provider's list and the balance change agree. |
| 11 December, before any rerun call | Exact request-by-request matching had posted only 1 of the first run's 14 waves. | Posts the calls that can be matched and holds the others at their full reservation. |
| 15 December, after wave 2 stopped | The v2.2 crash left charges with no saved call record. | Assigns such charges by time. A crashed call gets no retry and counts as a missing outcome. |
| 20 December, after wave 9 first stopped | One finished call had complete usage but no recorded model charge, and the ledger refused it. | Lets that call in, held at its full reservation. Its outcome then counts instead of being filled, so any analysis must report the result both ways. |

The last two were written after seeing the problem they fix. The last one can affect a result, not only billing.

## The plan

The four sections from "Why rerun" to "How it will be read" are the text written on 9 December 2026, with one sentence changed on 23 December: the plan said the rerun "is published beside the first run", and it has not been. They keep the plan's own tense. The last two sections, on money and operating rules, were rewritten on 22 and 23 December.

The machine-readable plan is [`evidence/fresh-rerun/preregistration.json`](evidence/fresh-rerun/preregistration.json), unchanged since 9 December. In the public copy its two billing sections are withheld. They hold spending limits, the time of a balance reading and a billing rule that was later withdrawn, and nothing about how the calls are run, graded or compared. The complete file has the SHA-256 `df762b0a45d3de7ec470cdb96bc3ff1ba5b680b8d4c89a58d4e43eca436c65b1`, so it can be compared if it is ever published. Where this page's plan sections and that file differ, the file governs, except for the rule on near-empty requests that was withdrawn the same day. Claude Fable 5.2 reviewed the plan as described to it, without inspecting code, the ledger or custody records, and Ebin approved it.

## Why rerun

The [first fresh-caller run](FRESH-RESULTS.md) found v2.2 passing fewer tasks than frozen v0. Its per-call input caps then turned out to be tighter than described. The runner stops a call when actual input plus a pessimistic estimate of the next request would pass the cap, and the policy and refusal caps left v2.2 no room over its longest rehearsal estimate. [How the cap was enforced](FRESH-RESULTS.md#how-the-input-cap-was-enforced)

This rerun asks one question: **how much did those caps change the comparison on these 240 scripts?** It is a post-hoc sensitivity run on frozen agents, chosen after the first results were seen. It was to be published beside the first run, not to replace it. It cannot say whether v2.2 is worse on callers nobody has seen; these scripts and their results are known, so that needs a new independent pack.

## What stays the same

The four sealed packs, the 1,920-assignment schedule in 14 waves, both frozen agents through the same enrolled worker, the model (`gpt-6-luna`, reasoning off), the first run's caller recordings with no new synthesis, the noise and 8 kHz codec transformation, both scorers, the official report and the retry rule. Hashes for each are in the plan file.

Ebin decided to rerun these custody scenarios on the released v2.2 and frozen v0. The standing rule against rerunning held-out material on post-freeze releases covers a separate external directory, not this pack; the decision is recorded here because the two are close.

## What changes: the caps

Input caps rise to 4× the largest pre-request estimate recorded in any public rehearsal call, including calls a cap stopped, the same basis the first study's sizing used. Audio seconds, agent speech characters, wall time and both output limits double. The per-request output limit is sent to the model as its completion limit, so that is part of the change. No cap changes after the zero-cost dry restarts, whatever the first run's per-type cap-stop table shows.

| Type | Input tokens, first → rerun | Audio s | Agent characters | Wall s | Output tokens | Per-response output |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Single request | 44,416 → 157,604 | 46 → 92 | 1,416 → 2,832 | 184 → 368 | 762 → 1,524 | 150 → 300 |
| Multiple requests | 93,946 → 187,904 | 80 → 160 | 1,934 → 3,868 | 221 → 442 | 1,134 → 2,268 | 156 → 312 |
| Policy question | 23,375 → 93,500 | 16 → 32 | 378 → 756 | 43 → 86 | 194 → 388 | 90 → 180 |
| Refusal | 31,628 → 126,512 | 40 → 80 | 428 → 856 | 63 → 126 | 358 → 716 | 82 → 164 |
| Correction | 81,528 → 177,852 | 80 → 160 | 2,206 → 4,412 | 266 → 532 | 920 → 1,840 | 142 → 284 |
| Barge-in | 54,434 → 212,412 | 80 → 160 | 2,626 → 5,252 | 317 → 634 | 666 → 1,332 | 166 → 332 |
| Mixed Hindi and English | 93,946 → 272,696 | 80 → 160 | 2,056 → 4,112 | 266 → 532 | 1,134 → 2,268 | 156 → 312 |

## How it will be read

**Primary.** The official report on the rerun alone, corrected scorer, v2.2 minus v0 per condition, paired by script. Every ungraded assignment is filled at both extremes and both filled reports are the reading: "v2.2 lower" or "v2.2 higher" needs the same sign and a Holm-adjusted p below 0.05 at both extremes; anything else reads "no difference detected at this size".

**Rebuilding the first run's caps from the rerun.** The enrolled worker is unchanged, and nothing at run time enforces or logs the old caps. Instead, each trace already records what each cap measures. A call counts as passed "under the first-run caps" only if it passed and no first-run cap would have stopped it. The input check is exact. Wall time, output ties and audio that only date-of-birth recovery pushed over the line are indeterminate; those calls are filled at both extremes. Because the rerun sends its larger per-response and wall-time limits with every request, a rebuild classifies the rerun's own calls rather than replaying the first run, and it rebuilds pass or fail only. Two rebuilds follow:
- **First-run caps:** a drift check. Tolerances are three standard deviations of the run-to-run difference, estimated from the first run's own repeat-to-repeat disagreement: 25 and 24 passes for v0, 16 and 19 for v2.2, and 30 and 31 for the gap, clean and noisy. If both extremes miss any tolerance, the runs are reported as not directly comparable and no cross-run comparison is made. This only catches gross drift: passing it does not show the runs are equivalent, and any difference beyond two standard deviations is reported. The wall-time margin is the largest setup-and-teardown overhead seen in the paid smoke, rounded up to 5 s and at least 15 s, fixed before wave 1.
- **Input cap only:** what a rerun lifting only the input cap would have shown.

The cap's effect on the gap is the rerun's difference minus the first-run-caps rebuild on the same calls. Also reported: the original scorer, calls each old cap would have stopped by arm and type, per-type passes, endings, the same two safety measures, and a load sensitivity if any load is recorded.

## Money and stopping rules, rewritten

The plan set spending limits and called for a small paid check of public scripts before wave 1. Each wave reserved its full worst case before any call. A second wave left unsettled would stop the run for the owner. The wave that stopped has not been settled, so the rerun has no final cost.

## Operating rules, rewritten

The PC was to run nothing else heavy during the 14 waves, with any unavoidable load recorded with times before results were unblinded. At least five waves ran while someone was using the PC, and the load was recorded. Per-wave checkpoint totals could be seen, but no agent, cap, scorer or schedule could change during the run. The provider's model identifier was to be recorded for every request, along with the time the operator first saw comparative results. No such time exists, because none have been read.
