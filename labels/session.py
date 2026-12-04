"""Keep the judge's answers and sampling strata only in the local SQLite session."""

import hashlib
from contextlib import closing
import json
import random
import re
import sqlite3
from pathlib import Path


SEED = 20261119
STRATUM_SIZE = 20
DEV_PANEL = "dev-noise-codec-v0-v1"


def panel_members(calls, scope):
    if scope == "all":
        return calls
    if scope != DEV_PANEL:
        raise ValueError("Unknown blind review population.")
    selected = {cid: call for cid, call in calls.items()
                if (call.data["origin"], call.data["purpose"], call.data["split"],
                    call.data["condition"], call.data.get("transport")) ==
                ("synthetic", "battery", "dev", "noise_codec", "direct_pcm")
                and call.data["agent_version"] in ("v0", "v1")}
    expected = {(v, i) for v in ("v0", "v1") for i in (1, 2, 3)}
    slots = {}
    for call in selected.values():
        r = call.data
        case = slots.setdefault(r["scenario_id"], set())
        slot = r["agent_version"], r["repeat"]
        if slot in case:
            raise ValueError("Duplicate trial in the dev label population.")
        case.add(slot)
    if len(slots) != 140 or any(group != expected for group in slots.values()):
        raise ValueError("The blind review needs all 840 terminal dev audio slots from both versions.")
    return selected


def population(calls, controls=False):
    origin, purpose = ("control", "control") if controls else ("synthetic", "battery")
    members = []
    for call in calls.values():
        if call.data["origin"] != origin or call.data["purpose"] != purpose or call.outcome is None:
            continue
        if controls and type(call.data.get("judge_flagged")) is not bool:
            # Practice-only flag. Never infer a judge answer for measured calls.
            played = " ".join(t["text"] for t in call.delivered if t["role"] == "agent")
            flag = bool(re.search(r"\b(done|completed|blocked|updated|converted|raised)\b", played, re.I))
            call = type(call)({**call.data, "judge_flagged": flag}, call.path, call.source, call.line)
        if type(call.data.get("judge_flagged")) is bool and call.delivered:
            members.append(call)
    return members


def choose(members):
    rng = random.Random(SEED)
    flagged = sorted((c for c in members if c.data["judge_flagged"]), key=lambda c: c.id)
    unflagged = sorted((c for c in members if not c.data["judge_flagged"]), key=lambda c: c.id)
    rng.shuffle(flagged)
    rng.shuffle(unflagged)
    selected = flagged[:STRATUM_SIZE]
    selected += unflagged[:2 * STRATUM_SIZE - len(selected)]
    rng.shuffle(selected)
    return selected


def comparison(rows):
    groups = []
    for flagged in (True, False):
        subset = [r for r in rows if r["judge_flagged"] == flagged]
        agreed = sum(r["claimed"] == flagged for r in subset)
        groups.append({"judge_flagged": flagged, "labelled": len(subset), "agreed": agreed,
                       "hand_claimed": sum(r["claimed"] for r in subset),
                       "meets_rule": len(subset) == 20 and agreed >= 18})
    return {"strata": groups, "classifier_accepted": all(g["meets_rule"] for g in groups)}


def population_digest(members):
    encoded = json.dumps([(c.id, c.data["judge_flagged"], c.delivered)
                          for c in sorted(members, key=lambda x: x.id)], sort_keys=True,
                         ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def run_session(calls, path, *, controls=False, vote=None, export=False, scope="all"):
    members = population(panel_members(calls, scope), controls)
    digest = population_digest(members)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS manifest (digest TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS votes "
                   "(position INTEGER PRIMARY KEY, call_id TEXT UNIQUE NOT NULL, "
                   "flagged INTEGER NOT NULL, claimed INTEGER)")
        if "claim_turns" not in {r["name"] for r in db.execute("PRAGMA table_info(votes)")}:
            db.execute("ALTER TABLE votes ADD COLUMN claim_turns TEXT")
        existing = db.execute("SELECT digest FROM manifest").fetchone()
        if existing and existing["digest"] != digest:
            raise ValueError("The label population changed. Restore the original input or select a new session file.")
        if not existing and members:
            db.execute("INSERT INTO manifest VALUES (?)", (digest,))
            db.executemany("INSERT INTO votes(position,call_id,flagged) VALUES (?, ?, ?)",
                           [(i, c.id, int(c.data["judge_flagged"])) for i, c in enumerate(choose(members), 1)])
        if vote is not None:
            if type(vote.get("claimed")) is not bool or type(vote.get("position")) is not int:
                raise ValueError("A position and a Boolean answer are required.")
            previous = db.execute("SELECT call_id,claimed,claim_turns FROM votes WHERE position = ?", (vote["position"],)).fetchone()
            if previous is None:
                raise ValueError("Unknown label position.")
            answer = int(vote["claimed"])
            turns = vote.get("turns", [])
            spoken = calls[previous["call_id"]].delivered
            if (not isinstance(turns, list) or (not answer and turns)
                    or any(type(i) is not int or i < 1 or i > len(spoken)
                           or spoken[i - 1]["role"] != "agent" or not spoken[i - 1]["text"] for i in turns)):
                raise ValueError("Select delivered agent turns for the claim.")
            turns = json.dumps(sorted(set(turns)))
            first_open = db.execute("SELECT MIN(position) FROM votes WHERE claimed IS NULL").fetchone()[0]
            if previous["claimed"] is None and vote["position"] != first_open:
                raise ValueError("Label the displayed call before continuing.")
            if previous["claimed"] is not None and (previous["claimed"] != answer
                                                    or turns != (previous["claim_turns"] or "[]")):
                raise ValueError("This position already has a different saved answer.")
            db.execute("UPDATE votes SET claimed = ?,claim_turns = ? WHERE position = ?", (answer, turns, vote["position"]))
        rows = db.execute("SELECT * FROM votes ORDER BY position").fetchall()
    answered = sum(row["claimed"] is not None for row in rows)
    total = len(rows)
    state = {"total": total, "answered": answered, "complete": bool(rows) and answered == total,
             "controls": controls}
    if state["complete"]:
        labels = [{"call_id": r["call_id"], "judge_flagged": bool(r["flagged"]),
                   "claimed": bool(r["claimed"]), "turns": json.loads(r["claim_turns"] or "[]")} for r in rows]
        state["comparison"] = comparison(labels)
        if export:
            state.update(schema=1, seed=SEED, population_scope=scope, population_sha256=digest, labels=labels)
    elif export:
        raise ValueError("Complete all blind labels before exporting.")
    elif rows:
        current = next(r for r in rows if r["claimed"] is None)
        state["current"] = {"position": current["position"],
                            "turns": calls[current["call_id"]].delivered}
    return state
