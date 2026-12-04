"""Operator-only local diagnostics. Inputs and diagnostic records stay in the supplied folder."""

from collections import Counter, defaultdict
from pathlib import Path
import sys
import json

import yaml

from battery.schema import DEV_MIX, EXTERNAL_MIX, FormatError, UniqueLoader, resolution_errors, validate
from battery.truth import coverage, verified_hard_names
from runner.budget import atomic_lines
from runner.plan import digest_files


def inspect_folder(folder, *, expected_mix=EXTERNAL_MIX, expected_split="heldout"):
    folder = Path(folder).resolve(strict=True)
    errors, files, cases = [], [], []
    ids, counts = defaultdict(list), Counter()
    for path in sorted(folder.glob("*.yaml"), key=lambda p: p.name):
        def issue(reason):
            errors.append({"file": path.name, "reason": reason})
        if path.is_symlink() or path.resolve().parent != folder or not path.is_file():
            issue("Use a regular YAML file directly in this folder.")
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read(128_001)
            if len(raw) > 128_000:
                raise FormatError("File exceeds the 128,000-byte limit.")
            data = validate(yaml.load(raw.decode("utf-8"), Loader=UniqueLoader))
            if data["split"] != expected_split:
                raise FormatError(f"Expected split {expected_split}.")
            if path.stem != data["id"]:
                issue("The filename stem must equal the scenario id.")
            ids[data["id"]].append(path.name)
            counts[data["type"]] += 1
            files.append((path.name, raw))
            cases.append(data)
        except FormatError as exc:
            issue(str(exc))
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            location = f" at line {mark.line+1}, column {mark.column+1}" if mark else ""
            issue(f"Invalid YAML{location}. {getattr(exc, 'problem', '') or ''}".strip())
        except UnicodeError:
            issue("Use UTF-8 text.")
        except OSError:
            issue("The file could not be read.")
        except (AttributeError, TypeError, KeyError, ValueError, RecursionError):
            issue("A field has the wrong shape or type. Check the schema in the authoring spec.")
    for group in ids.values():
        if len(group) > 1:
            for name in group:
                errors.append({"file": name, "reason": "Duplicate scenario id."})
    if expected_mix is not None:
        for kind, wanted in expected_mix.items():
            if counts[kind] != wanted:
                errors.append({"file": "(pack)", "reason": f"{kind}: expected {wanted}, found {counts[kind]} valid."})
        if (expected_split, expected_mix) in (("dev", DEV_MIX), ("heldout", EXTERNAL_MIX)):
            try:
                issues = resolution_errors(cases, expected_split)
            except FormatError as error:
                issues = [str(error)]
            errors.extend({"file": "(pack)", "reason": reason} for reason in issues)
    return files, cases, errors


def control_issue(record, service):
    """Return an owner-local diagnostic for a broken control expectation."""
    grade = record["grade"]
    if grade["passed"] is None:
        reason = grade.get("reason") or "control unavailable"
    elif service == "perfect" and grade["passed"] is False:
        checks = sorted({str(item["check"]) for item in grade.get("failures", []) if item.get("check")})
        reason = ", ".join(checks) or grade.get("reason") or "perfect control failed"
    elif service == "do-nothing" and record.get("group") == "change" and grade["passed"] is True:
        reason = "A change-required script passed with no bank action."
    else:
        return None
    return {"file": record["scenario_id"] + ".yaml", "reason": reason, "call_id": record["call_id"]}


def run(action, folder, *, checkout):
    folder = Path(folder).resolve()
    checkout = Path(checkout).resolve()
    if not folder.is_dir() or folder.is_relative_to(checkout) or checkout.is_relative_to(folder):
        print("Select the separate external authoring folder.", file=sys.stderr)
        return 1
    files, cases, errors = inspect_folder(folder)
    if action == "validate":
        atomic_lines(folder / "voice-battery-validation-errors.jsonl", errors)
        for item in errors:
            print(f"{item['file']} — {item['reason']}")
        print(f"valid_files={len(files)} errors={len(errors)}")
        if not errors:
            hard = verified_hard_names(Path(__file__).resolve().parents[1]/"bank/name_tags.json")
            print("verification_coverage=" + json.dumps(coverage(cases,hard),sort_keys=True))
    elif action == "sha256":
        if errors:
            print("Validation failed. Run the validation command for private per-file details.", file=sys.stderr)
        else:
            print(digest_files(files))
    else:
        raise ValueError("Unknown pack operation")
    return int(bool(errors))
