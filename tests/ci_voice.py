"""Run the required full offline suite and make missing voice dependencies visible in CI."""

from pathlib import Path
import sys
import unittest

from tools.export_public_repo import is_public_clean_export
from tools.package_evidence_release import has_bulk_evidence

ROOT = Path(__file__).resolve().parents[1]

BULK_DEPENDENT_TEST_MODULES = frozenset({
    "test_billing_observations",
    "test_cached_receipt_playout",
    "test_confirmation_followup",
    "test_confirmation_qualification_report",
    "test_confirmation_reply_edges",
    "test_delivery_model_audit",
    "test_delivery_model_report",
    "test_duplex_evidence_review",
    "test_duplex_model_trials",
    "test_guard_comparison",
    "test_identity_voice_study",
    "test_live_receipt_probe",
    "test_live_receipt_repair",
    "test_live_receipt_replay_qualification",
    "test_live_receipt_stages",
    "test_noisy_confirmation_consent",
    "test_noisy_confirmation_controls",
    "test_noisy_confirmation_replay",
    "test_nova_browser_source",
    "test_receipt_replay_grade",
    "test_voice_consent_ordering",
    "test_voice_latency_comparison",
    "test_voice_latency_funding",
    "test_withdrawal_onset",
    "test_workflow_affirmative_audio",
    "test_workflow_detail_evidence",
    "test_workflow_followup",
    "test_workflow_panel_audio",
    "test_workflow_qualification",
    "test_workflow_voice_study",
})

PRIVATE_ARCHIVE_ONLY_TEST_MODULES = frozenset({
    "test_paired_sizing_review",
    "test_paired_resource_decision",
    "test_calibration",
    "test_card_selection_recheck",
    "test_g1_contact_text",
    "test_g1_logic",
    "test_logic_preflight",
    "test_owner_waves",
    "test_receipt_model_pilot",
    "test_type_caps",
})


def _filter_suite(suite: unittest.TestSuite, excluded_modules: frozenset[str]) -> unittest.TestSuite:
    filtered = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            filtered.addTest(_filter_suite(item, excluded_modules))
        elif item.__class__.__module__.split(".")[0] not in excluded_modules:
            filtered.addTest(item)
    return filtered


if __name__ == "__main__":
    allow_voice_skips = "--allow-voice-skips" in sys.argv[1:]
    suite = unittest.defaultTestLoader.discover("tests")
    excluded: set[str] = set()
    if not has_bulk_evidence(ROOT):
        print("Notice: offloaded mode detected; running core unit suite without optional legacy bulk-waveform tests.", file=sys.stderr)
        excluded.update(BULK_DEPENDENT_TEST_MODULES)
    if is_public_clean_export(ROOT):
        print("Notice: Option B clean-history export detected; excluding private-archive sizing/seal tests.", file=sys.stderr)
        excluded.update(PRIVATE_ARCHIVE_ONLY_TEST_MODULES)
    if excluded:
        print(f"Notice: {len(excluded)} test modules excluded: {', '.join(sorted(excluded))}", file=sys.stderr)
        suite = _filter_suite(suite, frozenset(excluded))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.skipped and not allow_voice_skips:
        print("Required checks skipped", file=sys.stderr)
        for test, why in result.skipped:
            print(test, why, file=sys.stderr)
        sys.exit(1)
    sys.exit(not result.wasSuccessful())
