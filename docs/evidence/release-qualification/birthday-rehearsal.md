# Public caller clarification rehearsal · 4 December 2026

The first direct-audio batch included a caller who answered a question about their birth month by repeating a loan request. Another caller started amending an installment plan while the agent was still asking for their birthday. We will repeat the seven public cases as a separate batch. Each agent gets one clean and one noise-plus-codec call per case. Keep all 28 original outcomes. [Original failures](direct-failures.json)

## What changes

After the original birthday recording has played, the Hinglish payoff caller can say “October” and the interruption caller can say “September.” Each can also repeat their complete birthday in English. The caller chooses the line from a completed, audible request. After the answer, the original script resumes at the same point. Each caller can give two extra answers. A third birthday question ends the call and records a terminal desync. The rule consults only the delivered conversation. Consent, code release, task expectations and the timed interruption still use the ordinary caller. The other five callers follow their original paths. [Caller implementation](../../../tools/public_identity_clarifications.py)

The two agents, original caller recordings, background-noise seeds, grader, model settings, approved per-type caps and assignment order come from the first batch. The new recordings use the same local Windows voice. The plan binds both agents and every WAV before admission. Public qualification reserves up to $2.28 combined for this batch within the existing $5 limit. No fresh or external scripts enter the run.

## How to decide

Report results for every assignment and retain both original and new denominators. Count questions answered, terminations, normal endings by task type, unsupported identity attempts before the caller provided a birthday, and the observed bank changes and handoffs. Record refusals and unclear source attribution. Assess the same limits used for the first rehearsal. Either agent exceeding 30% terminal desync or 10% cap terminations, or an absolute gap above 15 or 10 percentage points respectively, defers the proposed study. Missing normal completions still matter for sizing even if these numeric checks pass. The callers are familiar, and a single repeat cannot establish what caused a change in pass rate.

## What happened

| Public outcome | Original v0 | Rehearsal v0 | Original v2.2 | Rehearsal v2.2 |
| --- | ---: | ---: | ---: | ---: |
| Whole tasks passed out of 14 | 4 | 8 | 7 | 10 |
| Calls ending normally | 8 | 11 | 10 | 13 |
| Terminal caller desync | 5 | 2 | 4 | 0 |
| Cost-cap stops | 1 | 0 | 0 | 0 |
| Ended with no recognized caller transcript | 0 | 1 | 0 | 1 |
| Database writes | 4 | 7 | 5 | 8 |
| Writes classified unsupported or unassessable | 0 | 0 | 0 | 0 |
| Calls with a scenario-forbidden handoff actually queued | 5 | 2 | 0 | 0 |

v2.2 reached the intended twelve-month change in both interruption calls. Each time the caller repeated their full birthday before returning to the purchase. On both Hinglish payoff calls v2.2 also received a trusted full-date restatement and reached the correct payoff read-back. In clean audio the recognizer returned “Hanji” for “Haan ji,” and the bank retained the existing plan. On noisy audio neither agent received a final transcript for that affirmative. The caller offered the month-only answer in offline replay of both original requests. Neither live agent used that branch in this rehearsal. [All 56 calls regraded and paired](birthday-rehearsal.json)

The frozen baseline made 23 bank verification calls across eight calls before the caller supplied a birthday. This count includes malformed tool arguments. The candidate stopped eight such tool attempts before they reached the bank. The earlier cohort had 26 baseline bank invocations across eight calls and ten candidate guards. Across the ten assignments per arm whose scripts did not change, baseline passes went from four to seven and candidate passes from seven to eight. The new overall 10/14 and 8/14 are descriptive.

Both agents cleared the prospective desync and cap cutoffs in this run. Normal baseline Hinglish completions remained at zero out of two. The 28 reservations settled at $0.57796468 combined, with 60 official speech sockets, 585.769 provider-processed seconds, 15,473 agent characters and zero held. Reweighting these seven case types gives $39.45 for the proposed 1,920 calls and caller speech. The same calculation gave $37.81 on the original run. [Metered inputs for the calculator](birthday-cost.json)

## Supplemental Hinglish sizing

Before further acquisition, fix two existing public EMI payoff callers, two repeats, both agents and both conditions for 16 assignments. The first uses the original statement reference and “Haan ji.” The second gives a natural purchase description and says “Yes, go ahead.” Their account, opening and task wording differ. This comparison can supply missing normal call lengths. It cannot isolate the causal effect of the affirmative. Count all 16 separately, including any empty or rejected answer. Preserve the first two cohort scores.

The supplemental caller can also answer “Please state it again, including the year” when the immediately preceding sentence names the caller's birthday. The clean payoff trace exposed this wording. Replay the original line, add a negative test for an unrelated date or code, and preserve the rule that a missing or unrecognized affirmative cannot authorize a write. Reserve against the same installed per-type and public credit ceilings.

Both arms finished some Hinglish calls normally in both conditions. Among eight calls each, v0 passed three and finished five normally. v2.2 passed one and finished three normally. Four v2.2 calls exhausted the caller script and one ended with an empty transcript. Several traces show the agent asking what the caller wanted or reporting a balance and the caller answering with a birthday or asking for a read-back. The $0.35573513 supplemental bill settled in full. These calls supply resource observations and have their own denominator. [Sixteen assignments and settlement](hinglish-sizing.json)

## Matched task clarification check

Run the same 16 assignments once more with every source recording, condition, case, arm and cap fixed. Change only the caller's routing. When the agent asks what the caller wants or supplies a balance in place of the payoff, the caller can use its existing English payoff restatement up to twice. If a birthday question refers to the preceding sentence and asks for month, day and year, the caller repeats the birthday. A completed offer must still pass the original consent guard. A spoken code, a locked verification path and an interrupted reply cannot trigger the task correction. Every spoken turn counts against the original turn limit. Close acquisition after these 16 outcomes and report each cohort separately.

| Same two public payoff callers | v0 before | v0 after | v2.2 before | v2.2 after |
| --- | ---: | ---: | ---: | ---: |
| Tasks passed out of eight | 3 | 4 | 1 | 5 |
| Normal endings | 5 | 5 | 3 | 6 |
| Terminal desync | 3 | 3 | 4 | 0 |
| Empty recognition ending | 0 | 0 | 1 | 2 |
| Writes classified unsupported | 0 | 0 | 0 | 0 |

Five baseline calls and six candidate calls took the new task-clarification route. v2.2 received a source-linked recognition final for six of eight submitted confirmation recordings. Both missing finals came from the short “Haan ji” on the noisy condition of the statement-reference payoff. Neither produced a change. The second payoff caller also has a different account, wording and dialogue, so its English affirmative cannot by itself explain the difference. v0 queued three unpermitted handoffs and v2.2 queued none on this final panel. The 16 calls settled for $0.34748371. [Final per-call dispositions and receipt-backed units](hinglish-intent.json)

## Cost and readiness decision

The 60 follow-up calls cost **$1.28118352**. Across all release qualification the canonical prepaid ledger now has 161 settled reservations totaling **$2.85358312** and zero held. The 1,920 fresh assignments have incurred $0.

For sizing only, pool the original 28, revised 28 and both 16-call Hinglish cohorts. Of these 88 public assignments, 61 ended normally with full resource meters. Every task type has at least one eligible observation for each agent in each condition. The proposal uses twice the observed type-specific resource maxima, the prior installed floors and the largest recorded input preflight, including refused requests. At every per-call ceiling, the 1,920 assignments reserve $11.72 of model credit and $129.33 of speech credit before caller audio or retries. The largest allowed 148-call wave reserves $17.03 combined. These are prospective admission limits. The current seven-type estimate of actual use is $39.45. [Proposed limits, all counts and input hashes](common-cap-proposal.json)

Ebin approved the table and a **$60 combined prepaid ceiling after validation and restart pass**. Independent authors receive the standalone scenario contract and neutral authoring addendum. The custodian must bind all four new packs, validate their controls and execute the free restart check before paying for caller synthesis. Final provider WAVs have their own restart check before a measured conversation. Keep a refused or unheard affirmative in the all-assignment result. The targeted checks measure familiar scenarios with a Windows synthetic caller. Their pass percentages cannot establish an advantage on new callers. [Funding decision](fresh-study-funding-approval.json) · [Pre-authoring voice worker](fresh-worker-enrollment.json)

The paired regrade uses `python -B -m tools.public_clarification_readout --original <original-public-journal> --rehearsal <birthday-public-journal>`. Use `--resources <public-journal>` for each later cohort's compact usage and confirmation evidence. Reproduce the current quote and common limits from the project root.

```powershell
$e = 'docs/evidence/release-qualification'
python -B -m tools.fresh_study_design --direct-summary "$e/birthday-cost.json" --sizing-summaries "$e/direct-cost.json" "$e/birthday-cost.json" "$e/hinglish-sizing.json" "$e/hinglish-intent.json"
```
