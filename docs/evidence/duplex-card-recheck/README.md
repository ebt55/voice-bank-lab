# Retired-card lookup recheck

The public caller described the retired credit card ending in 9010 and provided a birthday. After the refusal the caller explicitly asked for a specialist. In the first model pilot this scenario missed the required card lookup. Its original grade and the cohort’s 9/10 score remain available. [Original ten observations](../spoken-receipts/model-smokes/calls.jsonl)

For natural card requests the candidate checks the caller’s actual words against the verified account’s card list. If the model attempts the operation before looking up the cards, the runtime obtains that list. Conflicting or missing distinguishing details lead to a question. A statement reference or full card number volunteered by the caller can still take the direct path. Replaying the earlier model tool choices now produces a runtime list lookup, an ineligible-card refusal, no OTP, and no account change. [Paired behavioral tests](../../../tests/test_grounded_cards.py)

One independent new real-model draw passed. The model itself requested `list_cards` between verification and the attempted unblock. The bank returned the retired-card refusal. The runtime queued the specialist after the caller asked. Three OpenAI requests settled at $0.00050340. This single draw validates the observed path. The controlled replay exercises the repair when the model omits the lookup. [Recheck trace](calls.jsonl) · [Assigned input and source](plan.json)

Run `python -m tools.inspect_transaction docs/evidence/duplex-card-recheck/calls.jsonl` for the offline stage audit. The original one-slot prepaid driver is resumable using the same installed ledger.
