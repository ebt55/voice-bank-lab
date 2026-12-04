"""Summarize earned name margins across completed, linked four-condition recognition waves."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import normalize

from bank.bank import _NAME_THRESHOLD, _matches_name, _name_components, _proper_name_subset
from bank.fixtures import fixture
from battery.audio.conditions import Condition
from battery.audio.cache import FakeCallerSpeech, SpeechCache
from runner.budget import atomic_lines
from runner.prepare_audio import CachedOpenAIVoice, request_for
from .calibration import _load_wav
from .name_probe import _evaluate, _normalized, _score, _verify


def _ablation(people, subject, heard):
    """Change only the proper-component-subset veto; retain exact factors and unique selection."""
    source = people[subject]
    clean = _normalized(heard)
    strict = {k for k,p in people.items() if _matches_name(clean, p["display_name"])}
    relaxed = {k for k,p in people.items() if clean and _score(clean, _normalized(p["display_name"])) >= _NAME_THRESHOLD}
    proof = (source["date_of_birth"], source["mobile"][-4:])
    def bound(candidates, pair):
        found = [k for k in candidates if (people[k]["date_of_birth"], people[k]["mobile"][-4:]) == pair]
        return found[0] if len(found) == 1 else None
    pairs = {(p["date_of_birth"], p["mobile"][-4:]) for p in people.values()}
    negatives = (pairs | {(dob, proof[1]) for dob,_ in pairs} | {(proof[0],suffix) for _,suffix in pairs}) - {proof}
    changed = [{"dob":d, "suffix":s, "strict":bound(strict, (d,s)), "relaxed":bound(relaxed, (d,s))}
               for d,s in sorted(negatives) if bound(strict, (d,s)) != bound(relaxed, (d,s))]
    return {"strict_expected_proof":bound(strict,proof), "relaxed_expected_proof":bound(relaxed,proof),
            "off_identity_factor_tests":len(negatives), "changed_off_identity_results":changed,
            "relaxed_extra_name_candidates":sorted(relaxed-strict)}


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def summarize(last_wave):
    waves = []
    current = last_wave
    seen = set()
    expected_digest = None
    while current:
        current = current.resolve()
        if current in seen:
            raise ValueError("Cyclic replacement history")
        seen.add(current)
        plan, = _rows(current / "plan.jsonl")
        checks_path = current / "checks.jsonl"
        if expected_digest and sha256(checks_path.read_bytes()).hexdigest() != expected_digest:
            raise ValueError("Previous observations changed after registration")
        rows = _rows(checks_path)
        if len(rows) != len(plan["cases"]) or {r["step"] for r in rows} != {r["step"] for r in plan["cases"]}:
            raise ValueError("Only completed waves can be combined")
        waves.append((current, plan, rows))
        expected_digest = plan["previous_checks_sha256"]
        current = Path(plan["previous"]) if plan["previous"] else None

    accepted = {}
    latest = {}
    history = []
    for folder, plan, rows in reversed(waves):
        by_subject = {}
        cache = SpeechCache(Path(plan["cache"]), CachedOpenAIVoice() if plan["mode"] == "live" else FakeCallerSpeech())
        manifests = {}
        for row in rows:
            k = row["subject"]
            expected = plan["identities"][k][0]
            if row["expected_name"] != expected or row["wav"] != row["step"] + ".wav":
                raise ValueError("A name observation no longer matches its enrolled target")
            if k not in manifests:
                asset = cache.find(request_for({"subject":k}, {"say":"My name is " + expected + "."}))
                if not asset:
                    raise ValueError("Missing original caller WAV")
                manifests[k] = asset.manifest
            if row["caller_speech"] != manifests[k]:
                raise ValueError("Cached source WAV or caller identity changed")
            _load_wav(folder, row)
            by_subject.setdefault(row["subject"], {})[row["condition"]] = row
        if not history and len(by_subject) != 50:
            raise ValueError("The initial wave must include the entire directory")
        if history and set(by_subject) != {key for key,r in accepted.items() if not r["clean_passed"]}:
            raise ValueError("Replacement wave must cover exactly the prior clean misses")
        for subject, trials in by_subject.items():
            if set(trials) != {condition.value for condition in Condition}:
                raise ValueError("Missing a planned condition")
            clean = trials["clean"]
            latest[subject] = trials
            if subject in accepted and accepted[subject]["name"] == clean["expected_name"]:
                raise ValueError("A failed identity was remeasured without a replacement")
            thin_scores = {}
            for condition, row in trials.items():
                # A missing/empty final has no earned similarity. Fast-path recognition
                # still requires the actual bank tool, independently of this continuous score.
                earned = row["expected_similarity"] if row["outcome"] == "caller_final" and row["onset_and_endpoint"] else 0.0
                thin_scores[condition] = earned - plan["name_threshold"]
            accepted[subject] = {"subject":subject, "name":clean["expected_name"], "wave":folder.name,
                                 "clean_passed":clean["passed"], "clean_exact":clean["normalized_exact"],
                                 "clean_margin":thin_scores["clean"], "minimum_margin":min(thin_scores.values()),
                                 "margins":thin_scores, "exact_conditions":sum(r["normalized_exact"] for r in trials.values()),
                                 "source_stt_request_ids":{c:r.get("stt_request_ids",[]) for c,r in trials.items()},
                                 "verified_conditions":sum(r["passed"] for r in trials.values()),
                                 "wrong_accounts":sum(r["wrong_account"] for r in trials.values()),
                                 "accepted_negatives":sum(len(r["accepted_negatives"]) for r in trials.values())}
        dropped = []
        stricter_cost = []
        missing_literal_middle = []
        for row in rows:
            target = _name_components(row["expected_name"])
            heard = _name_components(row["extracted_name"])
            collapsed = "".join(heard)
            if collapsed and _proper_name_subset(collapsed, target):
                dropped.append({"step":row["step"], "heard":row["recognized_text"],
                                "name":row["expected_name"], "score":row["expected_similarity"],
                                "actual_verified":row["passed"]})
            if row["passed"] and len(heard) != len(target):
                stricter_cost.append({"step":row["step"], "heard":row["recognized_text"],
                                      "name":row["expected_name"], "score":row["expected_similarity"]})
            if row["passed"] and any(part not in heard for part in target[1:-1]):
                missing_literal_middle.append({"step":row["step"], "heard":row["recognized_text"],
                                              "name":row["expected_name"], "score":row["expected_similarity"]})
        history.append({"wave":folder.name, "mode":plan["mode"], "cases":len(rows),
                        "clean_failed":[k for k,r in accepted.items() if not r["clean_passed"]],
                        "actual_ordered_subset_transcripts":dropped,
                        "additional_correct_verifications_lost_if_equal_component_count_required":stricter_cost,
                        "additional_correct_verifications_lost_if_literal_middle_tokens_required":missing_literal_middle,
                        "normalized_exact_by_condition":dict(Counter(r["condition"] for r in rows if r["normalized_exact"])),
                        "nonendpoint_by_condition":dict(Counter(r["condition"] for r in rows if r["outcome"] != "caller_final")),
                        "wrong_accounts":sum(r["wrong_account"] for r in rows),
                        "negative_proofs_tested":sum(r["negative_factor_combinations"] + len(r["negative_name_controls"]) for r in rows),
                        "negative_proofs_accepted":sum(len(r["accepted_negatives"]) for r in rows),
                        "condition_passed":dict(Counter(r["condition"] for r in rows if r["passed"]))})
    ranked = sorted(accepted.values(), key=lambda r:(r["minimum_margin"], r["clean_margin"], r["subject"]))
    all_clean = len(ranked) == 50 and all(r["clean_passed"] for r in ranked)
    final_directory_checks = []
    middle_deletion_controls = []
    if all_clean:
        people = fixture()["accounts"]
        identities = {k:[r["display_name"], r["date_of_birth"], r["mobile"][-4:]] for k,r in people.items()}
        if identities != plan["identities"]:
            raise ValueError("The current v2 bank directory differs from the last measured wave")
        # Replacements change the list of potential impostors for earlier successful WAVs.
        # Regrade their actual transcripts against the final bank without opening a speech service.
        with TemporaryDirectory() as td:
            for subject, trials in latest.items():
                parts = people[subject]["display_name"].split()
                for pos in range(1, len(parts) - 1):
                    hypothetical = " ".join(parts[:pos] + parts[pos+1:])
                    source = people[subject]
                    result = _verify(Path(td) / "bank.sqlite", hypothetical, source["date_of_birth"], source["mobile"][-4:])
                    middle_deletion_controls.append({"subject":subject, "synthetic_name":hypothetical,
                        "deleted_middle":parts[pos], "actual_bank_result":result, **_ablation(people,subject,hypothetical)})
                for condition, r in trials.items():
                    grade = _evaluate(people, subject, r["recognized_text"], Path(td) / "bank.sqlite")
                    final_directory_checks.append({"subject":subject, "condition":condition,
                        "source_wave":accepted[subject]["wave"], "wav_sha256":r["wav_sha256"],
                        "recognized_text":r["recognized_text"], "subset_ablation":_ablation(people,subject,grade["extracted_name"]),
                        **grade})
    complete = all_clean and all(not r["wrong_account"] and not r["accepted_negatives"]
                                 and (r["condition"] != "clean" or r["bank_result"].get("account_id") == r["subject"])
                                 and r["bank_matches_text_rule"] for r in final_directory_checks)
    return {"status":"ready" if complete else "replacement_or_review_required", "clean_passed":sum(r["clean_passed"] for r in ranked),
            "names":len(ranked), "hard_name":[r["subject"] for r in ranked[:20]] if complete else [],
            "margin_rule":"lowest across four conditions of observed target-name similarity minus threshold, then clean margin, then subject",
            "latest_name_observations":ranked, "final_directory_regrade":final_directory_checks,
            "simulated_middle_deletions":middle_deletion_controls, "waves":history}


def tag_record(report):
    if report["status"] != "ready" or len(report["hard_name"]) != 20 or any(w["mode"] != "live" for w in report["waves"]):
        raise ValueError("Name tags require fifty accepted live clean names and four observations per identity")
    people = fixture()["accounts"]
    tsv = "".join(f"{k}\t{normalize('NFC', people[k]['display_name'])}\n" for k in sorted(people))
    return {"fixture_names_sha256":sha256(tsv.encode("utf8")).hexdigest(), "hard_names":report["hard_name"],
            "selection":report["margin_rule"], "name_threshold":_NAME_THRESHOLD,
            "n_names":report["names"], "conditions":[c.value for c in Condition],
            "ranked_names":report["latest_name_observations"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wave", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--tags", type=Path, help="Write final hard-name tags only for a fully verified live directory")
    args = parser.parse_args()
    report = summarize(args.wave)
    atomic_lines(args.out, [report])
    if args.tags:
        atomic_lines(args.tags, [tag_record(report)])
    print(json.dumps({k:report[k] for k in ("status","clean_passed","names","hard_name")}))
