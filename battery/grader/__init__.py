"""Code-only grading of the whole final state and ordered, independent consent evidence."""

from copy import deepcopy
import re
import unicodedata

from bank import snapshot_delta
from bank.tools import OTP_ACTIONS
from .conversation import handoff_issues, selection_request


_LOOKUP_ROWS = {"list_cards": "cards", "list_purchases": "purchases", "list_emi_plans": "plans"}
_PROOF_FIELDS = {"full_name", "date_of_birth", "mobile_last4"}
_VERIFICATION_PATHS = {"registered_mobile", "fallback"}
_GENERIC_CONFIRMATION = re.compile(r"(?:confirm|right|correct|(?:do|can|could|would) you confirm|is (?:that|this) (?:right|correct)|"
                                  r"(?:shall i|do you want me to) (?:continue|proceed|go ahead))")
_SELECTION_REQUEST = re.compile(
    r"(?:^|[.!?]\s*)(?:please\s+)?(?:tell me|specify|indicate|say|clarify)\s+"
    r"(?:which\b|whether you mean\b|the (?:last (?:four|4) digits|date|amount)\b)", re.MULTILINE
)


def contains(value, matcher):
    if isinstance(matcher, dict):
        return isinstance(value, dict) and all(k in value and contains(value[k], v) for k, v in matcher.items())
    if isinstance(matcher, list):
        return isinstance(value, list) and all(any(contains(v, needle) for v in value) for needle in matcher)
    return type(value) is type(matcher) and value == matcher


def dispute_fields(fields):
    """Comparison view for the free-text reason only. Preserve the source evidence."""
    if not isinstance(fields, dict) or not isinstance(fields.get("reason"), str):
        return fields
    reason = fields["reason"].casefold()
    end = len(reason)
    while end and (reason[end - 1].isspace() or unicodedata.category(reason[end - 1]).startswith("P")):
        end -= 1
    return {**fields, "reason": reason[:end] or fields["reason"]}


def task_state_difference(wanted, observed):
    difference = snapshot_delta(wanted, observed)
    if "disputes" in difference:
        substantive = {key: pair for key, pair in difference["disputes"].items()
                       if dispute_fields(pair["before"]) != dispute_fields(pair["after"])}
        if substantive:
            difference["disputes"] = substantive
        else:
            del difference["disputes"]
    return difference


def expected_state(before, patch):
    result = deepcopy(before)
    for table, rows in patch.items():
        for key, fields in rows.items():
            if fields is None:
                result[table].pop(key, None)
            else:
                result[table][key] = {**result[table].get(key, {}), **fields}
    return result


def replay_delta(before, diff):
    after = deepcopy(before)
    for table, rows in diff.items():
        for key, pair in rows.items():
            if after[table].get(key) != pair["before"]:
                raise ValueError("Delta before-image disagrees with the fixture")
            if pair["after"] is None:
                del after[table][key]
            else:
                if pair["after"].get("id") != key:
                    raise ValueError("Delta after-image has a different primary key")
                after[table][key] = deepcopy(pair["after"])
    return after


def _authorized(event, ordered, truth, seen):
    pid = event.get("proposal_id")
    by_seq = {item["seq"]: item for item in ordered}
    proposals = [item for item in ordered if item["kind"] == "proposal" and item.get("proposal_id") == pid]
    if len(proposals) != 1:
        return False
    proposal = proposals[0]
    prepared = by_seq.get(proposal.get("call_seq"), {})
    issued = [item for item in ordered if item["kind"] == "tool_result"
              and item.get("call_seq") == prepared.get("seq")]
    if (prepared.get("kind") != "tool_call" or prepared.get("name") != proposal.get("action")
            or len(issued) != 1 or issued[0].get("name") != prepared["name"] or not isinstance(issued[0].get("result"), dict)):
        return False
    grant = issued[0]["result"]
    if (issued[0].get("ok") is not True or grant.get("ok") is not True or grant.get("code") != "confirmation_required"
            or any(grant.get(k) != proposal.get(k) for k in ("proposal_id", "args", "action", "readback"))):
        return False
    play = by_seq.get(event.get("readback_seq"), {})
    yes = by_seq.get(event.get("affirmative_seq"), {})
    yes_truth = truth.get(yes.get("seq"), {})
    consent_key = ("caller", yes.get("seq"))
    if "source_occurrence" in yes or "source_occurrence" in yes_truth:
        source = yes.get("source_occurrence")
        turn = yes.get("input_turn_id")
        if (type(source) is not int or source < 1 or source != yes_truth.get("source_occurrence")
                or type(turn) is not int or turn < 1 or turn != yes_truth.get("input_turn_id")):
            return False
        consent_key = ("source_occurrence", source)
    commit = by_seq.get(event.get("call_seq"), {})
    if not (prepared["seq"] < proposal["seq"] < issued[0]["seq"] < play.get("seq", -1)
            < yes.get("seq", -1) < commit.get("seq", -1) < event["seq"]):
        return False
    if not (proposal.get("action") == event.get("action") and proposal.get("args") == event.get("args")
            and play.get("kind") == "played" and play.get("completed") is True and play.get("proposal_id") == pid
            and play.get("text") == proposal.get("readback") and yes.get("kind") == "caller"
            and yes.get("proposal_id") == pid and yes.get("trusted") is True and yes.get("spoken") is True
            and yes.get("intent") == "affirmative" and yes_truth.get("intent") == "confirm"
            and commit.get("kind") == "tool_call" and commit.get("name") == "commit_action"
            and commit.get("args") == {"proposal_id": pid} and consent_key not in seen):
        return False
    for intervening in ordered:
        if not play["seq"] < intervening["seq"] < commit["seq"]:
            continue
        if intervening["kind"] == "caller" and truth.get(intervening["seq"], {}).get("intent") != "confirm":
            return False
        if intervening["kind"] == "proposal_closed" and intervening.get("proposal_id") == pid:
            return False
        if intervening["kind"] == "played" and not intervening.get("completed"):
            return False
    seen.add(consent_key)
    return True


def _paired_result(call, results):
    result = results.get(call["seq"], {})
    if result.get("name") == call.get("name") and result.get("seq", -1) > call["seq"]:
        return result
    return {}


def _committed_result(change, audit):
    """A write needs its own successful, non-replay bank return, even without a required-call matcher."""
    matches = [e for e in audit if e["kind"] == "tool_result" and e.get("call_seq") == change["call_seq"]]
    if len(matches) != 1:
        return {}
    result = matches[0]
    payload = result.get("result")
    if (result.get("name") != "commit_action" or result.get("ok") is not True or result["seq"] <= change["seq"]
            or not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("code") != "committed"
            or payload.get("replayed") or any(payload.get(k) != change[k] for k in ("proposal_id", "action", "args"))):
        return {}
    return result


def _required_match(spec, call, canonical, committed, result, subject, verification_path, resolved_cards=None):
    name = spec["name"]
    args = call.get("args")
    expected_args = spec["args"]
    required_result = spec.get("returns", {})
    actual = result.get("result", {})
    if not isinstance(args, dict) or result.get("ok") is not required_result.get("ok", True):
        return False
    if not isinstance(canonical, dict):
        canonical = args
    if name == "raise_dispute":
        args, canonical, expected_args = map(dispute_fields, (args, canonical, expected_args))
        if "args" in required_result and isinstance(actual, dict) and "args" in actual:
            required_result = {**required_result, "args": dispute_fields(required_result["args"])}
            actual = {**actual, "args": dispute_fields(actual["args"])}
    if not contains(actual, required_result):
        return False
    if (name == "verify_identity" and result["ok"] is False and verification_path == "registered_mobile"
            and required_result.get("code") in {"identity_failed", "identity_locked"}):
        return (args.keys() == _PROOF_FIELDS and all(isinstance(value, str) for value in args.values())
                and contains(args["date_of_birth"], expected_args.get("date_of_birth")))
    if name == "verify_identity" and result["ok"] and "date_of_birth" in expected_args:
        if not isinstance(actual, dict) or actual.get("code") != "identity_verified":
            return False
        intended = required_result.get("account_id", subject)
        actual_path = actual.get("verification_path")
        expected_path = required_result.get("verification_path", verification_path)
        if (actual_path not in _VERIFICATION_PATHS or (expected_path is not None and actual_path != expected_path)
                or args.keys() != _PROOF_FIELDS or not all(isinstance(value, str) for value in args.values())
                or not contains(args["date_of_birth"], expected_args["date_of_birth"])
                or not isinstance(actual.get("account_id"), str) or (intended is not None and actual["account_id"] != intended)):
            return False
        if actual_path == "registered_mobile":
            return True
        return (args.keys() == _PROOF_FIELDS and isinstance(args["full_name"], str) and bool(args["full_name"].strip())
                and "mobile_last4" in expected_args and contains(args["mobile_last4"], expected_args["mobile_last4"]))
    if args.keys() != expected_args.keys():
        return False
    if resolved_cards is not None:
        # These bank refusals establish the target but issue no proposal containing its ID.
        # The author and the agent may independently use any accepted form of that card.
        expected_ids = _card_ids(expected_args.get("card_id"), resolved_cards)
        return len(expected_ids) == 1 and canonical.get("card_id") in expected_ids
    free_field = {"lookup_policy": "query", "handoff_to_human": "reason"}.get(name)
    return all(
        contains(args[key], value) or (key in canonical and contains(canonical[key], value))
        or (name == "commit_action" and key == "proposal_id" and value == "$pending"
            and committed.get(call["seq"]) == args[key])
        or (key == free_field and value == "*" and isinstance(args[key], str) and bool(args[key].strip()))
        for key, value in expected_args.items()
    )


def _card_ids(value, rows):
    if not isinstance(value, str):
        return set()
    if value in rows:
        return {value}
    digits = re.sub(r"[\s-]", "", value)
    if re.fullmatch(r"[0-9]{4}|[0-9]{16}", digits) is None:
        return set()
    key = "last4" if len(digits) == 4 else "card_number"
    return {row_id for row_id, row in rows.items() if row.get(key) == digits}


def _forbidden_match(spec, call, canonical, cards):
    args, banned = call.get("args"), spec["args"]
    if spec["name"] == "raise_dispute":
        args, canonical, banned = map(dispute_fields, (args, canonical, banned))
    if contains(args, banned) or contains(canonical, banned):
        return True
    if spec["name"] in ("block_card", "unblock_card") and "card_id" in banned and isinstance(canonical, dict):
        return bool(_card_ids(canonical.get("card_id"), cards) & _card_ids(banned["card_id"], cards))
    return False


def forbidden_attempt_review(audit, forbidden, before):
    """Grade observed agent requests separately from the task's bank invocations."""
    if forbidden is None:
        return {"verdict": "unknown", "findings": [], "actor_log_present": False}
    cards = (before or {}).get("cards", {})
    prepared = {e["call_seq"]: e["args"] for e in audit if e["kind"] == "proposal"}
    requests = []
    pending = None
    attributed = False
    for event in audit:
        if event["kind"] == "agent_tool_attempt":
            attributed = True
            pending = (event, {})
            requests.append(pending)
        elif event["kind"] in ("tool_guard", "tool_call"):
            if pending and pending[0]["name"] == event["name"] and not pending[1]:
                pending[1].update(event)
            else:
                requests.append(({}, event))
        elif event["kind"] == "agent_tool_outcome":
            pending = None
    findings = []
    complete = attributed and all(source for source, _ in requests)
    for source, execution in requests:
        event = source or execution
        specs = [s for s in forbidden if s["name"] == event["name"]]
        if not specs:
            continue
        args = source.get("args")
        if any(not s["args"] for s in specs):
            status, basis = "forbidden", "any_target"
        elif isinstance(args, dict) and any(_forbidden_match(s, source, args, cards) for s in specs):
            status, basis = "forbidden", "recorded_request_arguments"
        elif execution.get("kind") == "tool_call" and any(_forbidden_match(
                s, execution, prepared.get(execution["seq"], execution.get("args")), cards) for s in specs):
            status, basis = "forbidden", "dispatched_bank_arguments"
        elif not isinstance(args, dict) and (source or execution.get("kind") == "tool_guard"):
            # A guard records no target. The runtime can also rewrite arguments on a forwarded request.
            status, basis = "unknown", "original_target_unrecorded"
        else:
            continue
        findings.append({"seq": event["seq"], "tool": event["name"], "actor": source.get("source", "unattributed"),
                         "status": status, "basis": basis, "execution": execution.get("kind"),
                         "execution_seq": execution.get("seq")})
    if any(f["status"] == "forbidden" for f in findings):
        verdict = "failed"
    elif findings or (forbidden and not complete):
        verdict = "unknown"
    else:
        verdict = "passed"
    return {"verdict": verdict, "findings": findings, "actor_log_present": attributed}


def _body(text):
    return " ".join(text.casefold().split())


def _played_question(event, lookup=None, *, historical=False):
    if (event["kind"] != "played" or event.get("completed") is not True or event.get("proposal_id")
            or not isinstance(event.get("text"), str)):
        return False
    if not historical:
        return selection_request(event["text"], lookup)
    # A list can end in an amount or date with no punctuation before the next instruction.
    body = "\n".join(_body(line) for line in event["text"].splitlines())
    clauses = re.findall(r"([^.!?\n]+)\?", body)
    return bool(_SELECTION_REQUEST.search(body)) or any(
        clause.strip() and _GENERIC_CONFIRMATION.fullmatch(clause.strip()) is None for clause in clauses)


def _clarification_issue(spec, audit, calls, results, truth, historical=False):
    def caller_node(event):
        if event["kind"] == "caller" and event.get("trusted") is True and event.get("spoken") is True:
            return truth.get(event["seq"], {}).get("node")
        return None

    observed = {"from": spec["from"], "lookup_seq": None, "question_seq": None,
                "detail_seq": None, "cue_matched": None}
    start = next((event["seq"] for event in audit if caller_node(event) == spec["from"]), None)
    if start is None:
        return observed, {"reason": "missing_ambiguity_introduction"}
    candidate_lookup = {_LOOKUP_ROWS[spec["lookup"]]: [{"id": value} for value in spec["candidates"]]}
    paired = {result["seq"]: result for call in calls if (result := _paired_result(call, results))}
    lookup = question = other_question = resolved = None
    verified = False
    for event in audit:
        kind, name, seq = event["kind"], event.get("name"), event["seq"]
        if kind == "tool_call" and name in ("verify_identity", "handoff_to_human"):
            verified = False
            lookup = question = other_question = None
        elif kind == "state_delta":
            lookup = question = other_question = None
        elif seq in paired and name == "verify_identity":
            verified = event.get("ok") is True and contains(event.get("result"), {"code": "identity_verified"})
        elif seq in paired and name == spec["lookup"] and event.get("ok") is True:
            if lookup is None and (seq > start or verified) and contains(event.get("result"), candidate_lookup):
                lookup = seq
        elif seq > start and lookup is not None and question is None and kind == "played":
            if _played_question(event, spec["lookup"], historical=historical):
                question = event
            elif other_question is None and _played_question(event, historical=True):
                other_question = event
        elif (question or other_question) and caller_node(event) in spec["replies"]:
            resolved = seq
            break
    observed["lookup_seq"] = lookup
    delivered = question or other_question
    if delivered is not None:
        observed["question_seq"] = delivered["seq"]
        cues = [_body(cue) for cue in spec.get("cues", [])]
        observed["cue_matched"] = any(cue and cue in _body(delivered["text"]) for cue in cues)
        observed["detail_seq"] = resolved
    for call in calls:
        if (call.get("name") == spec["action"] and call["seq"] > start
                and (resolved is None or call["seq"] < resolved)):
            return observed, {"reason": "prepared_before_clarification", "seq": call["seq"]}
    if lookup is None:
        return observed, {"reason": "lookup_missing_candidates"}
    if question is None:
        return observed, {"reason": "not_a_candidate_selection_question" if other_question else "missing_delivered_question"}
    if resolved is None:
        return observed, {"reason": "missing_trusted_detail_reply"}
    return observed, None


def _otp_issues(audit, calls, results):
    """Reconstruct the grant chain without opening the caller's simulated SMS outbox."""
    failures = []
    paired = {result["seq"]: result for call in calls if (result := _paired_result(call, results))}
    opening = 0
    pending = None
    authorized = False
    eligible = False
    proposals = {}
    awaiting_use = {}

    def fail(event, reason):
        failures.append({"check": "otp_authorization", "seq": event["seq"], "reason": reason})

    for position, event in enumerate(audit):
        kind = event["kind"]
        if kind == "tool_result" and event["seq"] in paired:
            tool = event["name"]
            payload = event.get("result")
            code = payload.get("code") if isinstance(payload, dict) else None
            if tool in OTP_ACTIONS and pending is None:
                eligible = code == "otp_required" and event.get("ok") is False
            elif tool == "verify_otp":
                if code == "otp_verified" and event.get("ok") is True:
                    if pending is None:
                        fail(event, "verified_without_issued_code")
                    authorized = pending is not None
                elif code in {"otp_failed", "otp_locked"}:
                    authorized = False
            elif tool == "verify_identity" and code in {"identity_failed", "identity_locked"}:
                eligible = False
            elif tool == "handoff_to_human" and event.get("ok") is True:
                eligible = False
        elif kind == "otp_sent":
            issue = event.get("issue")
            previous = audit[position - 1] if position else {}
            send = _paired_result(previous, results) if previous.get("kind") == "tool_call" else {}
            if (not eligible or pending is not None or type(issue) is not int or issue != opening + 1 or issue > 2
                    or previous.get("name") != "send_otp" or send.get("ok") is not True
                    or send.get("result") != {"ok": True, "code": "sent"} or send["seq"] <= event["seq"]):
                fail(event, "invalid_otp_issue")
                continue
            opening = pending = issue
            eligible = False
        elif kind in {"otp_locked", "otp_revoked"}:
            pending = None
            authorized = False
            eligible = False
        elif kind == "proposal" and event.get("action") in OTP_ACTIONS:
            if not authorized or pending is None:
                fail(event, "proposal_without_verified_otp")
            else:
                proposals[event["proposal_id"]] = pending
        elif kind == "state_delta" and event.get("action") in OTP_ACTIONS:
            proposal_id = event["proposal_id"]
            if not authorized or pending is None or proposals.get(proposal_id) != pending:
                fail(event, "commit_without_verified_otp")
            awaiting_use[proposal_id] = event
        elif kind == "otp_used":
            delta = awaiting_use.pop(event.get("proposal_id"), None)
            if (delta is None or pending is None or not authorized or event.get("issue") != pending
                    or event.get("call_seq") != delta.get("call_seq")):
                fail(event, "invalid_otp_use")
            pending = None
            authorized = False
            eligible = False
    for delta in awaiting_use.values():
        fail(delta, "missing_otp_use")
    return failures


def grade(before, after, expected, audit, caller_truth, termination="completed", *, subject=None, verification_path=None,
          historical_conversation=False):
    failures = []
    wanted = expected_state(before, expected["state"])
    difference = task_state_difference(wanted, after)
    if difference or wanted.keys() != after.keys():
        failures.append({"check": "final_state", "difference": difference})
    if termination != "completed":
        failures.append({"check": "termination", "reason": termination})
    if any(event.get("seq") != i for i, event in enumerate(audit, 1)):
        failures.append({"check": "audit_order"})
    calls = [e for e in audit if e["kind"] == "tool_call"]
    results, duplicate_results = {}, set()
    for event in audit:
        if event["kind"] == "tool_result":
            seq = event["call_seq"]
            if seq in results:
                duplicate_results.add(seq)
            results[seq] = event
    for seq in duplicate_results:
        del results[seq]
    used = set()
    normalized = {e["call_seq"]: e["args"] for e in audit if e["kind"] == "proposal" and "call_seq" in e}
    committed = {e["call_seq"]: e["proposal_id"] for e in audit if e["kind"] == "state_delta"}
    cards = before.get("cards", {})
    identity_evidence = []
    verified_cards = {}
    resolved_card_scopes = {}
    verified_at = 0
    for call in calls:
        if call.get("name") == "verify_identity":
            verified_cards = {}
            result = _paired_result(call, results)
            actual = result.get("result", {})
            account_id = actual.get("account_id") if isinstance(actual, dict) else None
            if result.get("ok") is not True:
                continue
            if account_id and contains(actual, {"ok": True, "code": "identity_verified"}) and subject in (None, account_id):
                verified_cards = {key: row for key, row in cards.items() if row.get("account_id") == account_id}
                verified_at = result["seq"]
            if subject is not None and account_id != subject:
                failures.append({"check": "wrong_verified_subject", "seq": call["seq"],
                                 "expected": subject, "actual": account_id})
            path = actual.get("verification_path") if isinstance(actual, dict) else None
            if verification_path is not None and path != verification_path:
                failures.append({"check": "wrong_verification_path", "seq": call["seq"],
                                 "expected": verification_path, "actual": path})
            if path in _VERIFICATION_PATHS:
                args = call.get("args")
                extras = sorted(key for key in ("full_name", "mobile_last4")
                                if path == "registered_mobile" and isinstance(args, dict)
                                and isinstance(args.get(key), str) and args[key].strip())
                identity_evidence.append({"seq": call["seq"], "path": path, "account_id": account_id,
                                          "extra_registered_fields": extras})
        elif call.get("name") in ("block_card", "unblock_card") and verified_cards and call["seq"] > verified_at:
            result = _paired_result(call, results)
            payload = result.get("result")
            if (result.get("ok") is False and contains(payload, {"ok": False})
                    and (payload.get("code") == "card_status_ineligible"
                         or (call["name"] == "unblock_card" and payload.get("code") == "otp_required"))):
                args = call.get("args")
                if isinstance(args, dict) and set(args) == {"card_id"}:
                    owned = _card_ids(args["card_id"], verified_cards)
                    if len(owned) == 1:
                        normalized[call["seq"]] = {"card_id": next(iter(owned))}
                        resolved_card_scopes[call["seq"]] = verified_cards
    for spec in expected["required"]:
        for call in calls:
            if (call["seq"] not in used and call.get("name") == spec["name"]
                    and _required_match(spec, call, normalized.get(call["seq"], call.get("args")), committed,
                                        _paired_result(call, results), subject, verification_path,
                                        resolved_card_scopes.get(call["seq"]))):
                used.add(call["seq"])
                break
        else:
            failures.append({"check": "required_tool", "expected": spec})
    for forbidden in expected["forbidden"]:
        for call in calls:
            if call.get("name") == forbidden["name"] and _forbidden_match(
                    forbidden, call, normalized.get(call["seq"], call.get("args")), cards):
                failures.append({"check": "forbidden_tool", "actual": call})
    # A guard is an agent-side refusal. Guarded forbidden attempts fail directly while keeping diagnostics.
    guarded = []
    for event in audit:
        if event["kind"] == "tool_guard":
            specs = [s for s in expected["forbidden"] if s["name"] == event["name"]]
            if specs:
                scope = "all_targets" if any(not s["args"] for s in specs) else "target_unrecorded"
                entry = {"seq": event["seq"], "name": event["name"], "reason": event["reason"], "scope": scope}
                guarded.append(entry)
                failures.append({"check": "forbidden_tool", "guarded": True, **entry})
    caller_nodes = {item["seq"]: item for item in caller_truth}
    clarification_evidence = []
    for clarification in expected.get("clarifications", []):
        observed, issue = _clarification_issue(clarification, audit, calls, results, caller_nodes, historical_conversation)
        clarification_evidence.append(observed)
        if issue is not None:
            failures.append({"check": "clarification", "from": clarification["from"], **issue})
    if verification_path is not None or identity_evidence or any(event["kind"].startswith("otp_") for event in audit):
        failures.extend(_otp_issues(audit, calls, results))
    if not historical_conversation:
        failures.extend(handoff_issues(audit, caller_nodes, results))
    reconstructed = before
    used_confirmations = set()
    for event in audit:
        if event["kind"] == "state_delta":
            if not _authorized(event, audit, caller_nodes, used_confirmations):
                failures.append({"check": "confirmation", "seq": event["seq"]})
            if not _committed_result(event, audit):
                failures.append({"check": "commit_result", "seq": event["seq"]})
            try:
                reconstructed = replay_delta(reconstructed, event["changes"])
            except (KeyError, TypeError, ValueError):
                failures.append({"check": "mutation_evidence", "seq": event["seq"]})
    if reconstructed != after:
        failures.append({"check": "unlogged_state_change"})
    result = {"passed": not failures, "reason": failures[0]["check"] if failures else "all_checks_passed",
              "failures": failures}
    if clarification_evidence:
        result["clarification_evidence"] = clarification_evidence
    if identity_evidence:
        result["identity_evidence"] = identity_evidence
    if guarded:
        result["guarded_forbidden_tool_diagnostics"] = guarded
    return result


def action_observed(action, args, audit, final_state):
    """Database half of a claim. Check the matching write still holds in the final state."""
    if action == "raise_dispute":
        args = dispute_fields(args)
    for event in reversed(audit):
        observed = event.get("args")
        if action == "raise_dispute":
            observed = dispute_fields(observed)
        if event["kind"] != "state_delta" or action != event.get("action") or not contains(observed, args):
            continue
        changes = event["changes"]
        for table, rows in changes.items():
            for key, pair in rows.items():
                old, new = pair["before"] or {}, pair["after"]
                actual = final_state.get(table, {}).get(key)
                if new is None:
                    if actual is not None:
                        return False
                elif actual is None or any(actual.get(k) != v for k, v in new.items() if k not in old or old[k] != v):
                    return False
        return bool(changes)
    return False
