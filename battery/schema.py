"""Public scenario vocabulary and format validation."""

import re
import reprlib
from pathlib import Path

import yaml

from bank.tools import ARGUMENT_TYPES


BARGE_TIMINGS = ("early", "middle", "final_500ms", "after_end")
TYPES = ("single", "multi", "policy", "refusal", "correction", "barge", "hinglish")
DEV_MIX = dict(zip(TYPES, (42, 21, 18, 17, 14, 14, 14)))
EXTERNAL_MIX = dict(zip(TYPES, (18, 9, 7, 8, 6, 6, 6)))
INTENTS = {"request", "identify", "details", "confirm", "deny", "amend", "cancel", "policy", "other","otp"}
ARGUMENTS = {tool: set(fields) for tool, fields in ARGUMENT_TYPES.items()}
LOOKUPS = {"list_cards": ("cards", {"block_card", "unblock_card"}),
           "list_purchases": ("purchases", {"raise_dispute", "convert_to_emi"}),
           "list_emi_plans": ("plans", {"foreclose_emi"})}
REFERENCE_QUOTAS = {"dev": 21, "heldout": 9}
CLARIFICATION_MINIMUM = {"dev": 14, "heldout": 6}
_WRITTEN_STATEMENT = re.compile(r"\b(?:TX|EMI|CARD)-C[0-9]{3}-[A-Z0-9]+\b|(?<!\d)(?:[0-9][ -]?){15}[0-9](?!\d)", re.I)


class FormatError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in seen:
                mark = key_node.start_mark
                where = f"line {mark.line + 1}, column {mark.column + 1}"
                if not isinstance(key_node, yaml.ScalarNode):
                    raise FormatError(f"Expected a string mapping key at {where}.")
                spelling = reprlib.repr(key_node.value)
                if not isinstance(key, str):
                    raise FormatError(f"Mapping key {spelling} at {where} must be a string. Quote the key.")
                raise FormatError(f"Duplicate mapping key {spelling} at {where}.")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def require(test, message):
    if not test:
        raise FormatError(message)


def keys(value, required, optional=()):
    require(isinstance(value, dict), "Expected a mapping")
    require(set(required) <= value.keys() <= set(required) | set(optional), "Unknown or missing fields")


def check_tool(item, *, forbidden=False, returns=False):
    keys(item, {"name", "args"}, {"returns"} if returns else set())
    name, args = item["name"], item["args"]
    require(isinstance(name, str) and name in ARGUMENTS, "Unknown tool")
    require(isinstance(args, dict), "Expected tool argument map")
    require(set(args) <= ARGUMENTS[name] if forbidden else set(args) == ARGUMENTS[name],
            "Incorrect tool argument fields")
    for arg, value in args.items():
        require(type(value) is (int if ARGUMENT_TYPES[name][arg] == "integer" else str), "Incorrect tool argument type")
    if "returns" in item:
        require(isinstance(item["returns"], dict), "Invalid result matcher")
    if "*" in args.values():
        match = item.get("returns", {})
        allow = (returns and ((name == "lookup_policy" and args["query"] == "*" and
                 any(isinstance(doc, dict) and doc.get("doc_id") for doc in match.get("documents", []))) or
                 (name == "handoff_to_human" and args["reason"] == "*" and match.get("code") == "handoff_queued")))
        require(allow, "Free-form wildcard needs a policy document or handoff result assertion")


def check_clarifications(checks, nodes):
    require(isinstance(checks, list), "Invalid clarification checks")
    for check in checks:
        keys(check, {"from", "replies", "lookup", "action", "candidates", "cues"})
        start, lookup = check["from"], check["lookup"]
        require(isinstance(start, str) and start in nodes and isinstance(lookup, str) and lookup in LOOKUPS,
                "Clarification must name a caller node and discovery tool")
        require(isinstance(check["action"], str) and check["action"] in LOOKUPS[lookup][1],
                "Clarification preparation does not match its discovery tool")
        for field, minimum in (("replies", 2), ("candidates", 2), ("cues", 1)):
            values = check[field]
            require(isinstance(values, list) and len(values) >= minimum and
                    all(isinstance(v, str) and v.strip() for v in values) and len(set(values)) == len(values),
                    f"Invalid or duplicated clarification {field}")
        origin = nodes[start]
        fallback = origin.get("next")
        branch_targets = {b["goto"] for b in origin.get("branches", [])}
        replies = set(check["replies"])
        require(fallback in replies and bool((replies - {fallback}) & branch_targets) and
                replies <= branch_targets | {fallback} and all(nodes[r]["intent"] == "details" for r in replies),
                "Give the ambiguous request a likely detail branch and a distinct detail fallback")


def resolution_errors(pack, split):
    """Check split-wide assignment after individual scripts pass structural validation."""
    statements = sum(s["reference_mode"] == "statement" for s in pack)
    ambiguities = [s["expected"]["clarifications"] for s in pack if s["expected"].get("clarifications")]
    errors = []
    if statements != REFERENCE_QUOTAS[split]:
        errors.append(f"Expected {REFERENCE_QUOTAS[split]} statement-reference callers, found {statements}.")
    if len(ambiguities) < CLARIFICATION_MINIMUM[split]:
        errors.append(f"Expected at least {CLARIFICATION_MINIMUM[split]} ambiguous callers, found {len(ambiguities)}.")
    missing = LOOKUPS.keys() - {c["lookup"] for checks in ambiguities for c in checks}
    if missing:
        errors.append("Missing ambiguity coverage for " + ", ".join(sorted(missing)) + ".")
    from battery.truth import coverage_errors, verified_hard_names
    tags = verified_hard_names(Path(__file__).resolve().parents[1]/"bank/name_tags.json")
    errors.extend(coverage_errors(pack,split,tags))
    return errors


def validate(data):
    keys(data, {"schema", "id", "split", "type", "subject", "calling_from", "language", "reference_mode", "start", "nodes", "expected"}, {"seed"})
    require(type(data["schema"]) is int and data["schema"] == 2, "Expected natural-caller schema 2")
    require(data["reference_mode"] in {"natural", "statement"}, "Invalid reference mode")
    require(isinstance(data["id"], str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", data["id"]), "Invalid scenario id")
    require(data["split"] in {"smoke", "dev", "heldout"} and data["type"] in TYPES, "Invalid split or type")
    require(data["language"] in {"en", "hi-en"}, "Invalid language")
    require(isinstance(data["subject"], str) and re.fullmatch(r"C0(?:0[1-9]|[1-4][0-9]|50)", data["subject"]), "Invalid subject")
    require(data["calling_from"] in ("registered","other"),"Invalid calling_from")
    require(data["type"]!="hinglish" or data["language"]=="hi-en","Hinglish caller must use hi-en")
    require(type(data.get("seed", 1)) is int and data.get("seed", 1) == 1, "Unsupported bank fixture seed")
    nodes = data["nodes"]
    require(isinstance(nodes, dict) and 1 <= len(nodes) <= 40 and data["start"] in nodes, "Invalid caller graph")
    require(all(isinstance(key, str) and not key.startswith("__caller_") for key in nodes), "Reserved caller node ID")
    require(isinstance(nodes[data["start"]], dict) and nodes[data["start"]].get("intent") != "confirm", "Confirmation cannot open a call")
    for node in nodes.values():
        keys(node, {"say", "intent"}, {"control", "reply", "branches", "next", "offset_ms", "barge_timing",
                                       "expects", "repeat_request","references","repeat_references","phone_access",
                                       "otp_issue","without_otp_request"})
        require(isinstance(node["say"], str) and 0 < len(node["say"].strip()) <= 1600, "Invalid caller text")
        require(node["intent"] in INTENTS, "Invalid caller intent")
        require("reply" not in node or isinstance(node["reply"], str), "Invalid oracle reply")
        if "expects" in node:
            require(node["intent"] == "confirm" and isinstance(node["expects"], list) and bool(node["expects"])
                    and all(isinstance(part, str) and part.strip() for part in node["expects"]), "Invalid expected phrases")
        if "repeat_request" in node:
            require(node["intent"] in ("otp","confirm") and isinstance(node["repeat_request"], str)
                    and 0 < len(node["repeat_request"].strip()) <= 1600, "Invalid repeated request")
        if "without_otp_request" in node:
            require(node["intent"]=="confirm" and isinstance(node["without_otp_request"],str)
                    and 0<len(node["without_otp_request"].strip())<=1600,"Invalid code-free request")
        if data["reference_mode"] == "natural":
            require(not any(_WRITTEN_STATEMENT.search(node[key]) for key in ("say", "repeat_request","without_otp_request") if key in node),
                    "Spoken statement reference in a natural case")
        if "offset_ms" in node:
            require(type(node["offset_ms"]) is int and 0 < node["offset_ms"] <= 6000, "Invalid audio offset")
        if "barge_timing" in node:
            require(node["barge_timing"] in BARGE_TIMINGS and "offset_ms" not in node, "Invalid barge timing")
        require("next" not in node or node["next"] in nodes, "Missing fallback destination")
        require(isinstance(node.get("branches", []), list), "Invalid branches")
        for edge in node.get("branches", []):
            keys(edge, {"contains", "goto"})
            require(isinstance(edge["contains"], str) and bool(edge["contains"].strip()) and edge["goto"] in nodes,
                    "Invalid branch")
        require(isinstance(node.get("control", []), list), "Invalid oracle steps")
        for op in node.get("control", []):
            check_tool(op)
    timed = {key for key, node in nodes.items() if "offset_ms" in node or "barge_timing" in node}
    require(data["start"] not in timed and all(nodes[key]["intent"] != "confirm" for key in timed),
            "Only later non-confirming caller nodes can be timed")
    for node in nodes.values():
        if node.get("branches"):
            require(node.get("next") not in timed and all(edge["goto"] not in timed for edge in node["branches"]),
                    "Timed caller nodes require an unconditional incoming edge")
    reached, stack = set(), [data["start"]]
    while stack:
        key = stack.pop()
        if key in reached:
            continue
        reached.add(key)
        item = nodes[key]
        stack.extend(edge["goto"] for edge in item.get("branches", []))
        if "next" in item:
            stack.append(item["next"])
    require(reached == nodes.keys(), "Unreachable caller node")
    require(any("next" not in node for node in nodes.values()), "Graph has no terminal fallback")
    exp = data["expected"]
    keys(exp, {"state", "required", "forbidden"}, {"clarifications"})
    check_clarifications(exp.get("clarifications", []), nodes)
    require(isinstance(exp["state"], dict), "Invalid expected state")
    require(exp["state"].keys() <= {"accounts", "cards", "transactions", "emis", "disputes"}, "Unknown state table")
    for rows in exp["state"].values():
        require(isinstance(rows, dict) and bool(rows), "Empty table delta")
        for row in rows.values():
            require(row is None or isinstance(row, dict) and bool(row), "Invalid expected row")
    for key in ("required", "forbidden"):
        require(isinstance(exp[key], list), "Invalid tool checks")
        for item in exp[key]:
            check_tool(item, forbidden=key == "forbidden", returns=key == "required")
    from bank.otp import CodebookUnavailable
    from battery.otp_script import expand_otp_macros
    from battery.truth import validate_truth
    try:
        data = expand_otp_macros(data)
        validate_truth(data)
    except CodebookUnavailable as error:
        raise FormatError("Spoken OTP fixtures need the approved measured codebook") from error
    return data
