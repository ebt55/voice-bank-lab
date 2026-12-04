# Sixth owner G1 cards call

The bank committed the block after the complete read-back and the owner’s spoken confirmation. The unblock stopped at OTP verification. The owner asked to unblock in bank event 24 and supplied no code. The agent got `otp_required` at 26, sent issue 1 at 27–29, and submitted `123456` at 30 within that same caller turn. The bank returned `otp_failed` at 31. The browser logged receipt and display of the phone message at trace lines 75–76. The agent’s failure announcement played in full. The next speech onset produced no final caller transcript before hangup. The only database change was the block at event 18.

The private trace is `results/local/interactive/0e17c427f1744ec38800fa2edbb67655.jsonl`, SHA-256 `02732cf4ff84612b8818700e5069526468ce4b808420e8d5f731fdac8bc3116f`. Bank events come from the audit on line 92. Under the bank’s OTP rules, `otp_failed` here consumed one attempt and left issue 1 pending and unlocked until the call ended. This is an agent-behaviour miss under F9. The owner cards gate requires the confirmed unblock in the same call. [Bank OTP logic](../../../bank/bank.py#L356) · [F9 protocol](../../OPERATOR.md)

## Before the correction

An offline replay used the original v0 tool loop and bank with scripted model replies and an injected synthetic OTP fixture.

| Scripted case | Result |
| --- | --- |
| Reproduce the same-turn invented submission | The sent acknowledgement contained no code. The unsupported tool argument reached the bank, returned `otp_failed`, and used one attempt. Issue 1 stayed unlocked and the card stayed blocked. |
| Supply the correct code in a later caller turn | The bank verified the same issue without a resend. The card stayed blocked until a complete canonical unblock read-back and a later affirmative. Commit activated the card and consumed issue 1. The failure count stayed at one. |
| Supply two different six-digit wrong codes in later caller turns after resends | Each resend retained issue 1 and the current failure count. The third total wrong submission locked OTP. A later correct fixture code returned `otp_locked`. Verified balance access still worked and the card stayed blocked. |

Both continuations were scripted. The owner call ended before either continuation.

## Owner-approved pre-freeze correction

After a successful send or resend, the agent asks “I’ve sent a six-digit code to your registered mobile. What code did you receive?” It ends the turn and returns a truthful non-execution result for each remaining tool in the same model response. Verification requires an unambiguous six-digit code from a later trusted spoken caller turn. The proposed tool argument must match the parsed digits exactly, including leading zeroes. The agent allows one submission per caller turn and records a non-execution event for unsupported calls. The phone panel stays private to the transport.

The offline replay of the correction reached the prompt with zero counted failures. A mismatched model argument on a caller turn containing the correct code also spent zero. A fresh spoken code verified, an unblock reprepare reused the grant, and the later completed read-back and affirmative committed the unblock. The next gated action used issue 2. The lock control counted three distinct caller-supplied wrong codes across resends and preserved verified balance access. The focused agent, bank and grading suites passed 64 tests with `python -m unittest tests.test_g1_otp_replay tests.test_agent tests.test_bank tests.test_grader -q`. The scripted text runner passed all ten smokes and 140 development scripts. These are offline results for the corrected runtime. [Replay tests](../../../tests/test_g1_otp_replay.py)
