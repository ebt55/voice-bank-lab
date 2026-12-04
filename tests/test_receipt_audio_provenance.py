import copy
from importlib.util import find_spec
import json
import unittest


@unittest.skipUnless(find_spec("soundfile"), "requires the archive audio reader")
class ReceiptAudioProvenanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tools import receipt_audio_similarity
        cls.audio = receipt_audio_similarity
        cls.original = cls.audio.REPORT.read_bytes()
        cls.report = json.loads(cls.original)

    def test_measurements_must_match_the_immutable_original(self):
        altered = copy.deepcopy(self.report)
        receipt = next(call for call in altered["calls"] if "terminal_similarity" in call)
        receipt["terminal_similarity"]["independent_receipt"] = -1
        with self.assertRaisesRegex(ValueError, "measurements differ"):
            self.audio.verify_original(altered, self.original)
        with self.assertRaisesRegex(ValueError, "original receipt audio report has changed"):
            self.audio.verify_original(self.report, self.original + b"\n")

    def test_identical_measurements_keep_new_implementation_attributable(self):
        remeasured = copy.deepcopy(self.report)
        remeasured["implementation_sha256_lf"]["tools/duplex_evidence_review.py"] = "a" * 64
        self.audio.verify_original(remeasured, self.original)
        previous, current = self.audio.recheck_manifest(self.report), self.audio.recheck_manifest(remeasured)
        self.assertEqual(previous["measurements_sha256"], current["measurements_sha256"])
        self.assertNotEqual(previous["implementation_sha256_lf"], current["implementation_sha256_lf"])
