"""Replay archived name observations and exact-factor controls entirely offline."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from sys import path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
path.insert(0, str(ROOT))
from bank import Bank, name_matching as matcher
from bank.fixtures import fixture
from bank.otp import OTHER_NUMBER
from tools.verify_natural_probes import CONDITIONS, rows, wave_observations


ARCHIVE = ROOT / "docs/evidence/natural-callers/names"
OUTPUT = ARCHIVE / "matcher-recalibration.json"
SUMMARY = ARCHIVE / "matcher-recalibration.md"


def _normalize(name):
    return "".join(matcher.components(name))


def _policies(heard, names):
    legacy = {key for key, name in names.items() if matcher.legacy_match(heard, name)}
    return {"original":legacy, "candidate":set(matcher.matching_names(heard, names))}


def _resolve(candidates, people, proof):
    eligible = [key for key in candidates if tuple(people[key][1:]) == proof]
    return eligible[0] if len(eligible) == 1 else None


def _positives(observations, tags):
    groups = {label:{condition:Counter() for condition in CONDITIONS} for label in ("hard", "plain")}
    for row in observations:
        group = groups["hard" if row["subject"] in tags else "plain"][row["condition"]]
        group["count"] += 1
        for policy in ("original", "candidate"):
            group[policy] += row[policy] == row["subject"]
        group["missing_name"] += row["information"] == "no_name"
        group["missing_endpoint"] += row["information"] == "missing_endpoint"
    return groups


def _clip_results(raw, people):
    matrix = {label:Counter() for label in ("original", "candidate")}
    resolved = []
    names = {key:enrollment[0] for key, enrollment in people.items()}
    for wave, row in raw:
        subject, condition = row["subject"], row["condition"]
        heard = _normalize(row["extracted_name"])
        final = row["outcome"] == "caller_final" and row["onset_and_endpoint"]
        information = "missing_endpoint" if not final else "name" if heard else "no_name"
        usable = heard if final else ""
        own_proof = tuple(people[subject][1:])
        all_peers = set(people) - {subject}
        wrong_one_factor = ({(people[key][1], own_proof[1]) for key in all_peers}
                            | {(own_proof[0], people[key][2]) for key in all_peers}) - {own_proof}
        candidates = _policies(usable, names)
        positive = {_key:_resolve(keys, people, own_proof) for _key, keys in candidates.items()}
        for label, qualifying in candidates.items():
            counts = matrix[label]
            counts["forced_target_trials"] += len(all_peers)
            counts["forced_target_trials_with_name"] += len(all_peers) if usable else 0
            counts["forced_wrong_name_qualifications"] += len(all_peers & qualifying)
            counts["actual_peer_proof_trials"] += len(all_peers)
            counts["own_proof_trials"] += 1
            counts["own_proof_wrong_person"] += positive[label] not in (None, subject)
            counts["wrong_one_factor_trials"] += len(wrong_one_factor)
            counts["wrong_one_factor_accepts"] += sum(_resolve(qualifying, people, pair) is not None
                                                       for pair in wrong_one_factor)
            for peer in all_peers:
                peer_proof = tuple(people[peer][1:])
                output = _resolve(qualifying, people, peer_proof)
                counts["peer_proof_wrong_person"] += output not in (None, subject)
                counts["peer_proof_resolved_speaker"] += output == subject
                counts["same_pair_peer_trials"] += peer_proof == own_proof
        scored = sorted((matcher.score(usable, _normalize(name)), key) for key, name in names.items())
        other_score, other_id = next((score, key) for score, key in reversed(scored) if key != subject)
        resolved.append({"source_wave":wave, "step":row["step"], "subject":subject, "condition":condition,
                         "spoken_enrollment":row["expected_name"], "compared_enrollment":names[subject],
                         "recognized_name":row["extracted_name"], "information":information,
                         "name_similarity":round(matcher.score(usable, _normalize(names[subject])), 8),
                         "closest_other":other_id, "closest_other_score":round(other_score, 8), **positive})
    return resolved, matrix


def _perturb(value):
    return value[:-1] + ("x" if value[-1] != "x" else "z")


def _controls(people, prior):
    names = {key:enrollment[0] for key, enrollment in people.items()}
    by_name = {key:matcher.components(name) for key, name in names.items()}
    cases = [("missing_name", subject, "") for subject in people]
    for subject, parts in by_name.items():
        for index, part in enumerate(parts):
            cases.append(("one_component", subject, part))
            cases.append(("altered_one_component", subject, _perturb(part)))
            retained = "".join(parts[:index] + parts[index + 1:])
            kind = "middle_drop" if 0 < index < len(parts) - 1 else "edge_drop"
            cases.append((kind, subject, retained))
            cases.append(("altered_" + kind, subject, _perturb(retained)))
            if kind == "middle_drop":
                foreign = {peer[1] for key, peer in by_name.items()
                           if key != subject and len(peer) > 2 and peer[1] != part}
                for replacement in sorted(foreign):
                    mixed = "".join(parts[:index] + [replacement] + parts[index+1:])
                    cases.append(("foreign_middle", subject, mixed))
                    edited = _perturb(mixed)
                    cases.append(("foreign_middle_edited_tail", subject, edited))
                    cases.append(("foreign_middle_edited_edges", subject, _perturb(edited[::-1])[::-1]))
    cases.extend(("retired_exact_name", subject, _normalize(name)) for subject, name in sorted(prior))
    result = {}
    for kind, subject, heard in cases:
        proof = tuple(people[subject][1:])
        counts = result.setdefault(kind, Counter())
        counts["trials"] += 1
        for label, candidates in _policies(heard, names).items():
            bound = _resolve(candidates, people, proof)
            counts[label] += bound == subject
            counts[label + "_wrong_account"] += bound not in (None, subject)
    return result


def _run_bank(final, people):
    for row in final:
        subject = row["subject"]
        bank = Bank(subject_id=subject, caller_number=OTHER_NUMBER)
        try:
            proof = {"full_name":row["recognized_name"], "date_of_birth":people[subject][1],
                     "mobile_last4":people[subject][2]}
            recognized = bank.invoke("verify_identity", proof) if row["information"] == "name" else {}
            if recognized.get("account_id") != row["candidate"]:
                raise ValueError(f"Bank resolution for {subject}/{row['condition']} disagrees with name replay")
        finally:
            bank.close()


def report():
    archived = wave_observations(ARCHIVE)
    tags_path = ROOT / "bank/name_tags.json"
    tags = set(json.loads(tags_path.read_text(encoding="utf8"))["hard_names"])
    accounts = fixture()["accounts"]
    current = {key:[acc["display_name"], acc["date_of_birth"], acc["mobile"][-4:]] for key, acc in accounts.items()}
    nominations, raw_by_wave, provenance, historical_results = {}, {}, {}, []
    historical_matrix = {label:Counter() for label in ("original", "candidate")}
    previous_digest = None
    for wave in sorted({wave for wave, _ in archived}):
        folder = ARCHIVE / wave
        plan, = rows(folder / "plan.jsonl")
        people = plan["identities"]
        raw = [(wave, row) for (source, _), row in archived.items() if source == wave]
        if (plan["previous_checks_sha256"] != previous_digest or len(raw) != len(plan["cases"])
                or {r["step"] for _, r in raw} != {case["step"] for case in plan["cases"]}
                or any(people[r["subject"]][0] != r["expected_name"] for _, r in raw)):
            raise ValueError(f"Name provenance disagrees with {wave} plan")
        compared, matrix = _clip_results(raw, people)
        if any((r["original"] == r["subject"]) != old["passed"] for r, (_, old) in zip(compared, raw)):
            raise ValueError(f"Historical rule differs from observed bank outcome in {wave}")
        historical_results.extend(compared)
        for label in matrix:
            historical_matrix[label].update(matrix[label])
        nominations.update({(r["subject"],r["condition"]):(wave, r) for _, r in raw})
        raw_by_wave[wave] = compared
        provenance[wave] = {filename:sha256((folder / filename).read_bytes()).hexdigest()
                            for filename in ("plan.jsonl", "checks.jsonl", "waveforms.zip")}
        previous_digest = provenance[wave]["checks.jsonl"]
    if (len(archived) != 296 or len(tags) != 20 or set(nominations) != {(key,c) for key in current for c in CONDITIONS}
            or any(current[r["subject"]][0] != r["expected_name"] for _, r in nominations.values())):
        raise ValueError("Expected all 296 observations and the fixed 200 final-directory observations")
    latest = [nominations[subject,condition] for subject in sorted(current) for condition in CONDITIONS]
    final, final_matrix = _clip_results(latest, current)
    _run_bank(final, current)
    all_current, all_current_matrix = _clip_results(list((wave, row) for (wave, _), row in archived.items()), current)
    retired = [row for row in all_current if row["spoken_enrollment"] != row["compared_enrollment"]]
    cohorts = [tuple(proof[1:]) for proof in current.values()]
    collisions = [[key for key, proof in current.items() if tuple(proof[1:]) == pair]
                  for pair, count in Counter(cohorts).items() if count > 1]
    frontier = {}
    for label, change in (("whole_0.67", {"WHOLE_THRESHOLD":.67}), ("component_two_thirds", {"COMPONENT_THRESHOLD":2/3}),
                          ("all_components", {"COVERAGE":1.0})):
        with patch.multiple(matcher, **change):
            variant, negative = _clip_results(latest, current)
        frontier[label] = {"final_groups":_positives(variant, tags),
                           "forced_wrong_name_qualifications":negative["candidate"]["forced_wrong_name_qualifications"]}
    return {"schema":1, "analysis":"offline in-sample matcher replay",
            "original_rule":{"whole_minimum":matcher.LEGACY_THRESHOLD, "reject_proper_subsets":True},
            "candidate_rule":{"whole_minimum":matcher.WHOLE_THRESHOLD, "minimum_margin":matcher.MARGIN,
                              "component_minimum":matcher.COMPONENT_THRESHOLD, "coverage_minimum":matcher.COVERAGE,
                              "near_middle_drop_edits":matcher.OMISSION_EDITS, "outer_anchor_edits":matcher.ANCHOR_EDITS,
                              "anchored_interior_consonant_key_minimum":2, "supported_adjacent_minimum":2},
            "hard_names_fixed":sorted(tags), "tag_file_sha256":sha256(tags_path.read_bytes()).hexdigest(),
            "provenance":provenance, "shared_exact_factor_groups":collisions,
            "replayed_live_name_observations":len(historical_results), "bank_offline_rows_checked":len(final),
            "all_contemporary_groups":_positives(historical_results, tags),
            "per_wave":{wave:_positives(wave_rows, tags) for wave, wave_rows in raw_by_wave.items()},
            "final_groups":_positives(final,tags), "final_directory_rows":final,
            "negative_matrix":{"contemporary_296":historical_matrix, "final_directory_296":all_current_matrix,
                               "final_directory_200":final_matrix},
            "maximum_nontarget_similarity":{"contemporary_296":max(r["closest_other_score"] for r in historical_results),
                                            "final_directory_296":max(r["closest_other_score"] for r in all_current)},
            "strictness_controls":_controls(current, {(r["subject"],r["spoken_enrollment"]) for r in retired}),
            "retired_transcripts_against_final_enrollment":{"count":len(retired),
                         **{label:sum(row[label] == row["subject"] for row in retired)
                            for label in ("original", "candidate")}}, "frontier":frontier}


def markdown(result):
    final = result["final_groups"]
    strict = result["strictness_controls"]
    history = result["negative_matrix"]["contemporary_296"]["candidate"]
    subjects = {row["subject"] for row in result["final_directory_rows"]}
    fixed = set(result["hard_names_fixed"])
    data = {(r["subject"],r["condition"]):r for r in result["final_directory_rows"]}
    document = [
        "# Fallback name matcher and exact-factor controls",
        "",
        "Run `python tools/recalibrate_name_matching.py --check`. The replay reads the archived plans, raw checks and "
        "waveforms, verifies their digests and runs the current bank against all 200 retained inputs with exact DOB "
        "and suffix. It replays all 296 live STT observations, including 96 for earlier name nominations. The "
        "original outcomes are preserved. No new audio was recognized for this comparison. [Machine-readable results](matcher-recalibration.json)",
        "",
        "The 20 hard and 30 plain tags were selected under the original rule. They retain their original subjects, "
        "rankings and file digest. This is an in-sample comparison on one set of synthetic speech recordings. "
        "The plain result gives no assurance about a new recording, voice or speaker.",
        "",
        "## Final observations by condition",
        "",
        "| Cohort | Clean original → revised | Noise | Codec | Noise and codec |",
        "| --- | --- | --- | --- | --- |",
    ]
    for group, conditions in final.items():
        values = [f"{c['original']}/{c['count']} → {c['candidate']}/{c['count']}" for c in (conditions[s] for s in CONDITIONS)]
        document.append(f"| {group} | " + " | ".join(values) + " |")
    document += [
        "",
        "The hard cohort had six carrier-only finals in combined noise and codec. Across all 296 earlier and final "
        "observations there were ten carrier-only finals. Those transcripts provide no name proof. Other hard finals "
        "lost components or were unrelated; recognized “Connor” and “Jordan” remain refusals for their intended subjects. "
        "Each caller must still speak the full name. When the recording provides insufficient evidence, ask the caller to "
        "repeat it clearly or spell it and apply the existing verification and handoff rules. The replay did not measure those recovery turns.",
        "",
        "## Negative and shortened-name controls",
        "",
        f"The revised rule accepted {history['forced_wrong_name_qualifications']:,}/{history['forced_target_trials']:,} "
        "observed nontarget inputs when testing each target's name independently. "
        f"Of those pairings, {history['forced_target_trials_with_name']:,} contained recovered name text. "
        "Combining those transcriptions with each peer's "
        f"actual exact factors resolved a wrong person in {history['peer_proof_wrong_person']:,}/{history['actual_peer_proof_trials']:,} "
        f"cases. Single-factor substitutions accepted {history['wrong_one_factor_accepts']:,}/{history['wrong_one_factor_trials']:,}. "
        "The same exact DOB and mobile suffix occur for C001 and C031; the name still controls which account can verify. "
        "The final roster replay had zero wrong-person matches as well. The archive covers the enrolled directory and these particular transcripts.",
        "",
        "| Deliberate control with exact factors | Trials | Original accepted for subject | Revised accepted for subject |",
        "| --- | ---: | ---: | ---: |",
    ]
    control_names = {"missing_name":"Empty name", "one_component":"One component", "altered_one_component":"One component with one edit",
                     "edge_drop":"Omitted first or last component", "altered_edge_drop":"Same outer deletion with one edit",
                     "middle_drop":"Omitted middle component", "altered_middle_drop":"Same middle deletion with one edit",
                     "foreign_middle":"Replaced middle with a peer's middle",
                     "foreign_middle_edited_tail":"Peer middle with one final-letter edit",
                     "foreign_middle_edited_edges":"Peer middle with one edit at each edge",
                     "retired_exact_name":"Earlier enrolled name for the same account"}
    for label, counts in strict.items():
        document.append(f"| {control_names[label]} | {counts['trials']:,} | {counts['original']:,} | {counts['candidate']:,} |")
    document += [
        "",
        "Partials carry risk when the exact factors already belong to the target. Two compatible components can pass "
        "despite an omitted outer component, a changed middle, or an earlier similar enrollment. The bank checks name "
        "evidence in addition to both exact factors. This is a fictional verification policy, with no speaker authentication.",
        "",
        "Raising the minimum whole score from 0.66 to 0.67 loses one retained plain combined-condition observation. "
        "Requiring a two-thirds score for each supported component loses one plain codec observation. Requiring support "
        "for all enrolled components rejects more deliberate omissions and misses genuine transcripts with lost components. "
        "The archived machine-readable results include all three alternatives.",
        "",
        "## Final 50 × 4 panel",
        "",
        "Cells show original/revised name verification, with `1` for accepted and `0` for refused. Each is one saved live STT observation.",
        "",
        "| Subject | Tag | Enrollment | Source wave | Clean | Noise | Codec | Noise and codec |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for subject in sorted(subjects, key=lambda key:(key not in fixed,key)):
        first = data[subject, CONDITIONS[0]]
        flags = [f"{int(data[subject,c]['original'] == subject)}/{int(data[subject,c]['candidate'] == subject)}" for c in CONDITIONS]
        cells = [subject, "hard" if subject in fixed else "plain", first["compared_enrollment"], first["source_wave"], *flags]
        document.append("| " + " | ".join(cells) + " |")
    return "\n".join(document) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUTPUT)
    parser.add_argument("--summary", type=Path, default=SUMMARY)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    result = report()
    raw = json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    rendered = markdown(result)
    if args.check:
        if args.out.read_text(encoding="utf8") != raw or args.summary.read_text(encoding="utf8") != rendered:
            raise SystemExit("Name matcher report changed")
    else:
        args.out.write_text(raw, encoding="utf8", newline="\n")
        args.summary.write_text(rendered, encoding="utf8", newline="\n")
    print(json.dumps({key:result[key] for key in ("final_groups", "strictness_controls", "retired_transcripts_against_final_enrollment")}, indent=2))


if __name__ == "__main__":
    main()
