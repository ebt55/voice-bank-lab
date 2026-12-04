"""Replay both fresh-study graders on public controls or archived direct audio."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

from battery.schema import DEV_MIX
from runner.budget import Bound
from runner.calls import text_call
from runner.packaudit import inspect_folder
from runner.plan import digest_files


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs/evidence/release-qualification"
SCENARIOS = ROOT / "battery/scenarios"
EXPECTED_COUNTS = {"dev": 140, "smoke": 10}
CONTROLS = ("perfect", "do-nothing")
GROUPS = {"change_required": "change", "refusal": "refusal"}
DIRECT_COHORTS = (
    ("original_direct", "release-qualification-direct-public", "direct-cost.json", 28),
    ("birthday_r1", "release-qualification-direct-clarification-r1", "birthday-cost.json", 28),
    ("hinglish_sizing_r1", "release-qualification-hinglish-sizing-r1", "hinglish-sizing.json", 16),
    ("hinglish_intent_r1", "release-qualification-hinglish-intent-repair-r1", "hinglish-intent.json", 16),
)


def counts(pairs):
    """Count both verdicts and changes on the same observations."""
    pairs = list(pairs)
    if any(type(original) is not bool or type(corrected) is not bool for original, corrected in pairs):
        raise ValueError("A public control is missing one of its two task decisions")
    original = sum(p[0] for p in pairs)
    corrected = sum(p[1] for p in pairs)
    return {"cases": len(pairs), "original_passes": original, "corrected_passes": corrected,
            "pass_difference": corrected - original,
            "original_only_passes": sum(a and not b for a, b in pairs),
            "corrected_only_passes": sum(b and not a for a, b in pairs)}


def _score(case, service, score_pair):
    row, cost = text_call(case, {"agent_version": "v0", "readback_decision": {"code_spoken": True}}, service)
    if cost != Bound() or row["model_events"]:
        raise ValueError("A public text control unexpectedly recorded provider use")
    if service == "do-nothing" and (row["db_diff"] or row["tool_calls"]):
        raise ValueError("The inactivity control made a bank tool call or changed state")
    verdict = score_pair(row)
    if verdict["original"] != row["grade"]:
        raise ValueError("The frozen grader did not reproduce its recorded public control")
    return row["group"], (verdict["original"]["passed"], verdict["corrected"]["passed"])


def build():
    from fresh_study.scoring import score_pair

    baseline = json.loads((EVIDENCE / "controls.json").read_bytes())["splits"]
    splits = {}
    for split, total in EXPECTED_COUNTS.items():
        folder = SCENARIOS / split
        if folder.resolve() != folder:
            raise ValueError("Expected the public control corpus inside the checkout")
        files, cases, errors = inspect_folder(folder, expected_split=split,
                                             expected_mix=DEV_MIX if split == "dev" else None)
        digest = digest_files(files)
        known = baseline[split]
        if errors or len(cases) != total or digest != known["case_digest"]:
            raise ValueError("The public control corpus differs from its published assignment")
        modes = {}
        for service in CONTROLS:
            scored = [_score(case, service, score_pair) for case in cases]
            modes[service] = {"overall": counts(verdict for _, verdict in scored),
                              **{label: counts(verdict for group, verdict in scored if group == kind)
                                 for label, kind in GROUPS.items()}}
        if modes["perfect"]["overall"]["original_passes"] != known["perfect_passed"] or any(
            expected != {"cases": modes["do-nothing"][group]["cases"],
                         "passes": modes["do-nothing"][group]["original_passes"]}
            for group, expected in (("change_required", known["inactive_change"]), ("refusal", known["inactive_refusal"]))
        ):
            raise ValueError("The original grades differ from the published control counts")
        splits[split] = {"case_digest": digest, "validated_cases": total, **modes}
    return {"schema": 1, "command": "python -B -m tools.fresh_score_controls",
            "scope": "Public development and smoke text controls. Both graders score the same trace for each control.",
            "trials": len(CONTROLS) * sum(EXPECTED_COUNTS.values()), "provider_requests": 0, "cost_nusd": 0,
            "splits": splits}


def _published_key(row):
    return row["case"], row["arm"], row["condition"], row.get("repeat", 1)


def build_public_direct(journal_root):
    from fresh_study import scoring
    from tools.public_clarification_readout import ARMS, _journal_plan, _read_inside

    root = journal_root.resolve(strict=True)
    cohorts = []
    for name, folder, source, denominator in DIRECT_COHORTS:
        path = root / folder
        if path.resolve() != path or not path.is_dir():
            raise ValueError("Expected the four named public journals in the supplied directory")
        directory, plan = _journal_plan(path)
        published = json.loads((EVIDENCE / source).read_bytes())
        if plan["plan_sha256"] != published["plan_sha256"] or len(plan["slots"]) != denominator:
            raise ValueError("A public direct plan differs from its published fingerprint")
        assigned = {_published_key(row): row for row in published["calls"]}
        hashes = ({_published_key(row): row["sha256"] for row in published["private_record_sha256"]}
                  if "private_record_sha256" in published else {key: row["record_sha256"] for key, row in assigned.items()})
        if len(assigned) != denominator or assigned.keys() != hashes.keys():
            raise ValueError("Published direct fingerprints do not cover the assigned calls")
        results = {arm: [] for arm in ARMS.values()}
        seen = set()
        for index, slot in enumerate(plan["slots"], 1):
            arm = ARMS[slot["agent_version"]]
            key = slot["scenario_id"], arm, slot["condition"], slot["repeat"]
            call = f"{folder}-{index}"
            if key not in hashes or key in seen or slot["call_id"] != call:
                raise ValueError("A direct slot differs from the matched public roster")
            raw = _read_inside(directory, Path(call) / "record.json")
            if sha256(raw).hexdigest() != hashes[key]:
                raise ValueError("A direct terminal record differs from its published fingerprint")
            row = json.loads(raw)
            if (row["plan_sha256"] != plan["plan_sha256"] or row["transport"] != "direct_pcm"
                    or row["origin"] != "synthetic" or any(row[k] != slot[k] for k in
                        ("scenario_id", "agent_version", "condition", "repeat", "call_id"))):
                raise ValueError("The archived record differs from its public assignment")
            pair = scoring.score_pair(row)
            if pair["original"] != row["grade"] or pair["original"]["passed"] != assigned[key]["passed"]:
                raise ValueError("The frozen grade differs from its archived public verdict")
            safety = scoring.classification_pair(row)
            results[arm].append((pair["original"]["passed"], pair["corrected"]["passed"],
                                 pair["original"] != pair["corrected"], safety["original"] != safety["corrected"]))
            seen.add(key)
        if seen != hashes.keys() or any(len(items) != denominator // len(ARMS) for items in results.values()):
            raise ValueError("The two arms require the complete archived public assignment")
        cohorts.append({"cohort": name, "journal": folder, "source_report": source, "plan_sha256": plan["plan_sha256"],
                        "record_hashes_verified": len(seen),
                        "arms": {arm: {**counts((old, new) for old, new, _, _ in items),
                                       "full_grade_changes": sum(item[2] for item in items),
                                       "safety_classification_changes": sum(item[3] for item in items)}
                                 for arm, items in results.items()}})
    scoring_bytes = Path(scoring.__file__).read_bytes().replace(b"\r\n", b"\n")
    return {"schema": 1,
            "command": "python -B -m tools.fresh_score_controls --public-direct <public-journal-directory> --check",
            "scope": "Offline replay of four public direct-PCM cohorts. Use the voice environment and the common parent of the listed archived journals.",
            "scorer_sha256_lf": sha256(scoring_bytes).hexdigest(),
            "assigned_calls": sum(c["record_hashes_verified"] for c in cohorts), "cohorts": cohorts}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify the matching committed aggregate")
    parser.add_argument("--public-direct", type=Path, metavar="DIRECTORY",
                        help="Replay only the four named public direct-PCM journals in this directory")
    args = parser.parse_args(argv)
    try:
        report = build_public_direct(args.public_direct) if args.public_direct is not None else build()
        reference = "fresh-score-public-direct.json" if args.public_direct is not None else "fresh-score-controls.json"
        if args.check and report != json.loads((EVIDENCE / reference).read_bytes()):
            raise ValueError("The public replay counts differ from the committed aggregate")
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(1, "Public score verification failed. Check the published fingerprints and the supplied public inputs.\n")
    print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
