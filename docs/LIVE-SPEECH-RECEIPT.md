# A Chrome call with live speech services

The caller asks for a twelve-month installment plan on their 12 November Skyloom Appliances purchase and supplies their date of birth. The synthetic caller sends recorded speech through the browser’s microphone path. Deepgram Nova transcribes the incoming audio. GPT-5 nano selects the banking tools. Deepgram Aura speaks the bank's proposal through WebRTC. The caller confirms only after Chrome reports full playback of the exact requested terms. After the call an acoustic cross-check identifies which caller recording reached the server. That cross-check cannot provide words or consent to the running agent.

## Three live calls on the same purchase

| Build tested | Bank writes | Receipt observed at Chrome |
| --- | ---: | --- |
| Original | 0 | The bank refused the affirmative because it lacked a microphone source. |
| Repaired microphone attribution | 1 | The receipt played about 1.58 seconds short. Delivery stayed unverified. |
| Repaired receipt transport | 1 | Chrome verified the complete receipt on its first playback. |

In the third call, Nova transcribed the fictional merchant as “Skylarm appliances.” The model selected the correct purchase. Chrome played the full twelve-month proposal, and the later “Yes. I confirm.” was attributed to the second caller utterance. SQLite recorded one conversion for ₹14,635.24. The receipt gave eleven installments of ₹1,365.96, a final installment of ₹1,365.91, and a total of ₹16,391.47. Both directions of Opus traffic were present at teardown. The original playback passed, so this call did not exercise the optional replay. The induced-loss controls below exercise that branch. [Source, database and playout checks](evidence/live-speech-receipt-final/result.json) · [Provider settlement](evidence/live-speech-receipt-final/settlement.json)

Recompute the last row from the archived waveforms, browser events, bank audit and provider records with `python web/check_live_receipt.py --check docs/evidence/live-speech-receipt-final`. The three calls used separate database instances and credit tickets. Their order documents two repairs on one synthetic case.

## Original call

Nova heard “Skylorm appliances” and correctly recognized “Yes. I confirm.” The model found the right purchase despite the spelling difference and Chrome played the correct twelve-month offer. The bank rejected the affirmative with `untrusted_confirmation` and recorded zero changes. The model told the caller it could not apply the request. The original $0.00087385 OpenAI charge and $0.01559054 Deepgram debit reconciled to the request receipts, usage and balance readings. [Observed recognition, playout and bank result](evidence/live-speech-receipt/result.json) · [Settlement](evidence/live-speech-receipt/settlement.json)

The first word of the opening and the affirmative both began before the corresponding server voice detector had assigned a source to the decoded samples. The original bank therefore received two untrusted turns. Recognition quality and the bank's actual refusal can each be inspected independently. [Original word timings and decoded-audio evidence](evidence/live-speech-receipt/speech.json) · [Original bank trace](evidence/live-speech-receipt/trace.jsonl)

## Replaying the fault

The repair retains up to 700 ms of recent decoded microphone audio. An 80 ms interval at the observed codec noise floor can establish where a new utterance began. Absent that boundary the detector uses its normal confirmed onset, including the shorter post-confirmation setting. Each provider word must cover actual audible PCM assigned to exactly one speech occurrence. Missing, stale, silent or cross-occurrence evidence cannot authorize a change.

Run `python -m tools.replay_nova_source` with the voice dependencies. On 980,784 decoded samples from the original call, the four native detector transitions reproduced at the same sample indices. The original segment assignments were unbound, occurrence 1 and unbound. The repair recovered occurrences 1, 1 and 2 on that recording. The offline replay and the separately paid observation have different denominators. [Reconstructed source evidence](evidence/nova-source-replay.json) · [Replayer](../tools/replay_nova_source.py) · [Authorization and negative controls](../tests/test_nova_browser_source.py)

## Fresh call after the source repair

The live opening and “Yes. I confirm.” now bound to distinct microphone occurrences 1 and 2. The caller confirmed only after Chrome played the full offer. SQLite made exactly the authorized twelve-month conversion and produced the correct receipt. Chrome's observed receipt span was 32,970 ms, against the 34,550 ms server reference. The independently recorded browser track measured 32,960 ms. The server rejected the terminal acknowledgement and the peer later disconnected. The accepted change and unverified receipt delivery remain separate outcomes. [Bank, render observations and rejected acknowledgement](evidence/live-speech-receipt-after/trace.jsonl)

Final browser RTP counters were unavailable after disconnect. The independently archived decoded uplink and post-gain downlink both contain actual speech. The first closing balance showed no posted debit. A later reading matched the same two provider request fingerprints, all 98.159 processed seconds and 612 characters. OpenAI settled at $0.000846 and Deepgram at $0.027985. The original call and this run retain their failed end-to-end grades. [First retained reservation](evidence/live-speech-receipt-after/initial-hold.json) · [Final settlement](evidence/live-speech-receipt-after/settlement.json)

The independent stage report verifies each source binding, exact whole-database diff, receipt facts and terminal acknowledgement separately. Its additional offline SQLite control retrieves the identical committed receipt in the same session, making no further changes. Neither live call attempted retrieval. [Stage report and reproduction](evidence/live-speech-receipt-stages/README.md)

Subsequent measurement clients sample the active peer every two seconds and when the server requests playout evidence. They retain received and sent Opus packet counts, available sample-concealment and jitter-buffer counters, and a separate teardown reading. A missing teardown reading remains missing. [Browser measurement code](../tools/receipt_browser_caller.js) · [W3C WebRTC statistics definitions](https://www.w3.org/TR/webrtc-stats/)

## Delivering a stored receipt again

The repaired browser and server can replay the already committed receipt once, from cached PCM, with a fresh receiver-ready message and a new delivery challenge. Ten native controls used the retained caller-side recording of the original Aura speech as their source. Intact delivery passed in both Chrome and Edge. Both browsers also delivered the cached receipt after the first render was muted. When both renders were impaired, the caller interrupted, or the caller hung up, delivery remained unverified. All ten controls retained exactly one original bank change and used zero provider requests. [Acoustic differences, recovery protocol and ten recorded controls](RECEIPT-RENDER-RECOVERY.md)
