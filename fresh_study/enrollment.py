"""Keep the pre-authoring voice worker separate from the fresh-study operator."""

import json
from pathlib import Path
import sys

from battery.audio.conditions import MUSAN_SHA256
from runner.heldout_binding import _installed_packages, bind_heldout_worker
from runner.paired_profile import file_sha, model_contract
from runner.v2_eval import _verify_heldout_worker
from tools.live_receipt_funding import check, plan_sha256
from tools.public_release_qualification import arm_identity


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = Path("docs/evidence/release-qualification")
ENROLLMENT = EVIDENCE / "fresh-worker-enrollment.json"
ENROLLMENT_SHA256 = "bac058c28c7295b2ff6b1671f2ce5d80afda10b0df1578f7b47babecc91b636f"


def verify_worker(root=ROOT):
    """Verify actual loaded code, condition, model and dependencies before admission."""
    root = Path(root).resolve(strict=True)
    expected = json.loads((root / ENROLLMENT).read_bytes())
    digest = expected.pop("enrollment_sha256")
    check(digest == ENROLLMENT_SHA256 == plan_sha256(expected), "The qualified voice-worker enrollment changed")
    bound = bind_heldout_worker(ROOT, root, noisy=True)
    _verify_heldout_worker(bound, audio=True)
    model = model_contract(ROOT)
    measured = {
        "worker_runtime_sha256": bound.sha256, "source_files_sha256": plan_sha256(bound.sources),
        "source_file_count": len(bound.sources), "arm_identities": {v: arm_identity(v) for v in ("v0", "v2")},
        "grader_sha256": model["grader_sha256"], "model_id": model["model_id"],
        "model_profile_sha256": model["profile_sha256"], "reasoning_effort": model["reasoning_effort"],
        "noise_sha256": MUSAN_SHA256, "python_version": sys.version, "python_optimize": sys.flags.optimize,
        "packages": _installed_packages(),
    }
    check(all(expected[k] == value for k, value in measured.items()),
          "The installed voice worker differs from the pre-authoring enrollment")
    return {**expected, "enrollment_sha256": digest}


def controller_sha256(root=ROOT):
    """Seal the operator and its inputs independently of the enrolled voice policy."""
    root = Path(root).resolve(strict=True)
    amendment = json.loads((root / EVIDENCE / "fresh-study-scoring-amendment.json").read_bytes())
    enrolled = json.loads((root / ENROLLMENT).read_bytes())
    check(amendment["corrected_scorer_sha256_lf"] == file_sha(root / "fresh_study/scoring.py")
          and amendment["frozen_grader_sha256"] == enrolled["grader_sha256"]
          and amendment["worker_enrollment_sha256"] == ENROLLMENT_SHA256,
          "The fresh scoring amendment differs from its enrolled source")
    names = {"battery/SCENARIO-SPEC.md", "bank/name_tags.json", "docs/fresh-authoring/ADDENDUM.md",
             "tools/fresh_study_design.py", "tools/fresh_study_report.py",
             "tools/matched_input_speech.py", "tools/public_release_qualification.py", "tools/ranking_reversal.py",
             "tools/recompute_heldout_stats.py", "tools/regrade_public_mutations.py", "tools/voice_study_slots.py",
             (EVIDENCE / "common-cap-proposal.json").as_posix(),
             (EVIDENCE / "fresh-study-funding-approval.json").as_posix(),
             (EVIDENCE / "fresh-study-scoring-amendment.json").as_posix(), ENROLLMENT.as_posix()}
    names.update(p.relative_to(root).as_posix() for p in (root / "fresh_study").rglob("*.py"))
    for split in ("dev", "smoke"):
        names.update(p.relative_to(root).as_posix() for p in (root / "battery/scenarios" / split).glob("*.yaml"))
    check(all((root / name).resolve(strict=True).is_relative_to(root) for name in names),
          "Operator source must belong to the selected checkout")
    return plan_sha256({name: file_sha(root / name) for name in sorted(names)})
