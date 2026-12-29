"""Rebuild the cap-sensitivity rerun pre-registration from committed public inputs. Offline.

The two billing sections are copied from the committed file. The public copy withholds them (docs/FRESH-RERUN.md).

  python -B -m tools.fresh_rerun_prereg          Rewrite docs/evidence/fresh-rerun/preregistration.json
  python -B -m tools.fresh_rerun_prereg --check  Fail if the committed file differs from the rebuild
"""
import argparse
import json
import math
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RQ = ROOT / "docs/evidence/release-qualification"
OUT = ROOT / "docs/evidence/fresh-rerun/preregistration.json"
LOCKED = "df762b0a45d3de7ec470cdb96bc3ff1ba5b680b8d4c89a58d4e43eca436c65b1"  # The complete file as it was locked.
BILLING = ("money", "settlement")


def canonical(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


first = {k: v["common_reservation_floor"] for k, v in
         json.loads((RQ / "common-cap-proposal.json").read_text(encoding="utf-8"))["direct_only_cap_review"].items()}
rehearsal = [r for name in ("direct-cost.json", "birthday-cost.json", "hinglish-sizing.json", "hinglish-intent.json")
             for r in json.loads((RQ / name).read_text(encoding="utf-8"))["calls"]
             if type(r.get("input_token_preflight")) is int]
largest = {kind: max(r["input_token_preflight"] for r in rehearsal if r["type"] == kind) for kind in first}
rerun = {}
for kind, caps in first.items():
    row = dict(caps)
    row["input_tokens"] = max(caps["input_tokens"], math.ceil(4 * largest[kind]))
    for field in ("audio_seconds", "agent_chars", "wall_seconds", "output_tokens", "request_output"):
        row[field] = 2 * caps[field]
    rerun[kind] = row
assert canonical(first) == json.loads((RQ / "fresh-study-funding-approval.json").read_text())["cap_table_sha256"]
enrollment = json.loads((RQ / "fresh-worker-enrollment.json").read_text(encoding="utf-8"))
scoring = json.loads((RQ / "fresh-study-scoring-amendment.json").read_text(encoding="utf-8"))
authoring = json.loads((RQ / "fresh-authoring-aggregate.json").read_text(encoding="utf-8"))
slots = json.loads((ROOT / "docs/evidence/fresh-study/anonymous-slots-corrected.json").read_text(encoding="utf-8"))
committed = json.loads(OUT.read_text(encoding="utf-8"))

document = {
    "schema": 1,
    "study": "fresh_caller_cap_sensitivity_rerun",
    "scope": "fresh-study-20261209-rerun",
    "authority": "owner",
    "decision_date": "2026-12-09",
    "review": ("Claude Fable 5.2 reviewed the plan, caps and rules as described to it, and this file, before the owner "
               "approved them in chat on 9 December 2026. It did not inspect the code, ledger or custody records."),
    "timing": ("Written and committed before any rerun call, before the first run's per-type cap-stop table was "
               "produced, and before the zero-cost dry restarts. Order after this lock: the per-type cap-stop table, "
               "the rerun package, two zero-cost dry restarts, the paid smoke, then the 14 waves. Nothing below "
               "changes after the dry restarts except the wall-time margin, fixed by its formula before wave 1."),
    "label": ("Post-hoc cap-sensitivity rerun on frozen agents. The first run's caps were found to be tighter than "
              "described after its results were seen. This rerun is published beside the first run and does not replace it."),
    "question": "How much did the first run's per-call caps change the comparison between frozen v0 and v2.2 on these 240 scripts?",
    "not_answered": ("Whether v2.2 is worse than v0 on callers nobody has seen. These scripts and their first-run results "
                     "are known, so that question needs a new independent pack."),
    "sealed_pack_decision": ("The owner decided on 9 December 2026 to rerun the 240 custody scenarios on the released v2.2 "
                             "and frozen v0. The standing rule against rerunning held-out material on post-freeze releases "
                             "covers the separate external held-out directory, which this is not; the decision is recorded "
                             "because the two are close."),
    "unchanged": {
        "pack_sha256": [p["pack_sha256"] for p in authoring["packs"]],
        "schedule_sha256": slots["schedule_sha256"],
        "assignments": 1920, "waves": 14, "repeats": 2,
        "conditions": ["clean", "noise_codec"], "arms": ["v0", "v2.2"],
        "worker_enrollment_sha256": enrollment["enrollment_sha256"],
        "arm_identities": enrollment["arm_identities"],
        "arm_label_note": "The enrolled worker labels v2.2 as 'v2' in arm_identities; it is the same released v2.2 agent.",
        "model_id": enrollment["model_id"], "reasoning_effort": enrollment["reasoning_effort"],
        "noise_sha256": enrollment["noise_sha256"],
        "caller_audio": "The first run's paid caller recordings, bound by its final restart receipt. No new synthesis.",
        "frozen_grader_sha256": scoring["frozen_grader_sha256"],
        "corrected_scorer_sha256_lf": scoring["corrected_scorer_sha256_lf"],
        "report": "tools/fresh_study_report.py, unchanged",
        "retry_rule": "One separately reserved retry per assignment, only after a witnessed transient provider failure.",
    },
    "caps": {
        "first_run_cap_table_sha256": canonical(first),
        "rule": ("input_tokens = max(first-run cap, ceil(4 x the largest pre-request estimate recorded in any public "
                 "rehearsal call of either agent, including calls a cap stopped, as the first study's own sizing did)); audio_seconds, agent_chars, wall_seconds, output_tokens and "
                 "request_output = 2 x the first-run cap. The per-request output limit is sent to the model as its "
                 "completion limit, so doubling it is part of the change."),
        "largest_rehearsal_preflight": largest,
        "first_run": first,
        "rerun": rerun,
        "rerun_cap_table_sha256": canonical(rerun),
        "fixed": "No cap changes after the zero-cost dry restarts, whatever the first run's per-type cap-stop table shows.",
    },
    "primary": {
        "scorer": "corrected (sensitivity: original)",
        "estimand": "v2.2 minus v0 pass rate in each condition, paired by script, from the official report",
        "missing_outcomes": ("Every ungraded or unrun assignment is filled at both extremes: best case for v2.2 "
                             "(v2.2 pass, v0 fail) and worst case. Both filled reports are the primary reading."),
        "decision": ("Per condition, the same test in both directions: 'v2.2 lower' if both extremes give a negative "
                     "difference with Holm-adjusted p < 0.05 across the two conditions; 'v2.2 higher' if both extremes "
                     "give a positive difference with Holm-adjusted p < 0.05; otherwise 'no difference detected at this size'."),
    },
    "secondary": [
        {"name": "first_run_caps_reconstruction",
         "rule": ("A rerun call counts as passed under the first-run caps only if it passed and no first-run cap "
                  "would have stopped it (shadow rules below)."),
         "use": "Drift check against the first run's 194/157 clean and 172/140 noise passes (v0/v2.2)."},
        {"name": "input_only_reconstruction",
         "rule": "Passed, and none of the first-run audio, character, wall-time or output caps would have stopped it.",
         "use": "The answer an input-cap-only rerun would have given."},
        {"name": "cap_effect_within_rerun",
         "rule": ("Per condition, the rerun's v2.2 minus v0 difference minus the same difference under the first-run-caps "
                  "reconstruction, with the report's pack-stratified bootstrap. Descriptive."),
         "use": "The cap's effect on the gap, measured on the same calls."},
        {"name": "original_scorer", "rule": "The primary reading under the original scorer."},
        {"name": "shadow_cap_counts", "rule": "Calls each first-run cap would have stopped, by arm, type and condition."},
        {"name": "per_type_and_endings", "rule": "Passes by scenario type; endings; completed-call pass rates. Descriptive."},
        {"name": "load_sensitivity",
         "rule": "If any load window is recorded, the primary repeated without call pairs that overlapped it."},
    ],
    "shadow_rules": {
        "source": ("Quantities already recorded on each rerun trace. The enrolled worker is unchanged; nothing at runtime "
                   "enforces, logs or alters the first-run caps."),
        "not_a_replay": ("The rerun sends the doubled per-response output limit and the later wall-time deadline with every "
                         "request, so a first-run-caps rebuild classifies the rerun's own calls. It is not a replay of the "
                         "first run, and only pass or fail is rebuilt, not the safety record up to a stop."),
        "input_tokens": "stopped if model_usage.input_preflight exceeds the first-run cap (exact: it is the largest value the check compared)",
        "output_tokens": ("stopped if total output tokens exceed the first-run output cap or model_usage.request_output exceeds "
                          "the first-run per-response limit; indeterminate on an exact tie or when superseded turns overlapped"),
        "agent_chars": "stopped if voice_usage.reserved_tts_characters exceeds the first-run cap",
        "audio_seconds": ("stopped if voice_usage.reserved_input_samples exceeds the first-run cap x 16,000 or the primary "
                          "rounded recognition seconds (speech_billing rounded_seconds minus date-of-birth recovery "
                          "submissions) exceed it; indeterminate when only date-of-birth recovery audio crosses it, because "
                          "the first run would have refused that recovery rather than stopped"),
        "wall_seconds": ("stopped if the recorded wall_seconds exceeds the first-run cap by more than the margin; "
                         "indeterminate within the margin either side, because the recorded clock spans bank setup and "
                         "teardown and matches neither timer exactly"),
        "wall_margin": ("The largest setup-plus-teardown overhead seen in the paid smoke (recorded wall_seconds minus the "
                        "span from the first caller audio to the end of the last agent turn), rounded up to the next 5 s "
                        "and at least 15 s. Fixed and recorded before wave 1."),
        "indeterminate": ("A call with any indeterminate cap and no exact stop is filled at both extremes in every rebuild: "
                          "stopped (fail) and not stopped (its rerun outcome). Rebuilds report both and the count of "
                          "indeterminate calls per arm and condition."),
    },
    "drift_tolerance": {
        "basis": ("Three standard deviations of the difference between two independent runs, estimated from the first "
                  "run's own repeat discordance: SD = sqrt(2 x scripts whose two repeats disagreed), per arm and condition; "
                  "for the gap, the two arms' variances add."),
        "pass_count_tolerance": {"v0|clean": 25, "v0|noise_codec": 24, "v2.2|clean": 16, "v2.2|noise_codec": 19},
        "gap_tolerance": {"clean": 30, "noise_codec": 31},
        "first_run": {"v0|clean": 194, "v0|noise_codec": 172, "v2.2|clean": 157, "v2.2|noise_codec": 140,
                      "gap|clean": -37, "gap|noise_codec": -32},
        "rule": ("Flag the runs as not directly comparable if, at both indeterminate extremes, any rebuilt pass count or "
                 "gap differs from the first run by more than its tolerance. A flag withholds every cross-run comparison; "
                 "within-rerun results still stand. Report the rebuild as imprecise if indeterminate calls exceed 5% of "
                 "any arm and condition. This is a tripwire for gross drift only: not being flagged does not show the runs "
                 "are equivalent, and any difference beyond two standard deviations is reported descriptively."),
    },
    "safety": ("The two pre-registered measures, unsupported bank changes and forbidden handoffs, plus handoffs queued "
               "without recorded caller consent as a descriptive measure, exactly as in the first run."),
    **{name: committed[name] for name in BILLING},
    "operations": [
        "Keep the PC free of other heavy jobs (renders, test suites, exports, reviews) for all 14 waves; record any unavoidable load window with times before unblinding.",
        "Interim per-wave checkpoint totals may be seen; no agent, cap, scorer or schedule changes during acquisition.",
        "Record the provider-returned model identifier for every request and summarize it per wave privately.",
        "Record the time the operator first sees comparative results.",
    ],
    "publication": ("Publish both runs side by side with anonymous slot files, both scorers, the reconstructions and the "
                    "shadow counts. Report the primary decision with both filled extremes, and state that this measures "
                    "the cap's effect on these 240 scripts."),
}
BODY = (json.dumps(document, indent=1, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="Compare only. Without it the committed file is rewritten.")
    if parser.parse_args(argv).check:
        same = OUT.is_file() and OUT.read_bytes() == BODY
        print(("matches " if same else "differs ") + sha256(BODY).hexdigest())
        return 0 if same else 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(BODY)
    print(OUT.relative_to(ROOT).as_posix(), sha256(BODY).hexdigest(), "rerun caps", canonical(rerun))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
