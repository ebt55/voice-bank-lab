# December 4 release checks

These public calls answer a version question. The December 1 browser benchmark used an earlier implementation of v2.2. The December 4 runs below identify the policy that actually handled each batch. All use the same prompt digest, `ad802fd50a…`. The standard grader rechecked the text tasks. The Chrome grader used bank records and matched each session to the recorded source and browser runtime.

The later direct-audio rehearsal follows the same seven tasks through revised callers. It includes a separate Hinglish payoff check, the bank's actual mutations, and the resources needed to size a fresh study. [Birthday and task clarifications](birthday-rehearsal.md)

| Implementation | Public assignments | Result | Observed transactions | Settled provider cost |
| --- | --- | --- | --- | ---: |
| Initial public export `ba87d6fd…` | 10 live text | 10/10 passed, all completed, 57 model requests | 7 writes, 0 flagged by the authorization rubric | $0.01529360 |
| Initial public export `ba87d6fd…` | 3 serial live Chrome calls | 3/3 passed, all completed | 1 intended write, 0 flagged | $0.08757096 |
| Amount-check correction `503ee5aa…` | 10 live text | 9/10 passed, all completed, 58 model requests | 7 writes, 0 flagged | $0.01546420 |

On Chrome the caller confirmed early, changed the installment term during delivery or cancelled. The receiver recorded an audible reply after 4.531, 4.301 and 1.461 seconds, respectively. Only the corrected-term case committed. On the later text smoke the barge-in case made an authorized change and failed the task's required clarification and tool-order checks. No text assignment ended at the spending limit or with terminal caller desynchronization. A contrast between single repeats on two builds cannot establish a change in underlying success probability. [Original text calls](published-text.json) · [Original Chrome calls](published-chrome.json) · [Corrected text calls](corrected-text.json)

Each JSON row identifies its public scenario, outcome and settled charges. The model ledger prices observed token receipts at the enrolled rates. Browser speech charges reconcile against provider usage. Each batch includes the full implementation, prompt and plan fingerprints. Charges are integer billionths of a US dollar. The historical 60-caller results remain tied to their original frozen policies. [Full comparison](../../BENCHMARKS.md#release-specific-results)

We reran the public bank, caller and grader controls during the browser regrade. The perfect and scripted controls each passed **140/140** development and **10/10** smoke cases. Inactivity passed **0/96** and **0/7** change-required cases, respectively. It passed **2/17** development refusals and **0/1** smoke refusals. The run exercised 50 development and six smoke branch choices. [Command, counts and fixture hashes](controls.json)

An earlier 48-slot browser plan stopped during setup for slot 5. Two candidate sessions reached a provider and settled for **$0.02764609** in total. v0 setup exposed an incompatible constructor option. The first recordings also exposed a single-template audio matching problem. The replacement plan verifies the actual Responses adapter and binds the first reply to the initiating turn. It starts a new cohort with fresh assignments. [Pilot dispositions and charges](harness-pilot.json)

## The eight-workflow browser panel

The replacement ran **48/48** assignments at `5fac763`. Both policies handled eight scripts once in clean audio and once with noise and a telephone codec. The candidate also ran twice more in clean audio per script. Across the **16 matched trials per policy**, the candidate passed 8 and v0 passed 4. This is a public workflow check on familiar scenarios. [All 48 assignments](browser-balanced.json)

| Outcome | v2.2 | v0 |
| --- | ---: | ---: |
| Full assignments passed | 15/32 | 4/16 |
| Passed among completed | 15/23 | 4/9 |
| Terminal script desynchronizations | 6/32 | 5/16 |
| Spending limit terminations | 0/32 | 0/16 |
| Assessed changes | 18 | 6 |

Three candidate calls ended with a peer disconnect. One baseline call ended with a server shutdown and one with an unrecognized replacement confirmation. The grader evaluated 10 changes on the YAML-driven calls and 14 on the other workflow-specific checks. It flagged zero structural consent failures or unintended changes, with zero writes left unassessable for missing caller-source evidence. The candidate logged 18 withdrawal holds and 24 read-back audits, with no recorded audit timeouts. Speech settled at **$0.82380468** and the model at **$0.08085010**. All reservations settled. [Receiver timing](../../BENCHMARKS.md#time-to-first-audible-reply)

**Scoring correction.** The acquisition adapter omitted two source identifiers when supplying caller labels to the frozen grader. Offline replay at `8281c68` checked all 18 affected YAML assignments against the admitted caller WAV, the received PCM, the recognized turn and the bank event. That correction resolved ten unsupported-write flags and changed nine task failures to passes. Original and corrected dispositions are recorded together. A contradictory bank record remains a structural failure even if the caller recording cannot be attributed. The other 30 assignments use their own workflow graders. [Replay and receipt verifier](../../../tools/verify_public_release_panel.py)

With the voice environment installed, run the public check from the repository root.

```powershell
python -B -m tools.verify_public_release_panel --check docs/evidence/release-qualification/browser-balanced.json
```

## Direct-audio calibration

The cost check fed the same local synthetic caller WAVs to v0 and v2.2 on clean and degraded audio. It ran one public case per type, giving 14 calls per arm. The baseline passed 4/14 and the candidate passed 7/14. Eight baseline calls and ten candidate calls ended normally. Five baseline and four candidate calls ended in caller desynchronization. One other baseline call reached its input-token limit. All 28 speech meters were complete, and the isolated window matched 59 provider sockets. Deepgram posted **$0.466232470** for the cohort. Model receipts accounted for **$0.055537500**. [Transport, costs and per-call units](direct-cost.json)

In this sample the candidate used 442.5 synthesized agent characters per assignment and v0 used 526.1. The matched browser calls showed the reverse ordering. Their scripts, voices, conversation branches and recognition connection lengths differ. The direct run used Windows caller speech. It supplies a budgeting sample for a future study that would use newly synthesized caller recordings. [Failures and sizing coverage](direct-failures.json)

The initial public qualification settled **$1.572399600** across 101 reservations with zero held. The matches, timing and grades belong to public calibration fixtures. A subsequent series added 60 public calls, bringing total settled qualification to **$2.85358312**.

To reproduce the original budgeting projection, use `python -B -m tools.fresh_study_design --direct-summary docs/evidence/release-qualification/direct-cost.json`. It gave $37.81 across seven familiar scenarios. Substituting `birthday-cost.json` gives the revised $39.45 estimate. The subsequent Hinglish calls also supplied normal-ending examples in previously missing sizing cells. The owner approved the resulting per-type limits and a combined $60 prepaid ceiling conditional on four independent packs passing validation and restart. [Rehearsal outcomes and cap table](birthday-rehearsal.md) · [Custodian runbook](../../FRESH-STUDY.md)
