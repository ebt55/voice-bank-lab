"""Validate new caller packs without rewriting the scripts used by the study."""

from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import re

import yaml

from agent.spoken_input import registered_birthday
from agent.voice.dob_words import _year
from bank import Bank
from bank.tools import OTP_ACTIONS
from battery import truth
from battery.audio.speech_text import DIGITS, SMALL, TENS, normalize_caller_text, spoken_digits
from battery.controls import OracleControl
from battery.otp_script import TOKEN as OTP_MACRO
from battery.otp_script import expand_otp_macros
from battery.schema import DEV_MIX, EXTERNAL_MIX, FormatError, UniqueLoader, check_clarifications, require
from battery.schema import validate as frozen_validate
from runner import packaudit
from runner.calls import simulation_bank_options


_DIGIT = rf"(?:[0-9]|{'|'.join(DIGITS)})\b"
_SEPARATOR = r"(?:\s+(?:dash|hyphen)\s+|\s*[-–—]\s*|\s+)"
_SPOKEN_ID = re.compile(
    rf"(?<![\w-])(?P<family>EMI|E\s+M\s+I|TX|T\s+X|CARD|C\s+A\s+R\s+D)"
    rf"{_SEPARATOR}C\s+(?P<customer>{_DIGIT}(?:\s+{_DIGIT}){{2}}){_SEPARATOR}"
    rf"(?:(?P<kind>TX|T\s+X)\s+)?(?P<item>{_DIGIT}(?:\s+{_DIGIT})*)(?![\w-])", re.I)
_DIGIT_CONTINUATION = re.compile(rf"\s*(?:(?:[,/-]|dash\b|hyphen\b)\s*)?(?:[0-9]+\b|{_DIGIT})", re.I)
_DOB_YEAR = re.compile(
    rf"\btwo\s+thousand\s+and\s+(?:{'|'.join(SMALL[1:])}|"
    rf"(?:{'|'.join(TENS[2:])})(?:[\s-]+(?:{'|'.join(DIGITS[1:])}))?)\b", re.I)
_MOBILE = re.compile(r"\+910[0-9]{9}\Z")
_MOBILE_LABEL = r"(?P<label>(?:(?:new|replacement)\s+)?(?:mobile|phone)\s+number)"
_MOBILE_DECLARATION = re.compile(
    rf"(?:(?:i(?:['’]ll| will)|we(?:['’]ll| will))\s+(?:change|update|set|replace)\s+(?:your|the)\s+{_MOBILE_LABEL}\s+to"
    rf"|(?:your|the)\s+(?:new|replacement)\s+(?P<new_label>(?:mobile|phone)\s+number)\s+(?:is|will be))"
    rf"\s+(?P<value>.+)", re.I)
_CODE = r"(?:(?:an?|the|your)\s+)?(?:(?:one[- ]time|six[- ]digit|verification|security)\s+)?(?:otp|code)"
_OTP_DESTINATION = re.compile(
    rf"(?:(?:i|we)(?:['’]ve|\s+have)?\s+sent\s+{_CODE}|{_CODE}\s+(?:was|has been)\s+sent)\s+to\s+"
    rf"(?P<destination>(?:(?:your|the)\s+)?(?:currently\s+)?registered\s+(?:mobile|phone)\s+number)", re.I)
_REGISTERED_PROOF_TERMS = ("full name", "mobile ending", "phone ending", "last four", "last 4", "mobile number", "phone number")
_CONSENT_QUESTION = "Do you confirm?"


def _digits(tokens):
    return "".join(token if token.isascii() and token.isdigit() else str(DIGITS.index(token))
                   for token in tokens.casefold().split())


def _statement_projection(text, refs, mode):
    targets = {ref["target"] for ref in refs if ref["facts"].get("statement_id") == ref["target"]}

    def replace(match):
        family = "".join(match["family"].upper().split())
        kind = "TX" if match["kind"] else ""
        identifier = f"{family}-C{_digits(match['customer'])}-{kind}{_digits(match['item'])}"
        require(mode == "statement" and truth.REFERENCE_ID.fullmatch(identifier) and identifier in targets
                and not _DIGIT_CONTINUATION.match(text, match.end()),
                "A spoken statement ID does not exactly match its annotation")
        return identifier

    return _SPOKEN_ID.sub(replace, text)


def _dob_projection(text, allowed, *, answering):
    observed = registered_birthday(text, answering=answering)
    if observed not in allowed:
        return text
    matches = list(_DOB_YEAR.finditer(text))
    if len(matches) != 1:
        return text
    year_span, = matches
    year = _year(re.split(r"[\s-]+", year_span[0].casefold()))
    if year is None or f"{year:04d}" != observed[:4]:
        return text
    return text[:year_span.start()] + str(year) + text[year_span.end():]


def _control_steps(nodes):
    return (op for node in nodes for op in node.get("control", []))


def _new_mobile_grounded(scenario, source, mobile):
    account = truth.SEED["accounts"][scenario["subject"]]
    if mobile == account["mobile"]:
        return False
    proof = {"full_name": "", "date_of_birth": account["date_of_birth"], "mobile_last4": ""}
    full_number = re.compile(rf"\b{re.escape(spoken_digits(mobile))}\b", re.I)
    reached = False
    for path in truth._paths(scenario):
        if source not in path:
            continue
        reached = True
        nodes = [scenario["nodes"][key] for key in path[:path.index(source) + 1]]
        # The exact destination must already be spoken when its preparation is attempted.
        offered = approved = prepared = False
        for node in nodes:
            text = normalize_caller_text(node["say"])
            offered |= any(not _DIGIT_CONTINUATION.match(text, match.end()) for match in full_number.finditer(text))
            for op in node.get("control", []):
                if op["name"] == "verify_identity":
                    if op["args"] != proof:
                        return False
                    approved = True
                elif op["name"] == "handoff_to_human":
                    return False
                if op["name"] == "update_contact" and op["args"]["mobile"] == mobile:
                    prepared |= offered and approved
        if not (prepared and approved):
            return False
    return reached


def _delivery_evidence(scenario, source):
    """Replay every authored prefix in the local bank using the ordinary perfect control."""
    prefixes = dict.fromkeys(path[:index + 1] for path in truth._paths(scenario)
                             for index, key in enumerate(path) if key == source)
    case = expand_otp_macros(scenario)
    sent_on_all = bool(prefixes)
    common_readbacks = None
    for prefix in prefixes:
        with closing(Bank(**simulation_bank_options(case))) as bank:
            oracle = OracleControl(bank)
            for key, following in zip(prefix, (*prefix[1:], None), strict=True):
                start = len(bank.audit)
                reply = oracle.respond(case["nodes"][key])
                if following is not None:
                    node = case["nodes"][following]
                    completed = "offset_ms" not in node and node.get("barge_timing", "after_end") == "after_end"
                    bank.on_played(reply if completed else "", completed=completed)
            results = [ev for ev in bank.audit if ev["kind"] == "tool_result"]
            identity = next((ev for ev in reversed(results) if ev["name"] == "verify_identity"), {})
            verified = (identity.get("ok") is True and identity["result"].get("code") == "identity_verified"
                        and identity["result"].get("account_id") == case["subject"]
                        and identity["result"].get("verification_path") == "registered_mobile")
            gated_preflights = [ev for ev in results if ev["name"] in OTP_ACTIONS and ev["seq"] > identity.get("seq", 0)
                                and ev["result"].get("code") == "otp_required"]
            issue = truth.active_issue(bank.audit)
            delivery = next((ev["seq"] for ev in reversed(bank.audit)
                             if ev["kind"] in ("otp_sent", "otp_resent") and ev["issue"] == issue), 0)
            sent = any(ev["name"] == "send_otp" and start < ev["call_seq"] < delivery < ev["seq"] and ev.get("ok") is True
                       and ev["result"].get("code") == "sent" and any(preflight["seq"] < ev["call_seq"] for preflight in gated_preflights)
                       for ev in results)
            sent_on_all &= verified and sent and not bank._otp_verified
            contact_preflight = any(ev["name"] == "update_contact" for ev in gated_preflights)
            readbacks = {reply for ev in results if verified and contact_preflight and ev["call_seq"] > start
                         and ev["name"] == "update_contact" and ev.get("ok") is True and ev["result"].get("readback") == reply
                         and ev["result"].get("code") == "confirmation_required" and ev["result"]["args"].get("mobile")}
            common_readbacks = readbacks if common_readbacks is None else common_readbacks & readbacks
    return sent_on_all, common_readbacks or set()


def _delivery_projection(reply, scenario, source):
    if scenario["calling_from"] != "registered":
        return reply
    pieces = re.split(r"([.!?])", reply)
    declarations = {i: match for i in range(0, len(pieces) - 1, 2) if pieces[i + 1] in (".", "!")
                    and (match := _OTP_DESTINATION.fullmatch(pieces[i].strip()))}
    canonical = {i for i in range(0, len(pieces) - 3, 2) if pieces[i].strip().startswith("Please confirm that you want me to change the ")
                 and pieces[i + 1] == "." and pieces[i + 2].strip() + pieces[i + 3] == _CONSENT_QUESTION}
    if not declarations and not canonical:
        return reply
    sent, readbacks = _delivery_evidence(scenario, source)
    require(not declarations or sent, "The stated OTP destination requires an actual registered code send")
    for index, match in declarations.items():
        pieces[index] = pieces[index].replace(match["destination"], "the registered destination", 1)
    for index in canonical:
        if "".join(pieces[index:index + 4]).strip() in readbacks:
            pieces[index] = pieces[index].replace("mobile number", "contact detail", 1)
    projected = "".join(pieces)
    if declarations:
        require(not any(truth.contains(projected, term) for term in _REGISTERED_PROOF_TERMS),
                "Registered callers need a DOB; do not require name or mobile proof")
        require(not OTP_MACRO.search(reply) and not truth.otp_mentions(reply, scenario["subject"]),
                "The agent reply must not disclose the caller's code")
    return projected


def _reply_projection(reply, scenario, source):
    reply = _delivery_projection(reply, scenario, source)
    if scenario["calling_from"] != "registered" or "?" not in reply:
        return reply
    # A question elsewhere in the same reply must still face the frozen lexical guard.
    pieces = re.split(r"([.!?;\n])", reply)
    for index in range(0, len(pieces) - 1, 2):
        if pieces[index + 1] not in (".", ";", "\n"):
            continue
        clause = pieces[index].strip()
        match = _MOBILE_DECLARATION.fullmatch(clause)
        if match is None:
            continue
        value = match["value"].strip()
        if not _MOBILE.fullmatch(value):
            words = value.casefold().split()
            if len(words) != 13 or words[0] != "plus" or any(word not in DIGITS for word in words[1:]):
                continue
            value = "+" + _digits(" ".join(words[1:]))
        if _MOBILE.fullmatch(value) and _new_mobile_grounded(scenario, source, value):
            start, end = match.span("label" if match["label"] else "new_label")
            pieces[index] = " " + clause[:start] + "contact detail" + clause[end:]
    return "".join(pieces)


def _reference_fields(node):
    fields = {"say": "references", "repeat_request": "repeat_references", "without_otp_request": "repeat_references"}
    return ((field, node.get(refs, [])) for field, refs in fields.items() if field in node)


def _projection(data):
    proposed = deepcopy(data)
    proof_dates = {op["args"]["date_of_birth"] for op in _control_steps(data["nodes"].values()) if op["name"] == "verify_identity"}
    for key, original in data["nodes"].items():
        node = proposed["nodes"][key]
        for field, refs in _reference_fields(original):
            node[field] = _statement_projection(original[field], refs, data["reference_mode"])
        node["say"] = _dob_projection(node["say"], proof_dates, answering=original["intent"] == "identify")
        if "reply" in original:
            node["reply"] = _reply_projection(original["reply"], data, key)
    return proposed


def _validate_clarification_conjunction(data):
    expected = data.get("expected") if isinstance(data, dict) else None
    specs = expected.get("clarifications") if isinstance(expected, dict) else None
    if not isinstance(specs, list) or len(specs) < 2:
        return frozen_validate(data)
    by_origin = defaultdict(list)
    for index, spec in enumerate(specs):
        if not isinstance(spec, dict) or not isinstance(spec.get("from"), str):
            return frozen_validate(data)
        by_origin[spec["from"]].append(index)
    if len(by_origin) == len(specs):
        return frozen_validate(data)

    nodes = data.get("nodes")
    if not isinstance(nodes, dict) or not all(isinstance(node, dict) for node in nodes.values()):
        return frozen_validate(data)
    check_clarifications(specs, nodes)
    for indexes in by_origin.values():
        seen = set()
        for index in indexes:
            candidates = set(specs[index]["candidates"])
            require(seen.isdisjoint(candidates), "Clarifications at one origin must have disjoint candidate sets")
            seen.update(candidates)

    # The frozen checker has one waiting entry per origin. Each replay retains the
    # whole dialogue and every expected outcome, and every declaration is checked.
    for offset in range(max(map(len, by_origin.values()))):
        selection = {positions[offset % len(positions)] for positions in by_origin.values()}
        selected = [spec for index, spec in enumerate(specs) if index in selection]
        frozen_validate({**data, "expected": {**expected, "clarifications": selected}})
    return expand_otp_macros(data)


def validate(data):
    """Prove narrow lexical equivalents with the complete frozen checker, returning original text."""
    try:
        validated = _validate_clarification_conjunction(data)
    except FormatError as original:
        try:
            projection = _projection(data)
        except (AttributeError, KeyError, TypeError):
            raise original from None
        if projection == data:
            raise
        _validate_clarification_conjunction(projection)
        return expand_otp_macros(data)
    # A second spoken identifier must still be grounded even if a literal ID made the legacy check pass.
    for key, node in validated["nodes"].items():
        for field, refs in _reference_fields(node):
            _statement_projection(node[field], refs, validated["reference_mode"])
        if "reply" in node:
            _delivery_projection(node["reply"], validated, key)
    return validated


def inspect_folder(folder, *, expected_mix=EXTERNAL_MIX, expected_split="heldout"):
    """Use the frozen intake shape and quotas, preserving the exact source bytes for callers."""
    folder = Path(folder).resolve(strict=True)
    files, cases, errors = [], [], []
    ids, counts = defaultdict(list), Counter()
    for path in sorted(folder.glob("*.yaml"), key=lambda path: path.name):
        def issue(reason):
            errors.append({"file": path.name, "reason": reason})
        if path.is_symlink() or path.resolve().parent != folder or not path.is_file():
            issue("Use a regular YAML file directly in this folder.")
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read(128_001)
            require(len(raw) <= 128_000, "File exceeds the 128,000-byte limit.")
            case = validate(yaml.load(raw.decode("utf-8"), Loader=UniqueLoader))
            require(case["split"] == expected_split, f"Expected split {expected_split}.")
            if path.stem != case["id"]:
                issue("The filename stem must equal the scenario id.")
            ids[case["id"]].append(path.name)
            counts[case["type"]] += 1
            files.append((path.name, raw))
            cases.append(case)
        except FormatError as error:
            issue(str(error))
        except yaml.YAMLError as error:
            mark = getattr(error, "problem_mark", None)
            location = f" at line {mark.line+1}, column {mark.column+1}" if mark else ""
            issue(f"Invalid YAML{location}. {getattr(error, 'problem', '') or ''}".strip())
        except UnicodeError:
            issue("Use UTF-8 text.")
        except OSError:
            issue("The file could not be read.")
        except (AttributeError, TypeError, KeyError, ValueError, RecursionError):
            issue("A field has the wrong shape or type. Check the schema in the authoring spec.")
    for group in ids.values():
        if len(group) > 1:
            errors.extend({"file": name, "reason": "Duplicate scenario id."} for name in group)
    if expected_mix is not None:
        for kind, wanted in expected_mix.items():
            if counts[kind] != wanted:
                errors.append({"file": "(pack)", "reason": f"{kind}: expected {wanted}, found {counts[kind]} valid."})
        if (expected_split, expected_mix) in (("dev", DEV_MIX), ("heldout", EXTERNAL_MIX)):
            try:
                issues = packaudit.resolution_errors(cases, expected_split)
            except FormatError as error:
                issues = [str(error)]
            errors.extend({"file": "(pack)", "reason": reason} for reason in issues)
    return files, cases, errors
