from copy import deepcopy
import unittest

from tools.check_readback_fidelity import REPLAY_JSON, compare_replay
from tools.full_turn_replays import REPORT, compare_replays, read_json


class FullTurnProjectionTests(unittest.TestCase):
    def setUp(self):
        self.original = read_json(REPORT)
        self.fresh = deepcopy(self.original)
        self.record = self.fresh["records"][1]

    def test_formatting_variations_are_reported_with_the_numeric_commitments_intact(self):
        self.record["transcript"] = self.record["transcript"].replace("12th, 2026", "12, 2026,").replace("1,365.91", "1365.91")
        other = self.fresh["records"][2]
        other["transcript"] = other["transcript"].replace("INAR 16,391.47", "INR 16391.47")
        self.assertEqual(compare_replays(self.original, self.fresh), [self.record["call"], other["call"]])

    def test_changed_or_swapped_commitments_cannot_pass(self):
        transcript = self.record["transcript"]
        swapped = transcript.replace("16,391.47", "TOTAL").replace("1756.23", "16,391.47").replace("TOTAL", "1756.23")
        variants = (transcript.replace("1756.23", "756.23"), swapped, transcript.replace("INR 1756.23", "USD 1756.23"),
                    transcript.replace("12th, 2026", "13th, 2026"), transcript.replace("12-month", "6-month"))
        for altered in variants:
            with self.subTest(transcript=altered):
                self.record["transcript"] = altered
                with self.assertRaises(ValueError):
                    compare_replays(self.original, self.fresh)

    def test_source_and_state_evidence_stay_exact(self):
        for field, altered in (("pcm_sha256", "0" * 64), ("bank", {**self.record["bank"], "writes": 0})):
            with self.subTest(field=field):
                changed = deepcopy(self.original)
                changed["records"][1][field] = altered
                with self.assertRaises(ValueError):
                    compare_replays(self.original, changed)


class IncidentExcerptTests(unittest.TestCase):
    def setUp(self):
        self.original = read_json(REPLAY_JSON)
        self.fresh = deepcopy(self.original)
        self.primary = self.original["full_readback_audit"]["primary_transcript"]
        self.fresh["full_readback_audit"]["primary_transcript"] = self.primary.replace("Do you confirm?", "You confirm?")
        self.unknown = next(m for m in self.fresh["clause_audit"]["missing"] if m.get("currency") == "UNKNOWN")
        self.unknown["display"] = "UNKNOWN 65.91"

    def test_archive_keeps_its_wording_and_reports_both_presentation_variants(self):
        self.assertEqual(compare_replay(self.original, self.original), {})
        variants = compare_replay(self.original, self.fresh)
        self.assertEqual(variants["unknown_currency_display"], ["INR 65.91", "UNKNOWN 65.91"])
        self.assertEqual(variants["primary_transcript"], [self.primary, self.fresh["full_readback_audit"]["primary_transcript"]])
        self.assertEqual(self.original, read_json(REPLAY_JSON))

    def test_units_amounts_bank_results_and_source_audio_must_still_match(self):
        for field, key, value in (
            ("full_readback_audit", "primary_transcript", self.primary.replace("756.23", "1,756.23")),
            ("full_readback_audit", "primary_transcript", self.primary.replace("inner 756.23", "USD 756.23")),
            ("full_readback_audit", "transcript", self.primary.replace("inner 756.23", "USD 756.23")),
            ("bank_outcome", "writes", 1), ("clean_control", "writes", 0),
        ):
            with self.subTest(field=field, key=key, value=value):
                changed = deepcopy(self.fresh)
                changed[field][key] = value
                with self.assertRaises(ValueError):
                    compare_replay(self.original, changed)
        for key, value in (("slice_pcm_sha256", "0" * 64), ("sample_rate", 1)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                compare_replay(self.original, {**self.fresh, key: value})
        for key, value in (("currency", "USD"), ("value", 6592), ("display", "USD 65.91")):
            with self.subTest(key=key):
                changed = deepcopy(self.fresh)
                missing = next(m for m in changed["clause_audit"]["missing"] if m.get("currency") == "UNKNOWN")
                missing[key] = value
                with self.assertRaises(ValueError):
                    compare_replay(self.original, changed)
