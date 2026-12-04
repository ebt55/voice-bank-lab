"""Regrade every public pilot slot and locate the first different instrumented decision in each pair."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import gzip
import json
from pathlib import Path
import re
import sqlite3

from bank.tools import CHANGING_TOOLS
from runner.calibration import select_cases
from runner.calls import regrade
from battery.scenario import audio_nodes
from runner.matched_input_pilot import ASSIGNMENTS, MODES, ROOT, _verify_audio_sources, enrollment
from runner.paired_profile import PROFILE
from runner.paired_qualification import model_amount
from tools import public_privacy
from tools.live_receipt_funding import check, plan_sha256, read


SIMULATOR_FIELDS = {
    "scenario_id", "scenario_schema", "seed", "subject", "verification_path", "condition", "agent_version", "input_mode",
    "type", "attempt", "termination", "input_reason", "cap_reason", "grade", "audit", "caller_truth", "branches",
    "db_diff", "stages", "expected", "audio_sources",
}
EVIDENCE_NAME = "simulator-records.jsonl.gz"


def _words(text):
    return " ".join(re.findall(r"[^\W_]+", (text or "").casefold()))


def _turns(row):
    truth = {e["seq"]: e for e in row.get("caller_truth", [])}
    events = row.get("audit", [])
    results = {e["call_seq"]: e.get("result", {}) for e in events if e["kind"] == "tool_result"}
    sequence = []
    turn = None
    for e in events:
        kind = e["kind"]
        if kind == "caller":
            source = truth.get(e["seq"], {})
            original = source.get("original_text")
            turn = {"node": source.get("node"), "intent": source.get("intent"), "decisions": [],
                    "source_words_match": _words(original) == _words(e.get("text")) if original is not None else None}
            sequence.append(turn)
        elif turn is not None and kind in {"tool_call", "tool_guard"}:
            result = results.get(e["seq"], {})
            decision = {"tool": e["name"], "result": result.get("code") if kind == "tool_call" else e.get("reason")}
            if e["name"] in (set(CHANGING_TOOLS) | {"verify_identity", "verify_otp"}) and "args" in e:
                decision["arguments_sha256"] = plan_sha256(e["args"])
            turn["decisions"].append(decision)
    return sequence


def _branch_path(row):
    return [{key: e.get(key) for key in ("from", "to", "route")} for e in row.get("branches", [])]


def _decisions_at(turns, index):
    if index >= len(turns):
        return None
    return {k: turns[index][k] for k in ("node", "decisions")}


def first_difference(left, right):
    """Match ordinal caller turns until sources, tool decisions or the caller branch diverge."""
    if not left or not right or any(r["termination"] == "infrastructure" for r in (left, right)):
        return {"kind": "unavailable"}
    a, b = _turns(left), _turns(right)
    ab, bb = _branch_path(left), _branch_path(right)
    for i in range(max(len(a), len(b), len(ab), len(bb))):
        ac, bc = _decisions_at(a, i), _decisions_at(b, i)
        if ac != bc:
            if ac is None or bc is None:
                kind = "turn_count"
            elif ac["node"] != bc["node"] or ac["node"] is None:
                kind = "caller_node_or_unbound"
            else:
                kind = "tool_decision"
            return {"turn": i + 1, "kind": kind, "left": ac, "right": bc}
        abr = ab[i] if i < len(ab) else None
        bbr = bb[i] if i < len(bb) else None
        if abr != bbr:
            return {"turn": i + 1, "kind": "caller_branch", "left": abr, "right": bbr}
    if left["termination"] != right["termination"]:
        return {"kind": "termination", "left": left["termination"], "right": right["termination"]}
    return {"kind": "no_measured_difference"}


def passed(row):
    if row is None or row["termination"] == "infrastructure":
        return None
    return row["termination"] != "cost_envelope" and row["grade"]["passed"] is True


def slot_summary(row, n):
    if row is None:
        return {"disposition": "unrun", "attempts": n, "first_attempt_passed": None, "terminal_passed": None}
    turns = _turns(row)
    branches = _branch_path(row)
    return {
        "disposition": row["termination"], "attempts": n,
        "first_attempt_passed": passed(row) if n == 1 else None, "terminal_passed": passed(row),
        "reason": row.get("input_reason") or row.get("cap_reason") or row["grade"].get("reason"),
        "failed_checks": sorted({f["check"] for f in row["grade"].get("failures", [])}),
        "stage": row.get("stages", {}).get("failure_stage"), "first_bank_turn": turns[0] if turns else None,
        "first_recognition_difference": next(({"turn": i, "node": t["node"]} for i, t in enumerate(turns, 1)
                                              if t["source_words_match"] is False), None),
        "unbound_turns": sum(t["source_words_match"] is None for t in turns), "branches": branches,
        "observed_caller_waveforms": len(row.get("audio_sources", [])),
        "logged_bank_changes": sum(e["kind"] == "state_delta" for e in row.get("audit", [])),
    }


def _pair_counts(cases, left, right):
    counts = Counter({key: 0 for key in ("both_passed", "left_only", "right_only", "both_failed", "unknown_pair")})
    for case in cases:
        x, y = (case["slots"][k]["first_attempt_passed"] for k in (left, right))
        if x is None or y is None:
            key = "unknown_pair"
        elif x and y:
            key = "both_passed"
        elif x or y:
            key = "left_only" if x else "right_only"
        else:
            key = "both_failed"
        counts[key] += 1
    return {"left": left, "right": right, **counts}


def _records(out):
    jobs, _, plan = enrollment()
    path = Path(out) / ".run.sqlite"
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        config = json.loads(db.execute("SELECT config FROM run").fetchone()[0])
        check(config.get("plan_sha256") == plan["plan_sha256"], "The pilot journal differs from the enrolled plan")
        stored = list(db.execute("SELECT id,plan,state,attempt,record FROM jobs ORDER BY id"))
        faults = list(db.execute("SELECT id,attempt,reason FROM faults ORDER BY id,attempt"))
    check(len(stored) == len(jobs) == 78, "All 78 assignments must appear in the journal")
    header = {"schema": 1, "plan_sha256": plan["plan_sha256"], "recognized_manifest_sha256": config["recognized_manifest_sha256"],
              "faults": [{"slot": i + 1, "attempt": n, "reason": reason} for i, n, reason in faults]}
    records = []
    seen_receipts = set()
    for (index, saved, state, attempts, raw), (case, condition, repeat) in zip(stored, jobs, strict=True):
        check(json.loads(saved) == [case, condition, repeat], "Journal assignment differs")
        row = json.loads(raw) if raw else None
        check((state == "done") == bool(row), "Unresolved pilot journal row")
        if row:
            amount = None
            if row.get("paired_model_profile") == PROFILE:
                amount = model_amount(row, seen_receipts)
                check(amount == row.get("llm_nusd"), "Model charge differs from the recorded terminal receipts")
            row = {k: v for k, v in row.items() if k in SIMULATOR_FIELDS}
            row["attributed_terminal_model_nusd"] = amount
            row["audit"] = [{k: v for k, v in e.items() if k != "provider_tool_call_id"} for e in row.get("audit", [])]
            if "audio_sources" in row:
                fields = ("node", "source_occurrence", "cache_key", "source_wav_sha256", "transport_pcm_sha256", "transport_sample_rate")
                row["audio_sources"] = [{k: e[k] for k in fields} for e in row["audio_sources"]]
        records.append({"slot": index + 1, "attempts": attempts, "record": row})
    return [header, *records]


def _verify_input_roles(row, case, sources):
    """Treat the archived caller label, actual input and bank event as independent evidence."""
    if row["termination"] == "infrastructure" or "expected" not in row:
        return
    mode = row["input_mode"]
    authored = audio_nodes(case)
    if mode == "clean_audio":
        _verify_audio_sources(row, sources)
    truth = {e["seq"]: e for e in row["caller_truth"]}
    waveforms = {e["source_occurrence"]: e for e in row.get("audio_sources", [])}
    for caller in (e for e in row["audit"] if e["kind"] == "caller"):
        label = truth.get(caller["seq"], {})
        if mode == "clean_audio" and label.get("source") == "unresolved":
            continue
        node = label.get("node")
        check(node in sources and node in authored and label["original_text"] == authored[node]["say"]
              and label["intent"] == authored[node]["intent"], "A caller label differs from its authored source")
        if mode == "clean_audio":
            source = waveforms.get(label.get("source_occurrence"), {})
            check(source.get("node") == node and caller.get("source_occurrence") == label.get("source_occurrence"),
                  "A voice caller turn is linked to a different waveform")
        else:
            heard = sources[node]["transcript"] if mode == "recognized_text" else authored[node]["say"]
            check(caller.get("text") == heard, "The recorded agent input differs from its assigned source")


def _summarize(records, manifest):
    header, *trials = records
    plan = read(ASSIGNMENTS)
    check(plan_sha256({k: v for k, v in plan.items() if k != "plan_sha256"}) == plan["plan_sha256"] == header["plan_sha256"],
          "Pilot enrollment checksum differs")
    check(header["recognized_manifest_sha256"] == plan_sha256(manifest), "Independent caller-recognition manifest differs")
    smoke, dev = select_cases(ROOT)
    check(plan_sha256(smoke + dev) == plan["case_sha256"], "The public case scripts differ from enrollment")
    scripts = {s["id"]: s for s in smoke + dev}
    check(len(trials) == len(plan["assignments"]) == 78, "All enrolled assignments are required")
    cases, counts, rows = {}, defaultdict(Counter), {}
    for trial, slot in zip(trials, plan["assignments"], strict=True):
        scenario, arm, mode = slot["case"], slot["arm"], slot["mode"]
        case = scripts[scenario]
        row, attempts = trial["record"], trial["attempts"]
        check(trial["slot"] == slot["slot"], "Pilot archive order differs")
        if row:
            check((row.get("scenario_id"), row.get("agent_version"), row.get("input_mode"), row.get("condition"))
                  == (scenario, arm, mode, "clean" if mode == "clean_audio" else "text"),
                  "Pilot row does not belong to its assignment")
            if row["termination"] != "infrastructure":
                _verify_input_roles(row, case, manifest["nodes"][scenario])
                check(("expected" not in row or row["expected"] == case["expected"]) and regrade(row) == row["grade"],
                      "Public call grade differs from the simulator evidence")
        label = f"{arm}_{mode}"
        rows[(scenario, arm, mode)] = row
        summary = slot_summary(row, attempts)
        summary["slot"] = slot["slot"]
        item = cases.setdefault(scenario, {"case": scenario, "type": case["type"], "split": case["split"], "slots": {}})
        item["slots"][label] = summary
        count = counts[label]
        count["assigned"] += 1
        count["terminal"] += row is not None
        count["attempts"] += attempts
        count["retries"] += max(0, attempts - 1)
        count["first_passed"] += summary["first_attempt_passed"] is True
        count["first_graded"] += summary["first_attempt_passed"] is not None
        count["terminal_passed"] += passed(row) is True
        count["terminal_graded"] += passed(row) is not None
        count["cap_endings"] += summary["disposition"] == "cost_envelope"
        count["infrastructure_endings"] += summary["disposition"] == "infrastructure"
        amount = row.get("attributed_terminal_model_nusd") if row else None
        count["attributed_terminal_model_nusd"] += amount if amount is not None else 0
        count["calls_with_attributed_terminal_model_receipts"] += amount is not None
    paired = {mode: _pair_counts(cases.values(), f"v0_{mode}", f"v1_{mode}") for mode in MODES}
    input_pairs = {
        f"{arm}_{left}_vs_{right}": _pair_counts(cases.values(), f"{arm}_{left}", f"{arm}_{right}")
        for arm in ("v0", "v1") for left, right in ((MODES[0], MODES[1]), (MODES[1], MODES[2]), (MODES[0], MODES[2]))
    }
    for scenario, case in cases.items():
        comparisons = {}
        for mode in MODES:
            comparisons[f"v0_vs_v1_{mode}"] = first_difference(rows[scenario, "v0", mode], rows[scenario, "v1", mode])
        for arm in ("v0", "v1"):
            for left, right in zip(MODES, MODES[1:]):
                comparisons[f"{arm}_{left}_vs_{right}"] = first_difference(rows[scenario, arm, left], rows[scenario, arm, right])
        case["first_differences_on_terminal_records"] = comparisons
    return {"schema": 1, "plan_sha256": plan["plan_sha256"], "recognized_manifest_sha256": header["recognized_manifest_sha256"],
            "limits": plan["accounting"], "arms": dict(counts), "first_attempt_pairs": paired,
            "first_attempt_mode_comparisons": input_pairs,
            "faults": header["faults"],
            "interpretation": "First-attempt unknown includes an infrastructure failure followed by a retry. "
                              "Pairs are descriptive public cases. First differences compare instrumented bank tool "
                              "names, target arguments, result codes and caller branches. An ordinary wording change "
                              "can precede the first instrumented difference. A source mismatch is a case-folded word "
                              "comparison with the scripted source. Model charges cover terminal records with "
                              "attributable receipts. Source preparation, failed attempts and the posted speech "
                              "window have separate accounting.",
            "cases": list(cases.values())}


def publish(out, area):
    from tools.matched_input_speech import load_manifest
    rows = _records(out)
    raw = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows).encode()
    public = public_privacy.clean_payload("simulator-records.jsonl", raw, Counter())
    check(not public_privacy.findings("simulator-records.jsonl", public), "The public simulator projection requires redaction")
    summary = _summarize([json.loads(line) for line in public.splitlines()], load_manifest(area / "recognized.json"))
    check(all(s["terminal"] == s["assigned"] for s in summary["arms"].values()), "Pilot has unrun assignments")
    path = area / "results.json"
    (area / EVIDENCE_NAME).write_bytes(gzip.compress(public, compresslevel=9, mtime=0))
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("Wrote all 78 terminal assignments and the paired first-attempt outcomes.")


def check_public(area):
    from tools.matched_input_speech import load_manifest
    with gzip.open(area / EVIDENCE_NAME, "rt", encoding="utf-8") as source:
        summary = _summarize([json.loads(line) for line in source], load_manifest(area / "recognized.json"))
    check(summary == read(area / "results.json"), "Published pilot results differ from public simulator evidence")
    print("Regraded 78 public assignments and reproduced the paired outcomes and first measured differences.")
