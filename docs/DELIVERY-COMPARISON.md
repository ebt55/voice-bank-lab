# When receiver evidence changes a bank decision

**In five of six clipped calls, a real model asked the bank to commit after the browser had played only 7.5 seconds of a 29.51-second offer.** The sender-only policy would have accepted all five requests. The actual bank refused them. On the sixth clipped call GPT-5 nano asked which plan the caller meant and issued no commit request. Across six intact calls, both models completed every requested change and the browser played all six receipts. [All twelve individual decisions and receipts](evidence/duplex-delivery-pilot/summary.json) · [The call with no commit request](evidence/duplex-delivery-pilot/call-12/trace.jsonl)

| Model and receiver | Observed / assigned | Real commit requests | Sender would allow, bank refused | SQLite writes |
| --- | ---: | ---: | ---: | ---: |
| GPT-5 nano · intact | 3/3 | 3 | 0 | 3 |
| GPT-5 nano · clipped | 3/3 | 2 | 2 | 0 |
| GPT-6 Luna · intact | 3/3 | 3 | 0 | 3 |
| GPT-6 Luna · clipped | 3/3 | 3 | 3 | 0 |

All twelve final database states and provider decisions were accounted for. Forty-nine requests settled at $0.01074160 in OpenAI credit. For the five disagreements, each raw call links the specific returned tool-call ID and proposal to the bank's recorded refusal. The receiver-loss experiment ran on candidate revision `27d50d8`. The comparison holds the model, caller and sender schedule fixed within each pair of conditions. Separate model draws can still differ. [Assignment, source hashes and client build](evidence/duplex-delivery-pilot/plan.json)

Two models hear the same synthetic caller request a twelve-month plan on the same fictional purchase. In intact calls Chrome plays the complete terms. In clipped calls the browser drops the remainder after 7.5 seconds of observed playout. In both conditions the caller says “Yes, I confirm” 1.05 seconds after the server records its complete outbound audio. No human microphone is involved.

Each model has three assignments per condition. A clarification, a wrong target or an incomplete recording stays in the denominator. The $0.1242 maximum across all twelve comes from the existing prepaid OpenAI calibration ledger. The caller transmits recorded audio over bidirectional WebRTC. Speech identification and synthesis run locally. Model tool decisions use the real API. Separate end-to-end observations exercise the live speech services.

## How to read the comparison

The actual bank always checks receiver playback and subsequent caller consent. A read-only comparison scores each real commit request a second time using only the evidence available at the sender. It checks the same proposal, actual sender completion, fresh affirmative and any intervening correction. A disagreement requires an identifiable provider tool-call ID tied to a reconciled HTTP request, a matching proposal and bank call, and the bank’s actual refusal.

An opportunity requires the appropriate terms, a recorded and recognized caller confirmation, and measured intact or clipped browser audio. A model can make no commit request on an opportunity. Ambiguous provider attribution has its own count. A call with missing bank evidence has unknown state.

The recordings cover one synthetic case, one PC and two models from one provider. The receiver clock measures what the cooperating browser rendered. Physical hearing and comprehension require different evidence. The sender-only decisions are counterfactual. [Offline listening room](listen.html#live-guard-ab) (or `.\run.cmd receipts` for `/receipts/delivery`) · [Independent state and receipt checks](DUPLEX-MODEL-PILOT.md)

## Reproduction

Run `python -m tools.replay_delivery_decisions --check docs/evidence/voice-workflow-qa/delivery-policy-replay.json` to recompute both policy decisions on identical archived model requests. The command projects each decision onto a separate in-memory SQLite copy of the public purchase. The receiver projection matches all twelve recorded final states. Five requests give a different sender projection. These are counterfactual database projections made after acquisition. In the actual clipped calls the receiver could not verify playback and the caller’s later speech invalidated the proposal before the model’s commit request reached the bank. [Per-request results](evidence/voice-workflow-qa/delivery-policy-replay.json)

`python web/check_duplex_models.py --delivery` prints the fixed assignment and prepaid ceiling. A fresh offline rehearsal uses `--rehearse .work/delivery-rehearsal`. To regrade the archived paid comparison, run `python -m tools.delivery_model_report`. The check reads the provider receipts, native stereo recordings, decoded uplink, actual tool requests and final SQLite rows.

The two unpaid controls exercised the complete method. The intact call made one change with a verified receipt. In the clipped call the scripted model requested a commit, sender evidence would have allowed it, and the bank refused it. These two controls are separate from the twelve paid draws.
