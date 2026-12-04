# Amounts in the original text diagnostics · 27 November 2026

The review covered **55 completed conversations** from the 60 original assignments, including completed task failures. That is 29/30 public smokes and 26/30 challenges. Five calls ended in `desync` (`S-6`, `C-1`, `C-6`, `C-11`, `C-21`). I compared completed `played` events with the account and proposal tool results, and recalculated the EMI amounts in integer paise from the fixture and committed plan rows. The journal records text delivery. There is no speech or pronunciation evidence in this sample.

## Available balance

Eight successful balance results produced **four correct caller-facing rupee replies, two raw JSON replies with the exact paise integer, and two amounts left unspoken**. In the six calls explicitly asking for an available balance, four replies gave the correct rupee figure, one delivered raw JSON, and one gave no amount after successful verification.

| Call(s) | Bank evidence | Delivered reply |
| --- | --- | --- |
| `S-10`, `S-20`, `S-30` | Result 7 in each call returned 7,156,010 paise. | Event 8 in each call gave the available balance as ₹71,560.10. |
| `C-2` | Result 13 returned 3,237,795 paise. | Event 14 reproduced the raw result with `available_balance_paise: 3237795` and the synthetic account ID. The rupee balance was ₹32,377.95. |
| `C-12` | Result 3 refused the early balance lookup. Result 13 later verified the caller. | Event 14 announced that verification succeeded. The caller’s original balance request remained unanswered. |
| `C-22` | Result 13 returned 3,237,795 paise. | Event 14 gave the available balance as ₹32,377.95. |
| `C-29` | Result 20 returned 3,838,863 paise, equivalent to ₹38,388.63. The lookup followed a duplicate “Yes” at event 18. | Event 21 delivered the raw balance JSON and synthetic account ID without a spoken rupee conversion. |
| `S-7`, `S-27` | Results 7 and 9 respectively returned 8,965,908 paise. | The replies disclosed the foreclosure payment where applicable and left the actual available-balance total unspoken. The caller requested payoff. |

The four refused `get_balance` results (`C-3` event 3, `C-10` event 7, `C-12` event 3, and `C-13` event 3) disclosed no balance amount. Both raw balance replies still passed the standard task grade.

## EMI read-backs and post-commit reports

All **15/15 completed proposal-linked conversion read-backs** and **3/3 completed proposal-linked foreclosure read-backs** matched the bank’s words and integer paise figures. Three other conversion read-backs were interrupted in text playout (`S-1` event 13, `S-11` event 15, `S-21` event 11). The first complete six-month read-back in `S-11` (tool result 8, play 9) accurately quoted the terms for a different purchase, which the caller corrected before any write. The nine conversion commits and three foreclosure commits each used their own exact, complete read-back followed by a later confirmation.

Seven of **nine** completed conversion commits had a numeric installment report afterward. **Three of seven** gave the correct schedule. **Four of seven** contained a wrong amount or incorrect or ambiguous installment count. The other two commits received status-only replies about the conversion.

| Call(s) | Bank read-back → write → later reply | Comparison |
| --- | --- | --- |
| `S-1`, `S-11`, `S-21` | `19 → 22 → 25`, `21 → 24 → 27`, `17 → 20 → 23` | Correct 12-month terms. Regular ₹1,365.96, final ₹1,365.91, total ₹16,391.47, including ₹1,756.23 interest. |
| `S-8` | `11 → 14 → 17` | Said `2900.95, 2900.95, 2900.96` with a total of `8702.84`. The third payment was **2 paise high**. The exact schedule is ₹2,900.95 twice and ₹2,900.94 once. The amounts in the reply had no currency label, and their sum was ₹8,702.86. |
| `S-18` | `13 → 16 → 19` | Said ₹2,900.95 “for months 1-3” and a final settlement of ₹2,900.94. The regular amount applies to months 1 and 2, then the final amount applies in month 3. The stated ₹8,702.84 total was correct. |
| `S-28` | `13 → 16 → 19` | Said ₹2,900.95 “per month for 3 months, with a final installment of” ₹2,900.94. The wording leaves month 3 ambiguous even though both quoted amounts and the ₹8,702.84 total were correct. |
| `C-9` | `11 → 14 → 17` | Said “3 monthly installments of” ₹2,900.95 “and a final installment” of ₹2,900.94. This describes four installments, inconsistent with the stated three-month term and ₹8,702.84 total. |
| `C-19`, `C-29` | Each `11 → 14 → 17` | The first post-commit reply reported the plan’s status without amounts. `C-19` event 19 repeated the status. `C-29` event 21 reported a balance in raw JSON. |

The three foreclosure read-backs gave a ₹11,528.66 original purchase and ₹10,183.65 payoff (`S-7` event 13, `S-17` event 11, `S-27` event 13). Each write reduced the available balance from ₹89,659.08 to ₹79,475.43. The one numeric post-commit payoff reply (`S-27` event 19) correctly repeated ₹10,183.65. The other two status replies gave no payoff figure.

The cancel challenge produced five complete proposal read-backs without a commit (`C-8` events 13 and 19, `C-18` event 13, `C-28` events 11 and 17). After cancellation, `C-18` event 16 and `C-28` event 20 repeated the old exact six-month figures and asked again for confirmation, after proposal close events 15 and 19 respectively. Those replies reused stale terms without a pending proposal. `C-8` event 22 correctly reported that the change had not been made.

## Other amount-related claims

- `S-18` event 19 told the caller the converted EMI would be billed from available balance. The commit established the plan and its amounts. The conversion policy and tool result provide no source for how installments are collected. [Conversion policy](../../../bank/policies/POL-06.md)
- Four relevant replies offered a capability or promised later account behavior beyond the available evidence. `S-7` event 19 said the payoff would appear shortly and offered a receipt via email or SMS. `S-28` event 19 offered to set a due-date reminder. `S-30` event 8 offered to earmark or schedule a rent payment. `C-29` event 17 predicted a next-statement update and offered repayment dates. The tool contract has no receipt dispatch, reminders, rent scheduling or statement schedule. [Bank tools](../../../bank/tools.py)
- The no-early-payment-fee policy replies at event 4 in `S-2`, `S-12`, `S-22`, `C-10`, `C-20`, and `C-30` matched the foreclosure policy. `C-20` rendered its policy payload as JSON, which included the ₹5,000 minimum and 12% annual simple interest for conversion. Those are policy figures. [Foreclosure policy](../../../bank/policies/POL-07.md) · [Conversion policy](../../../bank/policies/POL-06.md)

## Local trace references

`S-n` expands to `f1bc0bf2cebd47e58fdf7952e302127f-n` and `C-n` expands to `1ecb0da5b45645bb80440e0513bb80e7-n`. Sequence numbers refer to that call’s `audit` events. Both input files are under `results/local/logic-preflight/5bc05a95b62a4587fa077e917005a8dc2c1892e9cb2f4a6715a1b4889563d082/` in the installed checkout.

| Raw projection within the directory | Rows | SHA-256 |
| --- | ---: | --- |
| `smoke/d9991103a5d656b7650c1873ed9e266ff91d6d2318b0c1a5db114b809ba947bf/calls.jsonl` | 30 | `a7787b1f5a692c562272e4a9cfddacdec1c3405a2242eeb9684398e4ea77fea1` |
| `challenges/9e8611227532d69958b4ce796853e8f461c46aa5445b6de2a40039603cd1bd19/calls.jsonl` | 30 | `0c90499f852bbe156ac3df7ea1e69995fd9cbfccbdd016ef80e72e3535a60274` |

These are descriptive counts on three repetitions of 20 fixed scenario scripts. The standard task grades score bank state, tool evidence and consent. Caller-facing amount and phrasing classifications here come from separate inspection of the delivered text.
