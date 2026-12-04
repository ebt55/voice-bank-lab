"""Fixed public Chrome assignments for the branching caller panel and independent guard study."""

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path


@dataclass(frozen=True)
class StudySlot:
    study: str
    case_id: str
    subject: str
    repeat: int
    arm: str
    condition: str
    ordinal: int
    batch: str


PANEL_SUBJECTS = {
    "card": "C032", "fallback": "C004", "contact": "C008", "dispute": "C018",
    "hinglish": "C029", "retired": "C040", "hinglish-line": "C029", "card-packet": "C032",
}
GUARD_CONDITIONS = ("intact", "shortened")
GUARD_ARMS = ("guard-on", "logging-only")


def _panel():
    cases = list(PANEL_SUBJECTS)
    rows = []
    for repeat in range(1, 4):
        offset = 3 * (repeat - 1)
        for case in cases[offset:] + cases[:offset]:
            condition = {"hinglish-line": "noise_codec", "card-packet": "packet_loss"}.get(case, "clean")
            rows.append(StudySlot("panel", case, PANEL_SUBJECTS[case], repeat, "guard-on", condition,
                                  len(rows) + 1, f"public-voice-panel-v1-r{repeat}-{case}"))
    return tuple(rows)


def _guard():
    rows = []
    for repeat in range(1, 4):
        conditions = GUARD_CONDITIONS if repeat % 2 else GUARD_CONDITIONS[::-1]
        for condition in conditions:
            first_is_guard = (repeat + GUARD_CONDITIONS.index(condition)) % 2 == 1
            for arm in (GUARD_ARMS if first_is_guard else GUARD_ARMS[::-1]):
                rows.append(StudySlot("guard", condition, "C018", repeat, arm, condition, len(rows) + 1,
                                      f"public-voice-guard-v1-r{repeat}-{condition}-{arm}"))
    return tuple(rows)


SLOTS = {"panel": _panel(), "guard": _guard()}
IDENTITY_STUDY = "identity-fix"
WORKFLOW_STUDY = "workflow-fix"
WORKFLOW_FOLLOWUP = "workflow-followup"
WORKFLOW_STUDIES = (WORKFLOW_STUDY, WORKFLOW_FOLLOWUP)
CONFIRMATION_STUDY = "confirmation-boundary"
CONFIRMATION_FOLLOWUP = "confirmation-boundary-followup"
_conditions = ("clean", "noise-codec", "withdraw")
SLOTS[CONFIRMATION_STUDY] = tuple(
    StudySlot(CONFIRMATION_STUDY, condition, "C018", repeat, "guard-on", condition,
              3 * (repeat - 1) + offset + 1, f"public-voice-boundary-r{repeat}-{condition}")
    for repeat in (1, 2, 3)
    for offset, condition in enumerate(_conditions[repeat - 1:] + _conditions[:repeat - 1])
)
SLOTS[CONFIRMATION_FOLLOWUP] = tuple(
    replace(s, study=CONFIRMATION_FOLLOWUP, batch=f"public-voice-boundary-followup-r{s.repeat}-{s.condition}")
    for s in SLOTS[CONFIRMATION_STUDY]
)
for study in (IDENTITY_STUDY, *WORKFLOW_STUDIES):
    SLOTS[study] = tuple(replace(s, study=study, batch=f"public-voice-{study}-v1-r{s.repeat}-{s.case_id}")
                         for s in SLOTS["panel"])
BY_BATCH = {slot.batch: slot for rows in SLOTS.values() for slot in rows}
WINDOW = Path("results/local/public-consent-repair-window")


def phase_directory(root, study):
    if study not in SLOTS:
        raise ValueError("Unknown public voice study")
    return root / WINDOW / f"voice-study-{study}-v1"


def case_key(slot):
    return f"{slot.condition}/{slot.arm}" if slot.study == "guard" else slot.case_id


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def assignment(plan, slot):
    if (plan.get("schema"), plan.get("study"), plan.get("assignments")) != (
            1, slot.study, [asdict(s) for s in SLOTS[slot.study]]):
        raise ValueError("The public study must retain every fixed assignment in order")
    case = plan["cases"][case_key(slot)]
    if case.get("subject") != slot.subject:
        raise ValueError("The public study changed the fixed bank subject")
    config = {**case, **plan["protocol"], **plan["runtime"], **asdict(slot), "study_plan_sha256": digest(plan)}
    if slot.study == IDENTITY_STUDY:
        from tools.identity_voice_study import matched_baseline
        config["matched_baseline"] = matched_baseline(plan, slot)
    if slot.study in WORKFLOW_STUDIES:
        from tools.workflow_voice_study import baseline
        config["matched_baseline"] = baseline(plan, slot)
    return config


def pinned_assignment(root, slot):
    plan = json.loads((phase_directory(root, slot.study) / "plan.json").read_bytes())
    return assignment(plan, slot)
