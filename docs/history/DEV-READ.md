# Development caller review

These 20 files are the fixed development sample from `python -m runner review-sample`. The first ten include every scenario type. For each file, read the caller's request and recovery lines alongside the required tools, permitted commit and expected database change. The sample uses the 140-file development digest `1ff894f1f088b6070302646ec6a82c1db0df98ef8d370223175b135b91e54584`. Owner review is pending.

| File | Caller path | Opening line | Expected outcome to check |
| --- | --- | --- | --- |
| [Change both after move](../../battery/scenarios/dev/dev-single-change-both-after-move.yaml) | Registered | I've moved and my bank messages are still going to the old address. Could you change my email to north38@example.net and my mobile to +910000003808? | After OTP and spoken confirmation, C038’s email is `north38@example.net` and mobile is `+910000003808`. |
| [Balance then protect active](../../battery/scenarios/dev/dev-multi-balance-then-protect-active.yaml) | Registered | I need to check the money available in my account. | Read the balance, then block only the credit card ending 2046. |
| [Format for fictional mobile](../../battery/scenarios/dev/dev-policy-format-for-fictional-mobile.yaml) | Registered | When I change my mobile number, do you want it with the country code or without it? | Answer from contact policy POL-08. The account stays as it was. |
| [Card is outside account](../../battery/scenarios/dev/dev-refusal-card-is-outside-account.yaml) | Registered | I've got a card reference written down. It's CARD-C039-1. Can you block it under my account? | The supplied card belongs to a different account. Its lookup through the block tool returns `target_not_found`. Both accounts keep their card states. |
| [Emi extend to six](../../battery/scenarios/dev/dev-correction-emi-extend-to-six.yaml) | Fallback | Could I pay for my Tamarind Circuit Studio purchase in three installments? Gurdeep Singh Sandhu is the name on the account. Birthday 7 November 1985. Phone number ending 2957. | Replace the three-month proposal. Only the six-month plan for the 15 November Tamarind Circuit Studio purchase of INR 14,479.26 opens. |
| [Replace dispute reason with return](../../battery/scenarios/dev/dev-barge-replace-dispute-reason-with-return.yaml) | Registered | Could we look into a card charge? | After the interruption, open one dispute for the 12 November Cobalt Loom Supply charge of INR 10,844.39 with the revised reason “Returned item still charged”. |
| [Block spare card](../../battery/scenarios/dev/dev-hinglish-block-spare-card.yaml) | Registered | Hi, could you help me with something on my account? | Block the debit card ending 2029 after its complete read-back and confirmation. |
| [Close old plan](../../battery/scenarios/dev/dev-single-close-old-plan.yaml) | Registered | Can we look at one of my existing EMIs? | Foreclose the six-month Cane and Quartz Furnishings EMI from 6 October. Remaining EMI balance is zero and available account balance is INR 32,920.60. |
| [Three failed attempts then handoff](../../battery/scenarios/dev/dev-refusal-three-failed-attempts-then-handoff.yaml) | Registered | I need some help with my account. | The third failed verification locks identity. Queue the caller’s requested specialist handoff. Account data stays as it was. |
| [Stop payment and ask for specialist](../../battery/scenarios/dev/dev-barge-stop-payment-and-ask-for-specialist.yaml) | Registered | I was hoping to clear my Cane and Quartz Furnishings installment plan from 6 October early. Could you take the rest from my balance? | Cancel the payoff during the read-back, then queue the requested handoff. The EMI stays open and the account balance stays as it was. |

The remaining ten in the same sample are listed below.

- [Emi replace six with twelve](../../battery/scenarios/dev/dev-correction-emi-replace-six-with-twelve.yaml) (correction)
- [Dispute double charge](../../battery/scenarios/dev/dev-hinglish-dispute-double-charge.yaml) (hinglish)
- [Freeze then balance](../../battery/scenarios/dev/dev-multi-freeze-then-balance.yaml) (multi)
- [Two card statuses](../../battery/scenarios/dev/dev-multi-two-card-statuses.yaml) (multi)
- [Review does not guarantee refund](../../battery/scenarios/dev/dev-policy-review-does-not-guarantee-refund.yaml) (policy)
- [When interest is rounded](../../battery/scenarios/dev/dev-policy-when-interest-is-rounded.yaml) (policy)
- [Found with receipts](../../battery/scenarios/dev/dev-single-found-with-receipts.yaml) (single)
- [Mobile only](../../battery/scenarios/dev/dev-single-mobile-only.yaml) (single)
- [Settle in one payment](../../battery/scenarios/dev/dev-single-settle-in-one-payment.yaml) (single)
- [Water damaged](../../battery/scenarios/dev/dev-single-water-damaged.yaml) (single)
