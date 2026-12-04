"""Deterministic enrollment from the published development corpus and its public history."""

from collections import defaultdict
from hashlib import sha256
import subprocess

from battery.scenario import load_pack
from battery.schema import TYPES
from runner.plan import check_pack, corpus_digest
from tools.live_receipt_funding import plan_sha256


HISTORY = "f56a319d1be1371a91dbfc748c8d79899f419a3d"
DEV_SHA = "1ff894f1f088b6070302646ec6a82c1db0df98ef8d370223175b135b91e54584"
SEED = "public-dev-luna-paired-2026-11-29-v1"
SELECTION_SHA = "6b907a4ae7de10a380a9826b200a27fcaca1973b5513cbc3b1060435b11a85bd"
# Only these public evidence collections were in the development history at enrollment.
PUBLIC = (
    "branching-voice-panel", "browser-connection", "duplex-card-recheck", "duplex-delivery-pilot",
    "duplex-model-pilot", "identity-fix-voice-panel", "live-guard-comparison", "live-speech-receipt",
    "live-speech-receipt-after", "live-speech-receipt-final", "live-speech-receipt-stages", "logic-preflight",
    "natural-callers", "noisy-confirmation-repair", "overlap-study", "receipt-render-recovery", "sitting1",
    "spoken-receipts", "telemetry", "voice-latency-round2", "voice-luna-card-check", "voice-luna-repair",
    "voice-luna-responses", "voice-workflow-qa", "withdrawal-repair", "workflow-fix-voice-panel",
    "workflow-followup-voice-panel")


def historical_references(root, ids):
    # An ID referenced in an operator doc, code test, acoustic probe or diagnostic is excluded too.
    paths = ["docs/evidence/" + directory for directory in PUBLIC]
    paths += [":(glob)docs/*.md", "STATUS.md", "HANDOFF.md", "agent", "tests", "tools", "runner", "web"]
    expression = "dev-(" + "|".join(TYPES) + ")-[a-z0-9-]+"
    result = subprocess.run(["git", "-C", str(root), "grep", "-I", "--no-color", "-o", "-E",
                             expression, HISTORY, "--", *paths], capture_output=True, check=False)
    if result.returncode != 0:
        raise ValueError("The public evidence snapshot could not be verified")
    referenced = defaultdict(set)
    for line in result.stdout.decode("utf-8").splitlines():
        revision, path, matched = line.split(":", 2)
        if revision != HISTORY:
            raise ValueError("Unexpected public history revision")
        if matched in ids:
            referenced[matched].add(path)
    return {case: sorted(sources) for case, sources in sorted(referenced.items())}


def enrollment(root):
    folder = root / "battery/scenarios/dev"
    if corpus_digest(folder) != DEV_SHA:
        raise ValueError("Public development corpus differs from the predeclared 140-case digest")
    pack = load_pack(folder, "dev")
    check_pack(pack, "dev")
    excluded = historical_references(root, {s["id"] for s in pack})
    selected, eligibility = [], {}
    for kind in TYPES:
        candidates = [s for s in pack if s["type"] == kind and s["id"] not in excluded]
        if not candidates:
            raise ValueError(f"No previously unreferenced public cases for {kind}")
        def rank(s):
            return sha256((SEED + "\0" + kind + "\0" + s["id"]).encode()).hexdigest()
        case = min(candidates, key=rank)
        selected.append(case)
        eligibility[kind] = {"eligible": len(candidates), "scenario_id": case["id"], "rank_sha256": rank(case)}
    provenance = {"seed": SEED, "history_commit": HISTORY, "dev_pack_sha256": DEV_SHA,
                  "source_scope": list(PUBLIC), "excluded_references": excluded,
                  "known_public_cases": len(pack), "selected_by_type": eligibility,
                  "rule": "Lowest SHA-256(seed NUL type NUL id) per type after exact public ID exclusions."}
    if plan_sha256(provenance) != SELECTION_SHA:
        raise ValueError("Public enrollment no longer reproduces its sealed selection")
    return selected, {**provenance, "selection_sha256": SELECTION_SHA}
