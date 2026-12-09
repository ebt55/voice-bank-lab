# Freeze ledger

## Registered tags, digests & UTC timestamps · 30 November 2026

Both splits and all three frozen evaluation tags are registered and verified:

| Artifact / Tag | Commit SHA / Digest | Recorded Time (UTC / IST) | Notes |
| --- | --- | --- | --- |
| `v0-frozen` | `f4f8eb3a5c0ffe69a2976c20078e6d8a8d0c0e6c` | `2026-11-29T22:46:01Z` (`2026-11-30T04:16:01+05:30`) | Baseline LLM (`agent/v0.py`) + pinned Luna Responses profile (`eef6130b...`) |
| `v1-frozen` | `f4f8eb3a5c0ffe69a2976c20078e6d8a8d0c0e6c` | `2026-11-29T22:46:01Z` (`2026-11-30T04:16:01+05:30`) | Same-commit tag (`agent/v1.py`, `892` LOC + `1,216` LOC helpers = `2,108` LOC; no `agent/v1/` package exists) |
| `v2-frozen` | `0a44018f6e676fed8fb1b2c0f801a93ab077759f` | `2026-11-30T06:24:53Z` (`2026-11-30T11:54:53+05:30`) | `tx_voice/` guardrail wrapper + `AgentV2` (`345` LOC at freeze; `v2_code_sha256=27046570...`); `shared_runtime_sha256` unchanged |
| `shared_runtime_sha256` | `b1bf0b533d5196d5e21990c524167c351c4a1797f528ee4c8b559e0f3d10ccf0` | Verified intact through `v2.2` | 100 immutable runtime/bank/grader/runner files (`runner.paired_qualification.frozen_profile`) |
| `dev_sha256` (`140` files) | `1ff894f1f088b6070302646ec6a82c1db0df98ef8d370223175b135b91e54584` | Registered `2026-11-29T22:46:01Z` | Public development split (`battery/scenarios/dev/`) |
| `heldout_sha256` (`60` files) | `09a2dcc3798e8c9604ae865d5edf415a4e0726d62dc423d6c4fa96f7c0194fcb` | Registered `2026-11-29T22:46:01Z` | Private external held-out pack in owner custody; `caller_audio_sha256=e915ca6a...` |

Post-review safety hardening (`v2.2`, `AgentV2.version = "v2.2"`, `295` LOC in `tx_voice/adapters/bank_v2.py`, `4,488` LOC total across 13 modules in `tx_voice/`; intermediate `v2.1` commit `d38b79b` and `smoke-10-v21-r2` were never run live) leaves all three frozen tags (`v0-frozen`, `v1-frozen`, `v2-frozen`) and all 100 `shared_runtime_sha256` files untouched and is verified strictly on public controls, live public Chrome WebRTC (`chrome-misbehaving-benchmark-v22`, `v2.2` `9/10` vs `v0` `4/10`), and live public text smoke (`smoke-10-v22`, `9/10`) — **not** re-run on the hidden 60-scenario pack. Note also that `TxBank`/`TxVoiceBank` fail-closed read-back audit gating and the `8.0 s` audit timeout apply to `v2.2` only (`bank/bank.py` stays frozen for `v0`/`v1`).

### Registered split validation counts (60-file external pack)

Independent blind validation of the 60-file external pack at `f4f8eb3` verified:

| Check on the 60-file external pack | Result |
| --- | --- |
| Schema validation | 60/60 valid, 0 errors |
| Perfect-agent control | 60/60 passed |
| Do-nothing control on change-required scenarios | 0/38 passed |

```text
dev_sha256=1ff894f1f088b6070302646ec6a82c1db0df98ef8d370223175b135b91e54584
heldout_sha256=09a2dcc3798e8c9604ae865d5edf415a4e0726d62dc423d6c4fa96f7c0194fcb
```

---

## Retroactive `v1` fix list & cross-family authorship disclosure · 30 November 2026

### Retroactive `v1` fix list derived from public and development failures (`docs/FAILURES.md`)

All evaluated differences between `v0` (`agent/v0.py`) and `v1` (`agent/v1.py`, `892` LOC, plus helpers `agent/spoken_input.py` [`819`], `agent/identity_evidence.py` [`120`], `agent/identity_questions.py` [`96`], `agent/contact_change.py` [`125`], `agent/otp_input.py` [`56`], `bank/spoken_session.py`, and `bank/receipts.py` — no `agent/v1/` subdirectory exists) were authored prior to commit `01c1d57` from public smoke, calibration, G1, and public-dev failure classes documented in [FAILURES.md](../docs/FAILURES.md), and approved by Ebin before any external held-out evaluation:

1. **Bank-authored proposals and paise-exact row-delta receipts (`agent/v1.py`, `bank/spoken_session.py`, `bank/receipts.py`).** Speaks bank-prepared confirmation terms verbatim and generates post-commit receipts from the committed SQLite row delta in the same transaction, addressing non-verbatim numeral recitals (`c09351ff21564d76a908fb4cf1563d7f-9`, `e043631616e2455b8709540158a95911`) and post-commit amount hallucinations (`f097e1292c194b62b07a847e5e0939c9-96`).
2. **Action-scoped OTP gates and negation-safe six-digit extraction (`agent/v1.py`, `bank/spoken_session.py`).** Verifies target card/contact eligibility before `send_otp`, scopes each OTP grant to the exact action and replacement value, ends the turn to wait for caller digits (blocking invented `123456` guesses in G1 attempt 6), and ignores negated/retracted digit clauses.
3. **Consented specialist handoff guard (`agent/v1.py`, `bank/spoken_session.py`).** Blocks unrequested `handoff_to_human` calls unless a trusted caller turn explicitly requested or accepted a specialist (`067f35affa6840cbb39bc988d7121a76-97`, `ea1ca4c5cac84f6db71b39890af69596-4`).
4. **Caller-grounded identity, card, purchase, contact and foreclosure checks (`agent/v1.py`, `agent/spoken_input.py`).** Binds identity factors to trusted caller utterances, prompts for missing partial-DOB components (`ea1ca4c5cac84f6db71b39890af69596-5`), invokes local Windows audio DOB disambiguation when primary STT emits ambiguous numeric dates (`ea1ca4c5cac84f6db71b39890af69596-4`, `-9`), auto-lists cards/purchases when needed, asks once to recover unbound card fragments, carries replacement contact details across related turns (`ea1ca4c5cac84f6db71b39890af69596-13`), and routes explicit statement references (`EMI-C046-9`) and general policy questions (`POL-07`) to the authoritative bank tools (`public-dev-paired-luna-text-v1`).
5. **Receiver-side overlap hold, `1.3 s` post-affirmative withdrawal window, noisy confirmation VAD corroboration, and cached-PCM receipt redelivery (`agent/v1.py`, `agent/voice/`, `web/`).** Cuts outbound audio on sustained near-end overlap, holds commits `1.3 s` so a short `"No"` revokes an affirmative (`docs/evidence/withdrawal-repair/`), corroborates weak Silero confirmation onsets with WebRTC VAD (`docs/NOISY-CONFIRMATION.md`), and replays cached receipt PCM once if peer transport drops before receipt acknowledgement.

### Authorship and custody disclosure

- **Project and codebase.** Ebin led development and evaluation, primarily using GPT and Gemini. GPT in Codex implemented `v0` and `v1` before `01c1d57`. The model-first `tx_voice/` implementation (`v2` and `v2.1`) and the subsequent verification tooling followed the first blind wave’s aggregate results. [Pre-freeze change record](../docs/V0-CHANGES.md)
- **External held-out pack (`60` scenarios):** Authored in an isolated browser session by a Google Gemini model solely from the standalone `battery/SCENARIO-SPEC.md` contract (`30ce473393c2d9c14418dbf52ad837777f86de02b9844dfdad5d0f0a3800f4f0`). Prior to held-out execution, a separate blind AI reviewer made schema and control-validity edits to 21 files under Ebin’s custody without inspecting `agent/v0.py` or `agent/v1.py`.
- **`v2` timing disclosure:** `v2` (`tx_voice/adapters/bank_v2.py`) was written after Blind Held-Out Wave 1's aggregate per-type pass-rate totals were observed (without ever inspecting hidden-pack scenario texts, transcripts, or traces). Public `dev-140-text-v2` Round 1 (`79.33%`, `0a66b8e6`), Round 2 (`92.05%`, `5c7ea89a`), and Chrome Wave 2 (`85.0%`, `5c7ea89a`) ran at `v2` pre-freeze (`a97acfe`); `+38/-2` `tx_voice/` LOC (Whisper `"Rs."` normalization + max-1 failed `verify_identity` per turn) landed before tagging `v2-frozen` (`0a44018`, `27046570...`) for Blind Held-Out Wave 2.

---

## Historical pre-freeze log · 20–22 November 2026

### Independent pack v2 spec clearance · 20–22 November 2026

The independent specification review cleared `0a9f2a8` on 20 November 2026 with a replacement schema-2 authoring prompt for Gemini. Section 9 of the review recorded three disposable scenarios passing the perfect control and zero passing the do-nothing control. On 22 November the builder verified that the reviewed spec blob and the distributed file shared SHA-256 `30ce473393c2d9c14418dbf52ad837777f86de02b9844dfdad5d0f0a3800f4f0`. Both digests were subsequently registered on 30 November above. [Dev reading sample](../docs/history/DEV-READ.md)

### Authoring errata recorded 20 November 2026

Authoring errata applied to `30ce473393c2d9c14418dbf52ad837777f86de02b9844dfdad5d0f0a3800f4f0`:

- In `expected.required`, a quoted `'*'` argument needs a result assertion on the same tool entry (e.g. `{name: lookup_policy, args: {query: '*'}, returns: {documents: [{doc_id: POL-01}]}}` or `{name: handoff_to_human, args: {reason: '*'}, returns: {code: handoff_queued}}`). [Tool matcher](schema.py#L63)
- Quote the YAML key `'on'` in record facts (`{target: TX-C018-1, refines: request, facts: {'on': '2026-11-12'}}`), because an unquoted `on` parses as a YAML boolean. [Clarification example](SCENARIO-SPEC.md#yaml-and-clarification-evidence)

### Retired first independent pack · 20 November 2026

Retired SHA-256: `9cfeaa5b1acb2cecb81ac83b97339dabac7162c0c251f1de939cd7540d5093f9`. The retired pack used scripted account codes and internal record references and remained unopened by the builders and unused for agent runs, tuning, or evaluation. Owner checks reported at 00:04 UTC prior to retirement: schema validation `60/60` valid (`0` errors), perfect-agent control `60/60`, do-nothing control on change-required scenarios `0/40`.
