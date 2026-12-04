"""Serve one allowlisted local viewer query through stdin/stdout JSON."""

import json
import os
from pathlib import Path
import sys

from labels.session import DEV_PANEL, panel_members, run_session
from .records import read_calls, read_project_calls, project_path, audio_path, failure_names


def list_row(c):
    fields = ("call_id", "scenario_id", "agent_version", "split", "condition", "origin",
              "purpose", "repeat", "type", "group", "transport")
    outcome = c.task_outcome
    status = "Capped" if c.capped else "Unavailable" if outcome is None else "Passed" if outcome else "Failed"
    return {**{k: c.data.get(k) for k in fields}, "passed": outcome, "status": status,
            "cap_reason": c.data.get("cap_reason"), "desync": bool(c.data.get("desync")),
            "failures": failure_names(c) if outcome is False else []}


def query(request, root, session, controls=False, *, reader=read_calls, claims=None):
    calls = reader(root)
    view = request.get("view")
    if view == "list":
        return [list_row(c) for c in calls.values()]
    if view in ("call", "audio"):
        call = calls.get(request.get("id"))
        if call is None:
            raise KeyError("Unknown call.")
        audio = audio_path(call, root)
        if view == "audio":
            if audio is None:
                raise KeyError("No audio sample for this call.")
            return {"path": str(audio)}
        row = call.data
        return {**list_row(call), "turns": call.delivered, "tool_calls": row.get("tool_calls", []),
                "db_diff": row.get("db_diff", {}), "reason": row.get("grade", {}).get("reason"),
                "latencies": row.get("latencies", []), "model_id": row.get("model_id"),
                "source": f"{call.source} · line {call.line}", "audio": audio is not None}
    if view == "labels":
        scope = "all" if controls else DEV_PANEL
        if not controls and claims:
            from .claims import attach
            calls = attach(panel_members(calls, scope), claims)
        return run_session(calls, session, controls=controls, vote=request.get("vote"), scope=scope)
    raise ValueError("Unknown viewer operation.")


if __name__ == "__main__":
    try:
        selected = os.getenv("VOICE_RESULTS_DIR")
        root = project_path(selected or "results/local")
        examples = not selected and next(root.rglob("calls.jsonl"), None) is None
        if examples:
            root = Path("results/examples")
        practice = examples or os.getenv("VOICE_LABEL_CONTROLS") == "1"
        default_session = "labels/local/practice.sqlite" if practice else "labels/local/review.sqlite"
        result = query(json.load(sys.stdin), root, project_path(os.getenv("VOICE_LABEL_SESSION", default_session)),
                       practice, reader=read_project_calls,
                       claims=project_path(os.environ["VOICE_CLAIMS_FILE"]) if os.getenv("VOICE_CLAIMS_FILE") else None)
        print(json.dumps(result, ensure_ascii=True))
    except (KeyError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "status": 404 if isinstance(exc, KeyError) else 400}))
