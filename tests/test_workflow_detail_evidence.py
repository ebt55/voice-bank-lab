import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import soundfile as sf

from tools.workflow_detail_evidence import RATE, align_waveform, detail_evidence


AREA = Path(__file__).resolve().parents[1] / "docs/evidence"
CONTACT = AREA / "workflow-fix-voice-panel/public-voice-workflow-fix-v1-r1-contact"
DISPUTE = AREA / "identity-fix-voice-panel/public-voice-identity-fix-v1-r1-dispute"


def copy_contact(out):
    copy = Path(out)
    for name in ("browser.json", "speech.json", "audio.flac", "uplink.flac", "admission.json",
                 "caller-decisions.json", "trace.jsonl"):
        shutil.copyfile(CONTACT / name, copy / name)
    shutil.copytree(CONTACT / "caller", copy / "caller")
    return copy


class DetailProvenanceTests(unittest.TestCase):
    def test_recorded_correction_retains_the_unbound_prefix_and_corroborates_only_the_trusted_number(self):
        report = detail_evidence(CONTACT)
        self.assertEqual(report["schedule_status"], "recorded")
        nominal, corrected = report["details"]
        self.assertEqual([nominal["stimulus"], corrected["stimulus"]], ["mobile", "correct"])
        self.assertEqual(nominal["level"], "waveform_and_trusted_turns")
        self.assertEqual(corrected["level"], "waveform_with_partial_trusted_turns")
        self.assertEqual(nominal["turns"][0]["corroborated_mobile_numbers"], ["910123450781"])
        self.assertTrue(nominal["turns"][1]["waveform_and_trusted_turn"])
        first, second = corrected["turns"]
        self.assertIsNone(first["source_occurrence"])
        self.assertFalse(first["trusted_bank_turn"])
        self.assertTrue(first["physical_word_alignment"])
        self.assertFalse(first["waveform_and_trusted_turn"])
        self.assertLess(first["provider_word_samples"][0][0], first["overlapping_vad_spans"][0]["start_sample"])
        self.assertEqual(second["live_stt_segment_ids"], [7])
        self.assertEqual(second["bank_caller_seq"], 45)
        self.assertEqual(second["corroborated_mobile_numbers"], ["910123450789"])
        self.assertTrue(second["waveform_and_trusted_turn"])
        self.assertIn("Change my mobile to", second["script_clauses"][0])

    def test_a_trusted_number_without_its_decoded_speech_remains_bank_only(self):
        with TemporaryDirectory() as out:
            copy = copy_contact(out)
            raw, rate = sf.read(copy / "uplink.flac", dtype="int16")
            speech = json.loads((copy / "speech.json").read_bytes())
            number = speech["live_stt_segments"][6]["words"][-1]
            raw[round(rate*number[0]):round(rate*number[1])] = 0
            sf.write(copy / "uplink.flac", raw, rate, format="FLAC", subtype="PCM_16")
            corrected = detail_evidence(copy)["details"][1]
            self.assertEqual(corrected["level"], "bank_only")
            self.assertIsNone(corrected["alignment"])
            second = corrected["turns"][1]
            self.assertTrue(second["trusted_bank_turn"])
            self.assertEqual(second["recognized_mobile_numbers"], ["910123450789"])
            self.assertEqual(second["corroborated_mobile_numbers"], [])

    def test_earlier_purchase_amount_and_date_receive_the_same_test_and_keep_the_actual_wording(self):
        rows = {r["stimulus"]: r for r in detail_evidence(DISPUTE)["details"]}
        detail = rows["purchase_amount"]
        self.assertEqual(detail["level"], "waveform_and_trusted_turns")
        amount, date = detail["turns"]
        self.assertIn("24 paise", amount["script_clauses"][0])
        self.assertIn("24 pays", amount["recognized_text"])
        self.assertFalse(amount["verbatim_transcript"])
        self.assertIn("November thirteenth", date["recognized_text"])
        self.assertIn("Skylarm", date["recognized_text"])

    def test_changing_a_recognized_digit_on_trace_and_bank_cannot_derive_it_from_the_wav(self):
        with TemporaryDirectory() as out:
            copy = copy_contact(out)
            trace = [json.loads(line) for line in (CONTACT / "trace.jsonl").read_bytes().splitlines()]
            audit = next(e["events"] for e in trace if e["kind"] == "bank_audit")
            for e in [*trace, *audit]:
                if e["kind"] in ("caller", "caller_transcript") and e.get("input_turn_id") == 7:
                    e["text"] = e["text"].replace("910123450789", "910123450788")
            (copy / "trace.jsonl").write_text("\n".join(json.dumps(e) for e in trace), encoding="utf8")
            corrected = detail_evidence(copy)["details"][1]
            self.assertEqual(corrected["level"], "waveform_with_unproven_mobile_value")
            second = corrected["turns"][1]
            self.assertTrue(second["waveform_and_trusted_turn"])
            self.assertFalse(second["mobile_number_agrees"])
            self.assertEqual(second["corroborated_mobile_numbers"], [])

    def test_whole_correlation_cannot_hide_an_erased_active_piece_or_two_possible_offsets(self):
        random = np.random.default_rng(10)
        template = random.normal(0, 2000, RATE)
        observed = np.r_[np.zeros(4000), template, np.zeros(4000)]
        self.assertEqual(align_waveform(template, observed, 4000, 4000+RATE)["start_sample"], 4000)
        observed[4000+4800:4000+8000] = 0
        with self.assertRaisesRegex(ValueError, "active_part"):
            align_waveform(template, observed, 4000, 4000+RATE)
        with self.assertRaisesRegex(ValueError, "no_unique"):
            align_waveform(template, np.tile(template, 2), 0, 2*RATE)
