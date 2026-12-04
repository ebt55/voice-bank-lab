# Transactional voice guardrails

The post-freeze adapter connects the project's Pipecat/WebRTC voice pipeline to its simulated bank. A live numerical audit transcribes the outgoing agent PCM. The browser separately acknowledges completed playout. The bank checks the proposal, the recorded audit and the caller's fresh affirmative before committing. The numerical checker covers selected amounts, dates, terms and identifiers. Merchant identity, action polarity and a human listener's understanding require different evidence.

## Consent and delivery

- The standard voice path uses `TxVoiceBank` with required audits. Missing, unfinished or unsuccessful audits invalidate the proposal. The live default audit deadline is 8 seconds.
- The text evaluator compares the bank's read-back with delivered text. Its fake-voice evaluator supplies the fixture transcript. Those checks exercise wiring and text matching. The tone-only demo has no independent acoustic audit. The lower-level `require_readback_audit=False` setting explicitly disables the bank's audit requirement.
- With VAD and the withdrawal window enabled, the voice pipeline waits 1.0 seconds plus 0.3 seconds of onset allowance after an affirmative. A later transcript can withdraw consent even without a VAD onset. A duplicate of the same affirmative on the same source is ignored. A new onset, a question, or a separate polite closing can interrupt the hold. The text bank evaluates events in order and has no timer.
- At the bank API, a caller can authorize a bank action with a fresh affirmative after the read-back. A specialist request needs an explicit request or a fresh acceptance of a completed offer. A question such as “Go ahead?” and a polite closing such as “Sure, thanks” supply neither kind of acceptance. In voice calls the question rule uses the punctuation in the recognizer’s final transcript. Code and identity lock explanations come from bank decisions.
- On a fallback line, a caller can introduce themselves with “My name is Priya” or answer a personal name question with “This is Priya.” After a full name is on record, a one-word introduction or an assurance such as “Yeah, I'm sure” preserves its original source turn. A new full name replaces it, and an explicit withdrawal clears it.

The package imports this repository's bank, agent, grading and transport components. The historical Chrome and text cohorts used the earlier v2.2 implementation. This hardening has separate offline controls. The caller-source and numeric-audit limits apply to the evidence each mode actually records.

## Speaking rupee amounts

The v2.2 renderer sends `INR 1756.23`, `₹1,756.23` and `Rs. 1,756.23` to the speech service as “1,756 rupees and 23 paise.” It uses “1 rupee and 1 paisa” for `₹1.01` and “500 rupees” for `₹500.00`. The same formatter serves ordinary replies, bank-authored offers, repeated offers and receipts in the WebRTC and direct-PCM paths. The bank and text evaluator use the original terms. The local Windows speech adapter also receives the formatted text. [Provider-frame tests](../tests/test_currency_speech.py)

An explicit currency disagreement in the primary acoustic transcript blocks the offer. The second recognizer can resolve unclear recognition. In a CPU replay of the released Chrome slot 14 excerpt, the gate verified the total and interest in rupees. On the clipped logging-only offer it heard $14,635 against five expected rupee amounts and refused the read-back. That original call opened one plan. The replay exercises the numeric gate on the recorded agent channel. [Transcripts, original outcomes and PCM hashes](../docs/evidence/readback-number-fidelity/currency-replay.json)

## Modules

- `adapters/bank_v2.py` connects the model, caller evidence and bank tools. `bank_guard.py` enforces the proposal audit.
- `consent.py` classifies replies and manages the withdrawal interval. `identity_grounding.py` binds fallback identity details and supports multi-turn birth-date clarification.
- `normalizer.py` renders currency and identifiers for speech. `readback_gate.py` compares selected numeric commitments against local CPU recognition.
- `pipecat_pipeline.py`, `webrtc_session.py`, `vad.py` and `playout_ack.py` implement streaming, source binding and playout checks. The receiver-side interruption mechanism is shared across versions. This adapter records its measurements.
- `config.py` contains runtime defaults. `__init__.py` exposes the public API.

## Text-only example

```python
from tx_voice import ConsentPolicy, MonotonicOccurrenceGuard, ReadbackNumberGate, format_for_tts

expected = "Convert INR 16391.47 including INR 1756.23 interest into a 12-month EMI?"
tts_input = format_for_tts(expected)
gate = ReadbackNumberGate()
audit = gate.verify_transcript(expected, tts_input)
if not audit.verified:
    raise ValueError(f"Blocked commit: {audit.reason} missing={audit.missing}")

policy = ConsentPolicy()
fresh = MonotonicOccurrenceGuard()
fresh.register_occurrence(1)
fresh.mark_readback_delivered()
fresh.register_occurrence(2)
if policy.classify("Yes, I confirm.", trusted=True, spoken=True) == "affirmative":
    assert fresh.validate_affirmative(2, has_delivered_proposal=True)
```

## Verification & Live Demo

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_tx_voice tests.test_v21_safety -v
.\run.cmd demo-v2 --room-noise-check
.\run.cmd demo-v2 --dry-run
.\run.cmd demo-v2
```
