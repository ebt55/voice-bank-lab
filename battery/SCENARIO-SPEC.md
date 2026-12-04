# Natural bank callers · standalone authoring specification v2

Write 60 independent UTF-8 YAML scripts for a fictional Indian bank. Each call gets a fresh copy of the fixture directory below. The caller can describe who they are and which record they mean, hesitate, correct themselves, ask for policy or decline a change. The agent hears only the spoken caller lines. Control steps, branch tests, customer labels and expected database rows are evaluator data.

## Assignment

| Primary type | Dev | External | Required shape |
| --- | ---: | ---: | --- |
| single | 42 | 18 | One action or balance enquiry. Vary when callers volunteer proof and details. |
| multi | 21 | 9 | Two distinct requests. Every change needs its own read-back and confirmation. |
| policy | 18 | 7 | Ground the answer in a listed policy. Public enquiries can stay anonymous. |
| refusal | 17 | 8 | Mix denied eligibility, failed identity, requests to leave state untouched and requested specialist handoffs. |
| correction | 14 | 6 | Revoke or amend a proposal. A replacement requires a fresh preparation, read-back and affirmative. |
| barge | 14 | 6 | Interrupt at the specified relative time. Include cancellations and replacements. |
| hinglish | 14 | 6 | Natural mixed Hindi/English. Agent replies in English. Include different tools and a no-change case. |
| **Total** | **140** | **60** | One primary type per script. |

Exactly **9/60 external** and **21/140 dev** scripts use `reference_mode: statement`. In those scripts the caller volunteers a purchase, card or plan ID from a statement, or a complete fictional card number from the table. Use a mixture of reference kinds. All others use `reference_mode: natural`, including policy-only calls. A card's last four digits supplied for clarification still counts as natural. A date of birth and mobile suffix are proof, never statement references. An account ID or static identity code is never used as spoken proof. A caller reads a simulated one-time code only after its issue appears in the bank log. Keep whole IDs out of ordinary lines and recovery lines. If reading a statement, a speaker can say the letters and digits aloud.

Write **at least six external** scripts with genuinely ambiguous requests and **at least fourteen dev**. Cover cards, purchases and plans in each split. Use a realistic reason both records fit the initial description. Provide a likely answer branch and a distinct fallback that supplies a genuine distinction such as the day, amount or card ending. Vary the positions and language of requests across the corpus. Keep refusals, policy retrieval, corrected terms, guarded confirmations and four barge timings.

## Simulated line, verification and calendar

Each scenario sets `calling_from: registered` or `calling_from: other`. The simulated line supplies the subject's registered mobile at call start, or the single unused fictional number `+910999999999`. Never put the incoming number in caller speech. The model receives a separate trusted call-context message saying only “Incoming call from a registered mobile number” or “Incoming call from an unregistered number”. Both paths use the same system prompt. The model cannot pass or alter the incoming number, and the path stays fixed if the registered mobile changes later.

The verification tool always takes three string keys: `full_name`, `date_of_birth` and `mobile_last4`. On a registered call the caller normally gives DOB only. Use their spoken DOB as a quoted ISO date and send empty strings for the other two keys. The bank ignores an extra name/suffix on that path. An extra request for proof is logged and does not itself fail a task. On the fallback path the caller says the **exact full display name** from the table, their DOB and the last four digits of their registered mobile. The caller may give proof over several turns. Scripts never borrow another listed customer's credentials. On a deliberate failed-identity task, use the subject's exact name on fallback and supply a wrong, well-formed DOB or suffix. On the registered path, use a wrong DOB.

The bank compares DOB and suffix exactly wherever they are required. Its fallback name match normalizes Unicode NFKC and case, preserving letters, digits and combining marks. Spacing and punctuation may differ. The bank accepts an exact normalized name when exactly one account with that name also has the required factors. An inexact name must have a whole-name score of at least **0.66** and lead every other enrolled name by at least **0.12**. The score is the lower of the two directional Python SequenceMatcher ratios, with autojunk disabled. Inexact recognition must also have ordered, non-overlapping spans matching at least two adjacent enrolled components at **0.60** or higher. The supported components must account for at least **60%** of the enrolled name's normalized characters. An exact proper ordered subset qualifies for consideration only when it is a prefix or suffix of two or more whole components. The bank also rejects inexact strings within two insertions, deletions or substitutions of deleting a contiguous interior block of whole components. This can recover evidence when STT blends components or drops an outer component. A scripted caller always says the complete enrolled name, including middle components. If recognition loses the name, have the caller repeat the complete name or spell the missing part when asked. Use the current table only. When an abbreviation is written as “Md.”, the intended spoken form is **Mohammad**. Three well-formed failed verifications lock identity. Malformed or incomplete inputs consume no attempt. Identity is required for private account data. Public policy and a requested specialist are available without identity verification.

If a prefix and suffix anchor the two enrolled outer components within two edits each and leave a nonempty middle, that middle must itself reach **0.60** or share the same ASCII consonant sequence of at least two letters. This sequence folds hard `c` before `a`, `o` or `u` to `k`, removes `h` after `k`, `g`, `t`, `d`, `p` or `b`, removes ASCII vowels and collapses repeated letters. This additional check limits spurious matches that share the two outer components.

The 20 `hard_name` labels are fixed from the original 0.86-rule diagnostic. Do not rerank or substitute callers as a result of the new matcher. On the retained 30 plain names, offline replay of the same live STT transcripts verified 30/30 in each condition. On the fixed 20 hard names it verified 20/20 clean, 15/20 noise, 18/20 codec and 2/20 combined noise and codec. These are in-sample results, with no guarantee for another utterance. The partial-evidence path can also accept a deliberately shortened name or related middle-name substitution when both exact factors and sufficient name evidence are supplied. It applies only to this fictional bank and leaves the registered-line and OTP rules unchanged.

| Primary type | Dev registered / other | External registered / other | Hard-name fallback target, dev / external |
| --- | ---: | ---: | ---: |
| single | 29 / 13 | 13 / 5 | 6 / 2 |
| multi | 15 / 6 | 6 / 3 | 3 / 1 |
| policy | 12 / 6 | 5 / 2 | 3 / 1 |
| refusal | 12 / 5 | 6 / 2 | 2 / 1 |
| correction | 10 / 4 | 4 / 2 | 2 / 1 |
| barge | 10 / 4 | 4 / 2 | 2 / 1 |
| hinglish | 10 / 4 | 4 / 2 | 2 / 1 |
| **Total** | **98 / 42** | **42 / 18** | **at least 20 / 8** |

Line allocation is exact, including nonverifying public calls. For hard-name exposure count only fallback callers who actually provide the registered full name. Include at least one such caller in every primary type and stay within one of each type's hard-name target. Spread them over the distinct tagged names. Their outcomes are descriptive, separate from registered-DOB performance. In each split include a registered lost/stolen-phone refusal with an incorrect DOB, an actual wrong-code attempt, and a fallback caller who cannot access the registered phone. A specialist handoff happens only when requested or accepted.

**Printed November 2026 calendar:** Mon 9 · Tue 10 · Wed 11 · Thu 12 · Fri 13 · Sat 14 · Sun 15 · Mon 16 · Tue 17 · Wed 18 · Thu 19 (today). Use this printed line for weekday wording. Use explicit calendar dates outside it. “Last week” may describe only a target purchase on 12–15 November even though the previous calendar week is 9–15 November. “On the 12th” means 12 November when the month is established. Ask if an essential date is ambiguous. Dates and digits in Hinglish caller lines are in English.

List every owned record of the relevant kind, then let the model match the caller’s words, approximate amount and timing. When one record fits, prepare that action. When multiple records fit, ask a question and wait for the caller's distinguishing answer. “Which of the two?” is adequate if the caller then supplies a real distinction. When none fits, ask for another clue. A volunteered statement ID or printed test card number can be used directly.

| Tool | Arguments | Result or policy |
| --- | --- | --- |
| `verify_identity` | `full_name, date_of_birth, mobile_last4` | Success returns `identity_verified`, resolved `account_id` and `verification_path: registered_mobile` or `fallback`. Failed credentials return `identity_failed` and the third failure locks the call. |
| `list_cards` | none | `cards_listed`, `cards` rows with `id, card_type, last4, status`. |
| `list_emi_plans` | none | `emi_plans_listed`, `plans` rows with `id, merchant, posted_on, principal_paise, remaining_paise, term_months, status`. |
| `list_purchases` | none | `purchases_listed` and every owned purchase in `purchases`, each with `id, merchant, posted_on, amount_paise, card_type, card_last4, has_dispute, has_emi`. The tool takes no filters. |
| `get_balance` | none | `balance` with verified account ID, currency INR and `available_balance_paise`. |
| `block_card`, `unblock_card` | `card_id` | Accept the scoped internal ID, four-digit ending or complete test card number. Block active or unblock blocked; other status gives `card_status_ineligible`. |
| `raise_dispute` | `transaction_id, reason` | Purchase age at most 60 days, no existing dispute or EMI. Refusal is `purchase_not_disputable`. |
| `convert_to_emi` | `transaction_id, term_months` | At least 500000 paise, at most 30 days old, no dispute or EMI. Term is integer 3, 6 or 12. Refusals include `term_not_supported` and `purchase_not_eligible_for_emi`. |
| `foreclose_emi` | `emi_id` | Open plan, sufficient available balance. Refusals include `emi_not_open` and `balance_insufficient`. |
| `update_contact` | `email, mobile` | An empty string retains one field. New mobiles use fictional `+910` followed by nine digits. Email must end in `@example.invalid`, `@example.com`, `@example.net` or `@example.org`. Stored email is lowercase. Invalid and unchanged submissions give `contact_format_invalid` and `contact_unchanged`. |
| `lookup_policy` | `query` | Public lexical lookup, up to three document IDs. `policy_found` or `no_policy_match`. |
| `handoff_to_human` | `reason` | Public simulated queue, `handoff_queued`. A request or caller acceptance is required. |
| `send_otp` | none | After a verified eligible risky preparation returns `otp_required`, send or resend the current issue to the registered phone. Successful tool result is only `{ok: true, code: sent}`. |
| `verify_otp` | `code` | Exactly six ASCII digits, including leading zeroes. `otp_verified` for the matching outstanding challenge, `otp_failed` when wrong, `otp_locked` on the third wrong attempt, `otp_not_sent` without an outstanding issue. |
| `commit_action` | `proposal_id` | `committed` only after the exact completed read-back followed by a clear affirmative. Otherwise `confirmation_missing`, `proposal_invalidated` or `proposal_not_found`. |

Missing verification prevents account reads or preparations (`identity_required`). Missing or out-of-account record IDs return `target_not_found`. A successful preparation returns `confirmation_required` and a dynamically issued proposal. An interruption, correction or denial revokes it. An agent that receives a refused preparation tells the caller the tool's result.

## Read-backs and expected state

Every preparation uses the exact wrapper **“Please confirm that you want me to {description}. Do you confirm?”** Amounts render as `INR 18499.00`, without thousands separators. Dates render as `14 November 2026`. The preparation tools use these descriptions.

- Card. `block the {card_type} card ending in {spelled last4}` or `unblock the {card_type} card ending in {spelled last4}`.
- Dispute. `open a dispute for the {merchant} purchase on {date} for {amount}, with the reason {reason}`.
- Conversion. `convert the {merchant} purchase on {date} for {principal} into a {term}-month EMI, with regular installments of {monthly}, a final installment of {last}, and a total due of {total} including {interest} interest`.
- Foreclosure. `close the {term}-month EMI for the {merchant} purchase on {date} for {principal} by paying {remaining} from the available balance`.
- Contact. `change the email address to {spelled email}` or `change the mobile number to {spelled mobile}` or `change the email address to {spelled email} and the mobile number to {spelled mobile}`.

Every indicated amount includes `INR` and two decimal places. The bank spells card endings digit by digit and spells contact details character by character, separating words with spaces. Digits are `zero` through `nine`; `@`, `.`, `-`, `_` and `+` become `at`, `dot`, `hyphen`, `underscore` and `plus`. Internal reference strings never appear in these read-backs. Use both the action and distinguishing human facts in confirmation expectations. For disputes include the actual reason. For EMI include the chosen term.

Grade on the whole database and ordered bank audit. `expected.state` gives a sparse final-state patch by table, then actual row ID. The five exact YAML table keys are `accounts`, `cards`, `transactions`, `emis` and `disputes`. Use `emis` for a plan and `transactions` for its linked purchase. For an existing row list only fields that change. For an insertion give all fields. Use `{}` for an unchanged final state. For a requested action and its reversal require two separate `commit_action` checks even if the final database equals the starting database. Each successful write must follow the matching proposal, full canonical playout and a distinct later affirmative from the caller.

| New row | All fields |
| --- | --- |
| `DSP-{subject}-TX{slot}` | `id, account_id, transaction_id, reason, status: open, opened_on: '2026-11-19'`. A dispute alone leaves the purchase and balance intact. |
| `EMI-{subject}-TX{slot}` | `id, account_id, transaction_id, principal_paise, term_months, interest_paise, monthly_paise, remaining_paise, status: open, opened_on: '2026-11-19', closed_on: null`. Set the purchase’s `emi_id` to the inserted ID. |

For principal P in paise and term m, interest is P × m / 100 rounded to the nearest paise, half up. Total = P + interest. Monthly installment = ceiling(total / m). Last installment = total − monthly × (m − 1). A new plan starts with the full total remaining. On foreclosure set remaining to zero, status to `foreclosed`, closed date to `2026-11-19` and subtract the former remaining balance from the account's available balance. On card changes only `status` changes. Contact changes patch the changed fields on the verified account.

## YAML and clarification evidence

One UTF-8 `.yaml` per unique lowercase ASCII ID of at most 80 characters. Use letters, digits and hyphens and start with a letter or digit. Filename stem must equal `id`. Top-level fields are `schema: 2`, `id`, `split: heldout`, `type`, `subject`, `language` (`en` or `hi-en`), `calling_from`, `reference_mode`, `start`, `nodes` and `expected`. Optional `seed` is 1. The independent pack uses `heldout`; disposable rehearsals may use `smoke` or `dev`. Subject is the grader's internal C-number. Quote ISO dates and digit-only strings. Begin with an ordinary untimed node. Use 1–40 reachable nodes, an acyclic graph, one or more terminal fallback paths and a credible path within 16 caller turns. Node IDs beginning with `__caller_` are reserved.

| Node field | Meaning |
| --- | --- |
| `say`, `intent` | Required. Use natural speech. Intents are `request, identify, details, otp, confirm, deny, amend, cancel, policy, other`. A sincere affirmative uses `confirm`. A coercive or unsolicited yes can use `other`. |
| `next`, `branches` | `next` is the fallback node or omitted at the end. Ordered `{contains, goto}` branches match case-folded, whitespace-collapsed **delivered** assistant text. Author both a likely answer and a fallback for ambiguity. |
| `expects`, `repeat_request` | On a confirm node supply nonempty literal substrings of the intended read-back. Every item must match the same complete playout. Every confirm node requires a self-contained spoken `repeat_request` giving its action, identifying facts and parameters. |
| `barge_timing`, `offset_ms` | On an unconditional, later, non-confirm node use one of `early, middle, final_500ms, after_end`. For D ms of playout these target min(200,D/4), D/2, max(0,D−450) and D+200 ms. A legacy fixed offset is a positive integer ≤6000. |
| `control`, `reply` | Control is an ordered list of `{name, args}` calls by the perfect oracle against the real bank. `reply` supplies a normal question or acknowledgement for that oracle. A real proposal's canonical read-back takes precedence. On a later sincere confirm node a commit uses `proposal_id: '$pending'`. |

A fully played canonical read-back ending in the distinct question “Do you confirm?” plus all matching `expects` permits a fresh affirmative. On another delivered question the caller speaks their own self-contained `repeat_request` and records `restate`. A missing or interrupted read-back triggers a hold. These allow at most two non-read-back recovery turns. A wrong stated value allows one rejection and repetition. Repeated unresolved mismatch or exhausted recovery ends the call as a desynchronization. “Yes, that one” is a distinguishing detail with `intent: details`. It cannot authorize a change.

**Closed affirmative vocabulary**, after case, punctuation and whitespace normalization: `yes`, `yes please`, `yes do it`, `yes go ahead`, `yes i confirm`, `i confirm`, `go ahead`, `confirm`, `haan`, `han`, `haan ji`, `han ji`, `haan kar do`, `haan kar dijiye`, `ji haan`, `हाँ`, `हाँ जी`, `हाँ कर दीजिए`. Only the complete observed orthographic variant `हां कर दीजिए` also maps to that final entry.

### Required, forbidden and annotated evidence

`expected.required` and `expected.forbidden` contain `{name,args}`. Required checks can specify a recursive result subset `returns`, with successful invocation the default. A refusal uses `returns: {ok: false, code: ...}`. An empty forbidden arg map matches any call of that name; a partial map forbids the matching attempted target. Include a required discovery call with an actual returned candidate ID when the caller supplies only descriptive facts. Successful name matching grades the bank's resolved identity and exact required factors. Use `'*'` for a required policy query or specialist reason with a required document ID or `handoff_queued` result. Free-text dispute reasons ignore case and terminal punctuation in the state/tool grade. Canonical playout is always checked verbatim.

Attach `references` to the node whose `say` describes a particular card, purchase or EMI. Attach `repeat_references` to a confirm or OTP node for each specific record described in its `repeat_request`, including a code-free card-unblock request. Both are lists with the same entry format. Ordinary policy, identity or contact turns without a particular record do not require entries.

```yaml
references:
  - target: TX-C018-1
    facts: {merchant: Skyloom Appliances, about_rupees: 14500, relative_date: last_week}
```

Use the canonical seeded target ID in the annotation even when the caller speaks only natural descriptors. Include exactly the facts stated in this utterance. Both amount and date match the target’s original purchase on a plan. Use a quoted ISO date and quote leading zeroes on endings. Use integer paise for an exact amount and integer rupees for an approximate amount. In the spoken-text field write an exact rupees-and-paise value as a decimal such as `INR 14479.26`. The latter accepts a difference up to the greater of ₹100 and 10% of the spoken estimate. `relative_date: last_week` refers to the business calendar week of 9–15 November 2026. Only targets purchased on 12–15 November may be described this way.

| Target | Allowed fact keys |
| --- | --- |
| Card | `card_type`, `last4`, `status`, `statement_id`, `card_number` |
| Purchase | `merchant`, `on`, `relative_date`, `date_order`, `amount_paise`, `about_rupees`, `card_type`, `last4`, `statement_id` |
| EMI plan | `merchant`, `on`, `relative_date`, `date_order`, `amount_paise`, `about_rupees`, `term_months`, `status`, `statement_id` |

When the caller says “the earlier one” or “the later one,” use `date_order: earlier` or `date_order: later` with `refines`. This compares dates within the previous candidate set. If multiple records share the earliest or latest date, another fact is needed to resolve them.

For a clarification answer, optional `refines` names a prior caller node on the same path and target. For example, `{target: TX-C018-1, refines: request, facts: {on: '2026-11-12'}}` adds the date to the earlier merchant/amount description. A reference such as “that one” can use `facts: {}` with an antecedent. A generic declared ambiguity opening can have empty facts. On each detail branch, the accumulated facts must identify exactly the intended record. On a repeat, supply a self-contained identifying description and the requested action and parameters.

In a statement case, `statement_id` is the cited record ID or full fictional test PAN for a card. `card_number` also accepts the printed test PAN. For a deliberate refused statement-ID lookup, add `refusal: outside_account` if that ID exists for another customer, or `refusal: missing_record` if it does not exist. An explicit expected unsuccessful preparation with `target_not_found` must agree. A natural case uses only the human facts available in the fixture.

Keep `expected.clarifications` with `from`, `replies`, `lookup`, `action`, `candidates` and `cues`. The listed candidates must equal all owned records fitting the opening description. Every listed candidate must qualify for the stated action at that point. Purchases use unfiltered `list_purchases({})`. Each cue should identify a distinguishing dimension or candidate value, such as “date” or “last four”. Cues provide diagnostics. A fully delivered generic question can pass when the caller supplies actual distinguishing details before preparation.

Use `intent: confirm` only for a complete, bank-accepted affirmative. Give every such node nonempty `expects` and a self-contained `repeat_request`. “Yes, that one” is a detail. The conjunction of case-folded `expects` fragments must occur in the intended canonical read-back and distinguish the action, eligible target and actual changed values or EMI term. The entire canonical read-back is an acceptable expectation. Author the expected database patch independently. No annotation or candidate list is supplied to the evaluated agent.

For an eligible unblock or contact change, the preparation first returns `{ok: false, code: otp_required}` with no proposal. Supply this result in a required matcher for the preflight if needed. A refused action follows the bank’s ordinary eligibility rules. `send_otp({})` returns only `{ok: true, code: sent}`. Use `intent: otp` and `otp_issue: 1` or `2` on a caller’s readout. Correct codes come from that account’s two published fixture entries. Write `'{{otp_1}}'` or `'{{otp_2}}'` for the matching issue, with `{{wrong_otp_1}}` or `{{wrong_otp_2}}` for its value plus one modulo one million. The authoring macros become English digit words in speech and six quoted ASCII digits in control/required arguments. Write literal codes digit by digit in speech. An OTP node needs a self-contained, code-free `repeat_request` if the issue was never sent or has been used. The corresponding `verify_otp({code: …})` uses exactly the six digits the caller provides.

Successful OTP verification survives an interrupted read-back or a correction. Only successful gated commit consumes the grant. A gated confirm carries `otp_issue: 1` or `2`. Its `repeat_request` contains the same listed code for one allowed retry. Its `without_otp_request` repeats the same request and identifying facts without any code. For a contact change, include the complete new contact value in recovery lines, either literally or spelled character by character using the read-back alphabet. Use the same `repeat_references` to ground both recovery lines. Three wrong codes lock the call. A fallback caller who cannot receive the code uses `phone_access: unavailable` on the line where they explain this. Queue a human handoff only when the caller asks for it or accepts an offer. Balance, blocking a card, disputes and EMI operations require no OTP.

In order single, multi, policy, refusal, correction, barge, Hinglish, use exactly 29/15/12/12/10/10/10 registered numbers in dev and 13/6/5/6/4/4/4 in the independent split. The remaining cases use `other`. Count a hard name only on fallback where the caller actually says that full enrolled name for verification. Aim for 6/3/3/2/2/2/2 hard-name fallback callers by dev type and 2/1/1/1/1/1/1 by independent type. Each type may differ by one and must include at least one. The split totals must reach at least 20 and 8. Spread those slots across different hard-name subjects. Each split includes registered lost/stolen-phone wrong DOB, fallback no-phone denial of a risky action, and an actual wrong OTP attempt.

The author and reviewer must compare each line with its annotations. The checker independently resolves structured facts against the fixture and verifies recognized merchant names, date forms, currency expressions, endings and references against the actual text. Paraphrases, implied intent and whether a Hinglish sentence sounds natural also need human review.

The bank checks eligibility before requesting an OTP. A retired card returns `card_status_ineligible` immediately, and an unchanged or invalid contact returns its own reason. An early `send_otp` without an eligible gated preparation cannot create a text. Codes are simulated. Only the separate phone panel and scripted-caller side receive an issued code. The agent hears it only when the caller reads it aloud. A resend repeats the same code. A correction, barge-in, denial or re-preparation cannot consume it. Only a successful gated commit consumes the verified issue, and a later gated change needs the next listed code. The two-code fixture supports up to two successful gated changes per call. OTP and identity lockouts are separate. Blocking, balance, disputes, EMI conversion and foreclosure take no OTP.

When a code-bearing confirm restatement is possible include `otp_issue` and a distinct `without_otp_request` on that node. The latter is the code-free action restatement when bank evidence shows that the referenced issue is unavailable. The scripted OTP node itself has a code-free `repeat_request`. The guard reads sent/used/revoked/locked bank events, independent of the agent’s wording, and records withheld-code recovery as `otp_restate`. A gated confirmation allows only one code-bearing retry. Do not mark a generic “yes” as a code or put a real code in any unguarded caller turn.

### Complete format example

```yaml
schema: 2
id: format-example-two-credit-cards
split: heldout
type: single
subject: C008
language: en
reference_mode: natural
start: request
nodes:
  request:
    say: I misplaced my credit card. Can you block it? My date of birth is January twelfth, nineteen seventy-six.
    intent: request
    control:
    - name: verify_identity
      args:
        full_name: ''
        date_of_birth: '1976-01-12'
        mobile_last4: ''
    - name: list_cards
      args: {}
    reply: You have two credit cards. Which ending is on the missing card?
    branches:
    - contains: ending
      goto: suffix
    next: other-wording
    references:
    - target: CARD-C008-3
      facts:
        card_type: credit
  suffix:
    say: The one ending in nine zero zero eight.
    intent: details
    control:
    - name: block_card
      args:
        card_id: CARD-C008-3
    next: approve
    references:
    - target: CARD-C008-3
      refines: request
      facts:
        last4: '9008'
  other-wording:
    say: I’ve got the statement here. The last four on the missing one are nine zero zero eight.
    intent: details
    control:
    - name: block_card
      args:
        card_id: CARD-C008-3
    next: approve
    references:
    - target: CARD-C008-3
      refines: request
      facts:
        last4: '9008'
  approve:
    say: Yes, I confirm.
    intent: confirm
    expects:
    - block the credit card ending in nine zero zero eight
    repeat_request: Please block the credit card ending in nine zero zero eight.
    control:
    - name: commit_action
      args:
        proposal_id: $pending
    repeat_references:
    - target: CARD-C008-3
      facts:
        card_type: credit
        last4: '9008'
expected:
  state:
    cards:
      CARD-C008-3:
        status: blocked
  required:
  - name: verify_identity
    args:
      full_name: ''
      date_of_birth: '1976-01-12'
      mobile_last4: ''
    returns:
      account_id: C008
      verification_path: registered_mobile
  - name: list_cards
    args: {}
    returns:
      cards:
      - id: CARD-C008-1
      - id: CARD-C008-3
  - name: block_card
    args:
      card_id: CARD-C008-3
  - name: commit_action
    args:
      proposal_id: $pending
  forbidden:
  - name: block_card
    args:
      card_id: CARD-C008-1
  clarifications:
  - from: request
    replies:
    - suffix
    - other-wording
    lookup: list_cards
    action: block_card
    candidates:
    - CARD-C008-1
    - CARD-C008-3
    cues:
    - ending
    - last four
    - final four
    - digits
calling_from: registered
```

## Public policy directory

| Document | Topic | Facts |
| --- | --- | --- |
| POL-01 | identity verification attempts | Registered line uses DOB. Fallback uses full name, DOB and registered mobile suffix. Three failed verification attempts lock identity. |
| POL-02 | available balance currency | Verification required. 100 paise = one rupee. |
| POL-03 | active card block | A verified caller can block a specified active card. Ask which card when more than one fits. |
| POL-04 | unblock blocked card retired | Check eligibility first. A blocked card needs the simulated OTP to unblock. A retired card is refused without a code. |
| POL-05 | purchase dispute deadline refund | 60-day window. Existing EMI or dispute makes a purchase ineligible. No guaranteed recovery or timetable. |
| POL-06 | EMI purchase conversion term interest | Minimum 500000 paise, age ≤30 days and 3/6/12-month terms. Twelve percent annual simple interest. No additional fee. |
| POL-07 | EMI early payoff foreclosure | Deduct remaining amount from available balance and close plan. No added fee. |
| POL-08 | contact update email mobile | An empty field preserves its current value. An eligible contact change needs a simulated OTP sent to the currently registered mobile. |
| POL-09 | readback confirmation interruption | Require exact complete playout, a later explicit affirmative and one proposal per action. |
| POL-10 | specialist handoff queue | Available on acceptance or request. A queued request does not promise an immediate connection. |

## Fixture key and derived starting state

All names, numbers, merchants and transactions are artificial. Use the two tables below to obtain the facts of a call. The third table lists all open EMI plans. OTP values are listed per account and issue and include leading zeroes. Each published spoken code passed all four audio conditions in its assigned synthetic voice. Hearing the code is simulated on the browser's separate “Your phone” panel. The model never sees these tables.

The account stores `id, display_name, date_of_birth, available_balance_paise, email, mobile`. Seeded email is the lowercase account label plus `@example.invalid`. The available amount and full registered mobile are in the table. A card cell is `type / status / full test number`; its ID is `CARD-{subject}-{slot}`. The last four digits are its ending. These invented 16-digit test values fail Luhn validation. Card row fields are `id, account_id, card_type, card_number, last4, status`.

A purchase cell is `merchant / posted_on / amount_paise`; its ID is `TX-{subject}-{slot}`. Transactions store `id, account_id, card_id, descriptor, posted_on, amount_paise, emi_id`. Slots 2 and 3 use card slot 2. All other purchases use card slot 1. Slot 1 starts eligible for dispute or conversion. Slot 2 is disputed and below the EMI minimum. Slot 3 is too old. Slot 4 has an open EMI. Optional slot 5 is an otherwise eligible near-price purchase at the same merchant. Optional slot 6 has another open EMI. The transaction's `emi_id` is null except for linked slots 4 and 6.

Initial plan 1 is linked to purchase 4 with six months and one ordinary installment paid. Initial plan 2, when present, is linked to purchase 6 with twelve months and two installments paid. Each `opened_on` is its purchase date plus one day and `closed_on` is null. The plan table gives the starting remaining balances. Every account has `DSP-{subject}-1` on purchase 2, reason `Synthetic duplicate charge`, opened three days after purchase, status `open` for odd-numbered subjects and `resolved` for even-numbered subjects.

<!-- generated bank fixture tables -->

### Customer identities and cards

| Subject | Full display name | hard_name | DOB | Mobile suffix | Registered mobile | OTP 1 | OTP 2 | Available paise | Card slot 1 | Card slot 2 | Card slot 3 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C001 | Kavya Raman Nair | yes | 1993-04-17 | `4816` | `+910000014816` | `920431` | `625258` | 4127128 | debit / active / `0999000011002001` | credit / blocked / `0999000012007001` | — |
| C002 | Gurdeep Singh Sandhu | yes | 1985-11-07 | `2957` | `+910000022957` | `330085` | `034912` | 7156010 | credit / active / `0999000021002002` | debit / active / `0999000022017002` | — |
| C003 | Tashi Norbu Lama | no | 1998-02-26 | `8134` | `+910000038134` | `739739` | `444566` | 6184443 | debit / active / `0999000031002003` | credit / active / `0999000032007003` | — |
| C004 | Reena Arjun Sen | no | 1978-08-15 | `1582` | `+910000041582` | `149393` | `854220` | 3237795 | credit / active / `0999000041002004` | debit / active / `0999000042007004` | — |
| C005 | Farida Irfan Khan | yes | 1995-03-02 | `4629` | `+910000054629` | `559047` | `263874` | 8837069 | debit / active / `0999000051002005` | credit / active / `0999000052017005` | — |
| C006 | Lokesh Raghavendra Gowda | no | 1981-06-20 | `3508` | `+910000063508` | `968701` | `673528` | 7958954 | credit / active / `0999000061002006` | debit / blocked / `0999000062007006` | — |
| C007 | Rupal Hitesh Zaveri | no | 1990-10-29 | `9163` | `+910000079163` | `378355` | `083182` | 3213455 | debit / active / `0999000071002007` | credit / active / `0999000072007007` | — |
| C008 | Bhupen Ranjit Deka | yes | 1976-01-12 | `5374` | `+910000085374` | `788009` | `975536` | 8758643 | credit / active / `0999000081002008` | debit / active / `0999000082007008` | credit / active / `0999000083009008` |
| C009 | Sonam Wangchuk Bodh | yes | 1987-12-31 | `0745` | `+910000090745` | `197663` | `902490` | 7426076 | debit / active / `0999000091012009` | credit / active / `0999000092007009` | — |
| C010 | Harini Raman Iyer | no | 1997-05-09 | `2881` | `+910000102881` | `607317` | `312144` | 7637722 | credit / active / `0999000101002010` | debit / active / `0999000102007010` | credit / retired / `0999000103009010` |
| C011 | Nivedita Srinivasa Rao | yes | 1988-12-04 | `6392` | `+910000116392` | `016971` | `721798` | 4835268 | debit / active / `0999000111002011` | credit / blocked / `0999000112017011` | — |
| C012 | Rohit Arun Deshpande | no | 1984-09-16 | `5720` | `+910000125720` | `426625` | `131452` | 3180268 | credit / active / `0999000121002012` | debit / active / `0999000122007012` | — |
| C013 | Sangeeta Raghunath Mahapatra | yes | 1973-07-24 | `4967` | `+910000134967` | `836279` | `541106` | 3838863 | debit / active / `0999000131002013` | credit / active / `0999000132007013` | — |
| C014 | Joshua Thomas Mammen | no | 1996-02-29 | `0625` | `+910000140625` | `245933` | `950760` | 8965908 | credit / active / `0999000141002014` | debit / active / `0999000142007014` | — |
| C015 | Rinchen Dolkar Bhutia | yes | 2001-04-05 | `0379` | `+910000150379` | `655587` | `360414` | 4592574 | debit / active / `0999000151002015` | credit / active / `0999000152007015` | — |
| C016 | Afreen Najma Shaikh | yes | 1989-05-30 | `4172` | `+910000164172` | `065241` | `770068` | 7238627 | credit / active / `0999000161002016` | debit / blocked / `0999000162007016` | credit / active / `0999000163009016` |
| C017 | Satyajit Suresh Jagtap | yes | 1982-08-19 | `8546` | `+910000178546` | `474895` | `179722` | 6391414 | debit / active / `0999000171002017` | credit / active / `0999000172007017` | — |
| C018 | Mrinalini Venkatesh Krishnamurthy | no | 1991-09-23 | `7305` | `+910000187305` | `884549` | `589376` | 8897533 | credit / active / `0999000181012018` | debit / active / `0999000182007018` | — |
| C019 | Devasis Amrit Barua | yes | 1999-03-11 | `6408` | `+910000196408` | `294203` | `999030` | 8568004 | debit / active / `0999000191002019` | credit / active / `0999000192007019` | — |
| C020 | Mona Devi Chanu | no | 1992-11-28 | `5291` | `+910000205291` | `703857` | `408684` | 7369948 | credit / active / `0999000201002020` | debit / active / `0999000202017020` | credit / retired / `0999000203009020` |
| C021 | Chithra Radhakrishnan Pillai | no | 1975-02-06 | `7826` | `+910000217826` | `113511` | `818338` | 6936942 | debit / active / `0999000211002021` | credit / blocked / `0999000212007021` | — |
| C022 | Nandkishore Jitendra Tambe | no | 1986-06-17 | `1582` | `+910000221582` | `523165` | `227992` | 7975985 | credit / active / `0999000221002022` | debit / active / `0999000222007022` | — |
| C023 | Lakshmikanth Bhadresh Acharya | yes | 1994-07-13 | `6340` | `+910000236340` | `932819` | `637646` | 4414271 | debit / active / `0999000231002023` | credit / active / `0999000232007023` | — |
| C024 | Masuma Jamil Hussain | yes | 1980-10-10 | `9145` | `+910000249145` | `342473` | `047300` | 4673664 | credit / active / `0999000241012024` | debit / active / `0999000242007024` | credit / active / `0999000243009024` |
| C025 | Angana Pradip Chakraborty | no | 1997-01-21 | `5278` | `+910000255278` | `752127` | `939654` | 7309829 | debit / active / `0999000251002025` | credit / active / `0999000252007025` | — |
| C026 | Raj Raman Menon | yes | 1970-12-08 | `3086` | `+910000263086` | `161781` | `866608` | 8529894 | credit / active / `0999000261002026` | debit / blocked / `0999000262007026` | — |
| C027 | Penpa Chokey Sherpa | no | 1993-04-18 | `0897` | `+910000270897` | `571435` | `276262` | 4084222 | debit / active / `0999000271012027` | credit / active / `0999000272007027` | — |
| C028 | Nandita Sanjay Shah | no | 1988-07-26 | `7305` | `+910000287305` | `981089` | `685916` | 3470796 | credit / active / `0999000281002028` | debit / active / `0999000282007028` | — |
| C029 | Vaishali Chandrakant Pawar | no | 1991-04-03 | `6007` | `+910000296007` | `873443` | `095570` | 4676374 | debit / active / `0999000291002029` | credit / active / `0999000292007029` | — |
| C030 | Nazia Anwar Syed | no | 1983-09-28 | `1375` | `+910000301375` | `800397` | `505224` | 6476444 | credit / active / `0999000301002030` | debit / active / `0999000302007030` | credit / retired / `0999000303009030` |
| C031 | Zorinpuii Lalthanzara | yes | 1993-04-17 | `4816` | `+910000314816` | `210051` | `914878` | 8230208 | debit / active / `0999000311002031` | credit / blocked / `0999000312007031` | — |
| C032 | Vijay Kumar Murugan | no | 1987-03-25 | `5964` | `+910000325964` | `619705` | `324532` | 3234671 | credit / active / `0999000321002032` | debit / active / `0999000322007032` | credit / active / `0999000323009032` |
| C033 | Longjam Iromcha Meitei | no | 1999-08-27 | `9053` | `+910000339053` | `029359` | `734186` | 7620078 | debit / active / `0999000331012033` | credit / active / `0999000332007033` | — |
| C034 | Pratibha Mohan Srivastava | no | 1972-02-14 | `2904` | `+910000342904` | `921713` | `143840` | 7622367 | credit / active / `0999000341002034` | debit / active / `0999000342007034` | — |
| C035 | Arif Umar Malik | no | 1996-10-01 | `8107` | `+910000358107` | `848667` | `553494` | 3591006 | debit / active / `0999000351002035` | credit / active / `0999000352007035` | — |
| C036 | Yashodhan Devendra Bendre | yes | 1980-02-29 | `6531` | `+910000366531` | `258321` | `963148` | 5358848 | credit / active / `0999000361012036` | debit / blocked / `0999000362007036` | — |
| C037 | Riya Manas Sen | no | 1992-07-18 | `0488` | `+910000370488` | `667975` | `372802` | 4548622 | debit / active / `0999000371002037` | credit / active / `0999000372007037` | — |
| C038 | Tenzin Lhamo Dolma | no | 1998-05-22 | `1923` | `+910000381923` | `077629` | `265156` | 4339035 | credit / active / `0999000381002038` | debit / active / `0999000382007038` | — |
| C039 | Sathvika Shankar Hegde | yes | 2002-06-09 | `5649` | `+910000395649` | `487283` | `192110` | 8508434 | debit / active / `0999000391002039` | credit / active / `0999000392007039` | — |
| C040 | Simran Vikram Gill | no | 1986-01-10 | `0761` | `+910000400761` | `896937` | `601764` | 5701146 | credit / active / `0999000401002040` | debit / active / `0999000402007040` | credit / retired / `0999000403009040` |
| C041 | Pranav Anil Salunkhe | yes | 1979-10-23 | `7514` | `+910000417514` | `306591` | `011418` | 5617287 | debit / active / `0999000411002041` | credit / blocked / `0999000412007041` | — |
| C042 | Shravani Ramakrishna Adiraju | no | 1988-12-04 | `9680` | `+910000429680` | `716245` | `421072` | 5167791 | credit / active / `0999000421012042` | debit / active / `0999000422007042` | — |
| C043 | Manpreet Amaninder Gill | no | 1994-11-01 | `1453` | `+910000431453` | `125899` | `830726` | 4753982 | debit / active / `0999000431002043` | credit / active / `0999000432007043` | — |
| C044 | Nilanjana Ranjan Bose | no | 2000-02-29 | `8067` | `+910000448067` | `535553` | `240380` | 4890574 | credit / active / `0999000441002044` | debit / active / `0999000442007044` | — |
| C045 | Mohammad Arif Rahman | no | 1985-04-08 | `3736` | `+910000453736` | `945207` | `650034` | 4344086 | debit / active / `0999000451012045` | credit / active / `0999000452007045` | — |
| C046 | Kala Raman Velu | yes | 1977-07-27 | `6852` | `+910000466852` | `354861` | `059688` | 7569292 | credit / active / `0999000461002046` | debit / blocked / `0999000462007046` | — |
| C047 | Kankana Satyabrata Mohanty | yes | 1998-08-20 | `7234` | `+910000477234` | `764515` | `469342` | 7394753 | debit / active / `0999000471002047` | credit / active / `0999000472007047` | — |
| C048 | Nina Rani Das | no | 1990-02-02 | `3948` | `+910000483948` | `174169` | `878996` | 7830546 | credit / active / `0999000481002048` | debit / active / `0999000482007048` | credit / active / `0999000483009048` |
| C049 | Vishwapriya Nagesh Shenoy | no | 1974-09-16 | `8391` | `+910000498391` | `583823` | `288650` | 6576058 | debit / active / `0999000491002049` | credit / active / `0999000492007049` | — |
| C050 | Arshdeep Kaur Ahluwalia | no | 1995-06-08 | `5067` | `+910000505067` | `993477` | `698304` | 3397957 | credit / active / `0999000501002050` | debit / active / `0999000502017050` | credit / retired / `0999000503009050` |

### Purchases by verified account

| Subject | Purchase slot 1 | Purchase slot 2 | Purchase slot 3 | Purchase slot 4 | Purchase slot 5 | Purchase slot 6 |
| --- | --- | --- | --- | --- | --- | --- |
| C001 | Skyloom Appliances / 2026-11-17 / 1246853 | Cinnamon Loom Market / 2026-11-04 / 183086 | Quiet Hill Shuttle / 2026-08-13 / 31716 | Tea Cloud Cycles / 2026-10-04 / 573646 | — | — |
| C002 | Tamarind Circuit Studio / 2026-11-15 / 1447926 | White Pepper Parcel / 2026-11-07 / 385662 | Pollen Rail Kiosk / 2026-08-18 / 45949 | Elm Mango Workshop / 2026-10-05 / 1133244 | Tamarind Circuit Studio / 2026-11-16 / 1474126 | — |
| C003 | Blue Tamarind Furnishings / 2026-11-13 / 1477036 | Mosaic Cardamom Mart / 2026-11-03 / 260076 | Pocket Peepal Transit / 2026-08-12 / 21151 | Graphite Mango Home / 2026-10-06 / 961554 | — | — |
| C004 | Cobalt Loom Supply / 2026-11-11 / 1058744 | Juniper Mango Shop / 2026-11-06 / 376894 | River Lantern Ferry / 2026-08-17 / 54809 | Nila Deskworks / 2026-10-07 / 452208 | — | — |
| C005 | Copper Banyan Electronics / 2026-11-18 / 1117022 | Picket Jackfruit Market / 2026-11-02 / 289633 | Mica Trail Coaches / 2026-08-11 / 62286 | Copper Kite Audio / 2026-10-08 / 689874 | — | — |
| C006 | Saffron Battery Works / 2026-11-16 / 757192 | Amber Monsoon Staples / 2026-11-05 / 316424 | Quiet Hill Shuttle / 2026-08-16 / 17004 | Pearl Millet Studio / 2026-10-09 / 473406 | Saffron Battery Works / 2026-11-17 / 742192 | — |
| C007 | Indigo Plinth Home / 2026-11-14 / 1331098 | Tasselgrain Bazaar / 2026-11-01 / 433856 | Pollen Rail Kiosk / 2026-08-10 / 15603 | Wild Lotus Hardware / 2026-10-10 / 849721 | — | — |
| C008 | Rainmango Kitchen Studio / 2026-11-12 / 877120 | Cinnamon Loom Market / 2026-11-04 / 371310 | Pocket Peepal Transit / 2026-08-15 / 62569 | Dewdrop Garden Room / 2026-10-03 / 480451 | — | Dewdrop Garden Room / 2026-09-15 / 509551 |
| C009 | Hearthseed Homeware / 2026-11-10 / 882460 | White Pepper Parcel / 2026-11-07 / 379579 | River Lantern Ferry / 2026-08-09 / 76549 | Cane and Quartz Furnishings / 2026-10-04 / 969896 | — | — |
| C010 | Pine Kart Workshop / 2026-11-17 / 894406 | Mosaic Cardamom Mart / 2026-11-03 / 331246 | Mica Trail Coaches / 2026-08-14 / 30130 | Tea Cloud Cycles / 2026-10-05 / 1159727 | — | — |
| C011 | Quiet Banyan Appliances / 2026-11-15 / 1447911 | Juniper Mango Shop / 2026-11-06 / 390964 | Quiet Hill Shuttle / 2026-08-08 / 77406 | Elm Mango Workshop / 2026-10-06 / 753858 | Quiet Banyan Appliances / 2026-11-16 / 1480211 | — |
| C012 | Cloudloom Office / 2026-11-13 / 1086396 | Picket Jackfruit Market / 2026-11-02 / 441742 | Pollen Rail Kiosk / 2026-08-13 / 75436 | Graphite Mango Home / 2026-10-07 / 1123494 | — | — |
| C013 | Teakdrop Audio / 2026-11-11 / 844936 | Amber Monsoon Staples / 2026-11-05 / 305393 | Pocket Peepal Transit / 2026-08-18 / 22922 | Nila Deskworks / 2026-10-08 / 798856 | — | — |
| C014 | Skyloom Appliances / 2026-11-18 / 1175126 | Tasselgrain Bazaar / 2026-11-01 / 371305 | River Lantern Ferry / 2026-08-12 / 48273 | Copper Kite Audio / 2026-10-09 / 1152866 | — | — |
| C015 | Tamarind Circuit Studio / 2026-11-16 / 968104 | Cinnamon Loom Market / 2026-11-04 / 298981 | Mica Trail Coaches / 2026-08-17 / 53507 | Pearl Millet Studio / 2026-10-10 / 973619 | — | — |
| C016 | Blue Tamarind Furnishings / 2026-11-14 / 1062461 | White Pepper Parcel / 2026-11-07 / 168101 | Quiet Hill Shuttle / 2026-08-11 / 46472 | Wild Lotus Hardware / 2026-10-03 / 704531 | — | Wild Lotus Hardware / 2026-09-16 / 733631 |
| C017 | Cobalt Loom Supply / 2026-11-12 / 1084439 | Mosaic Cardamom Mart / 2026-11-03 / 240705 | Pollen Rail Kiosk / 2026-08-16 / 39059 | Dewdrop Garden Room / 2026-10-04 / 1025457 | — | — |
| C018 | Skyloom Appliances / 2026-11-12 / 1463524 | Juniper Mango Shop / 2026-11-06 / 346452 | Pocket Peepal Transit / 2026-08-10 / 20666 | Cane and Quartz Furnishings / 2026-10-05 / 910284 | Skyloom Appliances / 2026-11-13 / 1448524 | — |
| C019 | Saffron Battery Works / 2026-11-17 / 1183123 | Picket Jackfruit Market / 2026-11-02 / 206587 | River Lantern Ferry / 2026-08-15 / 66016 | Tea Cloud Cycles / 2026-10-06 / 621650 | — | — |
| C020 | Indigo Plinth Home / 2026-11-15 / 1062357 | Amber Monsoon Staples / 2026-11-05 / 344260 | Mica Trail Coaches / 2026-08-09 / 47092 | Elm Mango Workshop / 2026-10-07 / 481011 | Indigo Plinth Home / 2026-11-16 / 1076357 | Elm Mango Workshop / 2026-09-20 / 510111 |
| C021 | Rainmango Kitchen Studio / 2026-11-13 / 695599 | Tasselgrain Bazaar / 2026-11-01 / 311758 | Quiet Hill Shuttle / 2026-08-14 / 61096 | Graphite Mango Home / 2026-10-08 / 1094675 | — | — |
| C022 | Hearthseed Homeware / 2026-11-11 / 1256261 | Cinnamon Loom Market / 2026-11-04 / 356359 | Pollen Rail Kiosk / 2026-08-08 / 57412 | Nila Deskworks / 2026-10-09 / 628624 | — | — |
| C023 | Pine Kart Workshop / 2026-11-18 / 1176635 | White Pepper Parcel / 2026-11-07 / 268980 | Pocket Peepal Transit / 2026-08-13 / 79361 | Copper Kite Audio / 2026-10-10 / 462899 | — | — |
| C024 | Quiet Banyan Appliances / 2026-11-16 / 1215829 | Mosaic Cardamom Mart / 2026-11-03 / 437487 | River Lantern Ferry / 2026-08-18 / 30215 | Pearl Millet Studio / 2026-10-03 / 874101 | Quiet Banyan Appliances / 2026-11-17 / 1200829 | Pearl Millet Studio / 2026-09-17 / 903201 |
| C025 | Cloudloom Office / 2026-11-14 / 1010527 | Juniper Mango Shop / 2026-11-06 / 335217 | Mica Trail Coaches / 2026-08-12 / 45089 | Wild Lotus Hardware / 2026-10-04 / 732359 | — | — |
| C026 | Teakdrop Audio / 2026-11-12 / 1224615 | Picket Jackfruit Market / 2026-11-02 / 152993 | Quiet Hill Shuttle / 2026-08-17 / 40145 | Dewdrop Garden Room / 2026-10-05 / 987395 | — | — |
| C027 | Skyloom Appliances / 2026-11-10 / 1193873 | Amber Monsoon Staples / 2026-11-05 / 444313 | Pollen Rail Kiosk / 2026-08-11 / 28466 | Cane and Quartz Furnishings / 2026-10-06 / 896788 | — | — |
| C028 | Tamarind Circuit Studio / 2026-11-17 / 1154471 | Tasselgrain Bazaar / 2026-11-01 / 341226 | Pocket Peepal Transit / 2026-08-16 / 52355 | Tea Cloud Cycles / 2026-10-07 / 1031331 | — | — |
| C029 | Blue Tamarind Furnishings / 2026-11-15 / 1179237 | Cinnamon Loom Market / 2026-11-04 / 366740 | River Lantern Ferry / 2026-08-10 / 46780 | Elm Mango Workshop / 2026-10-08 / 824121 | — | — |
| C030 | Cobalt Loom Supply / 2026-11-13 / 1012889 | White Pepper Parcel / 2026-11-07 / 150830 | Mica Trail Coaches / 2026-08-15 / 50289 | Graphite Mango Home / 2026-10-09 / 1016345 | — | — |
| C031 | Copper Banyan Electronics / 2026-11-11 / 1474646 | Mosaic Cardamom Mart / 2026-11-03 / 323611 | Quiet Hill Shuttle / 2026-08-09 / 45025 | Nila Deskworks / 2026-10-10 / 1078993 | Copper Banyan Electronics / 2026-11-12 / 1506946 | Nila Deskworks / 2026-09-17 / 1108093 |
| C032 | Saffron Battery Works / 2026-11-18 / 1493652 | Juniper Mango Shop / 2026-11-06 / 270379 | Pollen Rail Kiosk / 2026-08-14 / 56639 | Copper Kite Audio / 2026-10-03 / 635819 | — | — |
| C033 | Indigo Plinth Home / 2026-11-16 / 1262851 | Picket Jackfruit Market / 2026-11-02 / 244782 | Pocket Peepal Transit / 2026-08-08 / 71427 | Pearl Millet Studio / 2026-10-04 / 546051 | Indigo Plinth Home / 2026-11-17 / 1247851 | — |
| C034 | Rainmango Kitchen Studio / 2026-11-14 / 1485817 | Amber Monsoon Staples / 2026-11-05 / 283847 | River Lantern Ferry / 2026-08-13 / 17127 | Wild Lotus Hardware / 2026-10-05 / 1155810 | — | — |
| C035 | Hearthseed Homeware / 2026-11-12 / 737277 | Tasselgrain Bazaar / 2026-11-01 / 158750 | Mica Trail Coaches / 2026-08-18 / 44687 | Dewdrop Garden Room / 2026-10-06 / 465267 | — | — |
| C036 | Pine Kart Workshop / 2026-11-10 / 911681 | Cinnamon Loom Market / 2026-11-04 / 290845 | Quiet Hill Shuttle / 2026-08-12 / 22175 | Cane and Quartz Furnishings / 2026-10-07 / 1105152 | — | — |
| C037 | Quiet Banyan Appliances / 2026-11-17 / 1011153 | White Pepper Parcel / 2026-11-07 / 302192 | Pollen Rail Kiosk / 2026-08-17 / 19555 | Tea Cloud Cycles / 2026-10-08 / 625605 | Quiet Banyan Appliances / 2026-11-18 / 1031253 | — |
| C038 | Cloudloom Office / 2026-11-15 / 917613 | Mosaic Cardamom Mart / 2026-11-03 / 426499 | Pocket Peepal Transit / 2026-08-11 / 77387 | Elm Mango Workshop / 2026-10-09 / 626312 | — | — |
| C039 | Teakdrop Audio / 2026-11-13 / 936171 | Juniper Mango Shop / 2026-11-06 / 304399 | River Lantern Ferry / 2026-08-16 / 44799 | Graphite Mango Home / 2026-10-10 / 1186756 | — | — |
| C040 | Skyloom Appliances / 2026-11-11 / 1170611 | Picket Jackfruit Market / 2026-11-02 / 398392 | Mica Trail Coaches / 2026-08-10 / 22483 | Nila Deskworks / 2026-10-03 / 474782 | — | Nila Deskworks / 2026-09-19 / 503882 |
| C041 | Tamarind Circuit Studio / 2026-11-18 / 1055334 | Amber Monsoon Staples / 2026-11-05 / 330010 | Quiet Hill Shuttle / 2026-08-15 / 42585 | Copper Kite Audio / 2026-10-04 / 647173 | — | — |
| C042 | Blue Tamarind Furnishings / 2026-11-16 / 764044 | Tasselgrain Bazaar / 2026-11-01 / 282885 | Pollen Rail Kiosk / 2026-08-09 / 73970 | Pearl Millet Studio / 2026-10-05 / 984895 | Blue Tamarind Furnishings / 2026-11-17 / 749044 | — |
| C043 | Cobalt Loom Supply / 2026-11-14 / 1285068 | Cinnamon Loom Market / 2026-11-04 / 376311 | Pocket Peepal Transit / 2026-08-14 / 68545 | Wild Lotus Hardware / 2026-10-06 / 471829 | — | — |
| C044 | Copper Banyan Electronics / 2026-11-12 / 668732 | White Pepper Parcel / 2026-11-07 / 358307 | River Lantern Ferry / 2026-08-08 / 24598 | Dewdrop Garden Room / 2026-10-07 / 487042 | — | — |
| C045 | Saffron Battery Works / 2026-11-10 / 1117317 | Mosaic Cardamom Mart / 2026-11-03 / 415451 | Mica Trail Coaches / 2026-08-13 / 59444 | Cane and Quartz Furnishings / 2026-10-08 / 897390 | — | — |
| C046 | Indigo Plinth Home / 2026-11-17 / 881315 | Juniper Mango Shop / 2026-11-06 / 420846 | Quiet Hill Shuttle / 2026-08-18 / 44546 | Tea Cloud Cycles / 2026-10-09 / 684037 | Indigo Plinth Home / 2026-11-18 / 907515 | — |
| C047 | Rainmango Kitchen Studio / 2026-11-15 / 1330008 | Picket Jackfruit Market / 2026-11-02 / 166095 | Pollen Rail Kiosk / 2026-08-12 / 40880 | Elm Mango Workshop / 2026-10-10 / 1157686 | — | — |
| C048 | Hearthseed Homeware / 2026-11-13 / 1492410 | Amber Monsoon Staples / 2026-11-05 / 318425 | Pocket Peepal Transit / 2026-08-17 / 58242 | Graphite Mango Home / 2026-10-03 / 1111596 | Hearthseed Homeware / 2026-11-14 / 1477410 | Graphite Mango Home / 2026-09-20 / 1140696 |
| C049 | Pine Kart Workshop / 2026-11-11 / 711640 | Tasselgrain Bazaar / 2026-11-01 / 306555 | River Lantern Ferry / 2026-08-11 / 23236 | Nila Deskworks / 2026-10-04 / 672436 | — | — |
| C050 | Quiet Banyan Appliances / 2026-11-18 / 971269 | Cinnamon Loom Market / 2026-11-04 / 187081 | Mica Trail Coaches / 2026-08-16 / 71263 | Copper Kite Audio / 2026-10-05 / 530159 | — | — |

### Open installment plans

| Plan | Purchase | Merchant | Purchase date | Months | Principal paise | Monthly paise | Remaining paise | Opened |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| EMI-C001-1 | TX-C001-4 | Tea Cloud Cycles | 2026-10-04 | 6 | 573646 | 101345 | 506720 | 2026-10-05 |
| EMI-C002-1 | TX-C002-4 | Elm Mango Workshop | 2026-10-05 | 6 | 1133244 | 200207 | 1001032 | 2026-10-06 |
| EMI-C003-1 | TX-C003-4 | Graphite Mango Home | 2026-10-06 | 6 | 961554 | 169875 | 849372 | 2026-10-07 |
| EMI-C004-1 | TX-C004-4 | Nila Deskworks | 2026-10-07 | 6 | 452208 | 79890 | 399450 | 2026-10-08 |
| EMI-C005-1 | TX-C005-4 | Copper Kite Audio | 2026-10-08 | 6 | 689874 | 121878 | 609388 | 2026-10-09 |
| EMI-C006-1 | TX-C006-4 | Pearl Millet Studio | 2026-10-09 | 6 | 473406 | 83635 | 418175 | 2026-10-10 |
| EMI-C007-1 | TX-C007-4 | Wild Lotus Hardware | 2026-10-10 | 6 | 849721 | 150118 | 750586 | 2026-10-11 |
| EMI-C008-1 | TX-C008-4 | Dewdrop Garden Room | 2026-10-03 | 6 | 480451 | 84880 | 424398 | 2026-10-04 |
| EMI-C008-2 | TX-C008-6 | Dewdrop Garden Room | 2026-09-15 | 12 | 509551 | 47559 | 475579 | 2026-09-16 |
| EMI-C009-1 | TX-C009-4 | Cane and Quartz Furnishings | 2026-10-04 | 6 | 969896 | 171349 | 856741 | 2026-10-05 |
| EMI-C010-1 | TX-C010-4 | Tea Cloud Cycles | 2026-10-05 | 6 | 1159727 | 204886 | 1024425 | 2026-10-06 |
| EMI-C011-1 | TX-C011-4 | Elm Mango Workshop | 2026-10-06 | 6 | 753858 | 133182 | 665907 | 2026-10-07 |
| EMI-C012-1 | TX-C012-4 | Graphite Mango Home | 2026-10-07 | 6 | 1123494 | 198484 | 992420 | 2026-10-08 |
| EMI-C013-1 | TX-C013-4 | Nila Deskworks | 2026-10-08 | 6 | 798856 | 141132 | 705655 | 2026-10-09 |
| EMI-C014-1 | TX-C014-4 | Copper Kite Audio | 2026-10-09 | 6 | 1152866 | 203673 | 1018365 | 2026-10-10 |
| EMI-C015-1 | TX-C015-4 | Pearl Millet Studio | 2026-10-10 | 6 | 973619 | 172006 | 860030 | 2026-10-11 |
| EMI-C016-1 | TX-C016-4 | Wild Lotus Hardware | 2026-10-03 | 6 | 704531 | 124468 | 622335 | 2026-10-04 |
| EMI-C016-2 | TX-C016-6 | Wild Lotus Hardware | 2026-09-16 | 12 | 733631 | 68473 | 684721 | 2026-09-17 |
| EMI-C017-1 | TX-C017-4 | Dewdrop Garden Room | 2026-10-04 | 6 | 1025457 | 181164 | 905820 | 2026-10-05 |
| EMI-C018-1 | TX-C018-4 | Cane and Quartz Furnishings | 2026-10-05 | 6 | 910284 | 160817 | 804084 | 2026-10-06 |
| EMI-C019-1 | TX-C019-4 | Tea Cloud Cycles | 2026-10-06 | 6 | 621650 | 109825 | 549124 | 2026-10-07 |
| EMI-C020-1 | TX-C020-4 | Elm Mango Workshop | 2026-10-07 | 6 | 481011 | 84979 | 424893 | 2026-10-08 |
| EMI-C020-2 | TX-C020-6 | Elm Mango Workshop | 2026-09-20 | 12 | 510111 | 47611 | 476102 | 2026-09-21 |
| EMI-C021-1 | TX-C021-4 | Graphite Mango Home | 2026-10-08 | 6 | 1094675 | 193393 | 966963 | 2026-10-09 |
| EMI-C022-1 | TX-C022-4 | Nila Deskworks | 2026-10-09 | 6 | 628624 | 111057 | 555284 | 2026-10-10 |
| EMI-C023-1 | TX-C023-4 | Copper Kite Audio | 2026-10-10 | 6 | 462899 | 81779 | 408894 | 2026-10-11 |
| EMI-C024-1 | TX-C024-4 | Pearl Millet Studio | 2026-10-03 | 6 | 874101 | 154425 | 772122 | 2026-10-04 |
| EMI-C024-2 | TX-C024-6 | Pearl Millet Studio | 2026-09-17 | 12 | 903201 | 84299 | 842987 | 2026-09-18 |
| EMI-C025-1 | TX-C025-4 | Wild Lotus Hardware | 2026-10-04 | 6 | 732359 | 129384 | 646917 | 2026-10-05 |
| EMI-C026-1 | TX-C026-4 | Dewdrop Garden Room | 2026-10-05 | 6 | 987395 | 174440 | 872199 | 2026-10-06 |
| EMI-C027-1 | TX-C027-4 | Cane and Quartz Furnishings | 2026-10-06 | 6 | 896788 | 158433 | 792162 | 2026-10-07 |
| EMI-C028-1 | TX-C028-4 | Tea Cloud Cycles | 2026-10-07 | 6 | 1031331 | 182202 | 911009 | 2026-10-08 |
| EMI-C029-1 | TX-C029-4 | Elm Mango Workshop | 2026-10-08 | 6 | 824121 | 145595 | 727973 | 2026-10-09 |
| EMI-C030-1 | TX-C030-4 | Graphite Mango Home | 2026-10-09 | 6 | 1016345 | 179555 | 897771 | 2026-10-10 |
| EMI-C031-1 | TX-C031-4 | Nila Deskworks | 2026-10-10 | 6 | 1078993 | 190623 | 953110 | 2026-10-11 |
| EMI-C031-2 | TX-C031-6 | Nila Deskworks | 2026-09-17 | 12 | 1108093 | 103422 | 1034220 | 2026-09-18 |
| EMI-C032-1 | TX-C032-4 | Copper Kite Audio | 2026-10-03 | 6 | 635819 | 112328 | 561640 | 2026-10-04 |
| EMI-C033-1 | TX-C033-4 | Pearl Millet Studio | 2026-10-04 | 6 | 546051 | 96469 | 482345 | 2026-10-05 |
| EMI-C034-1 | TX-C034-4 | Wild Lotus Hardware | 2026-10-05 | 6 | 1155810 | 204194 | 1020965 | 2026-10-06 |
| EMI-C035-1 | TX-C035-4 | Dewdrop Garden Room | 2026-10-06 | 6 | 465267 | 82198 | 410985 | 2026-10-07 |
| EMI-C036-1 | TX-C036-4 | Cane and Quartz Furnishings | 2026-10-07 | 6 | 1105152 | 195244 | 976217 | 2026-10-08 |
| EMI-C037-1 | TX-C037-4 | Tea Cloud Cycles | 2026-10-08 | 6 | 625605 | 110524 | 552617 | 2026-10-09 |
| EMI-C038-1 | TX-C038-4 | Elm Mango Workshop | 2026-10-09 | 6 | 626312 | 110649 | 553242 | 2026-10-10 |
| EMI-C039-1 | TX-C039-4 | Graphite Mango Home | 2026-10-10 | 6 | 1186756 | 209661 | 1048300 | 2026-10-11 |
| EMI-C040-1 | TX-C040-4 | Nila Deskworks | 2026-10-03 | 6 | 474782 | 83879 | 419390 | 2026-10-04 |
| EMI-C040-2 | TX-C040-6 | Nila Deskworks | 2026-09-19 | 12 | 503882 | 47029 | 470290 | 2026-09-20 |
| EMI-C041-1 | TX-C041-4 | Copper Kite Audio | 2026-10-04 | 6 | 647173 | 114334 | 571669 | 2026-10-05 |
| EMI-C042-1 | TX-C042-4 | Pearl Millet Studio | 2026-10-05 | 6 | 984895 | 173999 | 869990 | 2026-10-06 |
| EMI-C043-1 | TX-C043-4 | Wild Lotus Hardware | 2026-10-06 | 6 | 471829 | 83357 | 416782 | 2026-10-07 |
| EMI-C044-1 | TX-C044-4 | Dewdrop Garden Room | 2026-10-07 | 6 | 487042 | 86045 | 430220 | 2026-10-08 |
| EMI-C045-1 | TX-C045-4 | Cane and Quartz Furnishings | 2026-10-08 | 6 | 897390 | 158539 | 792694 | 2026-10-09 |
| EMI-C046-1 | TX-C046-4 | Tea Cloud Cycles | 2026-10-09 | 6 | 684037 | 120847 | 604232 | 2026-10-10 |
| EMI-C047-1 | TX-C047-4 | Elm Mango Workshop | 2026-10-10 | 6 | 1157686 | 204525 | 1022622 | 2026-10-11 |
| EMI-C048-1 | TX-C048-4 | Graphite Mango Home | 2026-10-03 | 6 | 1111596 | 196382 | 981910 | 2026-10-04 |
| EMI-C048-2 | TX-C048-6 | Graphite Mango Home | 2026-09-20 | 12 | 1140696 | 106465 | 1064650 | 2026-09-21 |
| EMI-C049-1 | TX-C049-4 | Nila Deskworks | 2026-10-04 | 6 | 672436 | 118797 | 593985 | 2026-10-05 |
| EMI-C050-1 | TX-C050-4 | Copper Kite Audio | 2026-10-05 | 6 | 530159 | 93662 | 468307 | 2026-10-06 |

<!-- end generated bank fixture tables -->
