"""Private-window tests use a real temporary ledger and invented speech sockets."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from runner.budget import Bound, Ledger, atomic_lines, attempt_ticket, speech_cost_nusd
from runner.deepgram_billing import _summarize
from tests.test_calibration import measured_speech
from tools import matched_input_speech as preparation, matched_input_window as window
from tools.live_receipt_funding import plan_sha256, read


class MeterFixture:
    def __init__(self):
        self.balance_reads = self.usage_reads = self.charge = 0
        self.requests = []
        self.fail_usage = False

    def observe_balance(self, _root):
        self.balance_reads += 1
        return {"utc": datetime.now(timezone.utc).isoformat(), "project_fingerprint": "invented-meter-project",
                "total_usd": str(Decimal(9) - Decimal(self.charge) / 10**9), "precision_usd": "0.01"}

    def observe_usage(self, _root, start, end, *, include_request_meters):
        self.usage_reads += 1
        if self.fail_usage:
            raise ValueError("fixture unavailable")
        result = _summarize(self.requests, "invented", window._utc(start), window._utc(end),
                            include_request_meters=include_request_meters)
        return {**result, "start_utc": start, "end_utc": end, "utc": datetime.now(timezone.utc).isoformat(),
                "project_fingerprint": "invented-meter-project", "provider_cost_resolution_usd": "0.00001"}


class MatchedInputWindowTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.out = window.private_out(self.root)
        self.evidence = self.root / "published"
        self.reader = MeterFixture()
        self.ledger = Ledger(self.root / "results", calibration=True)
        self.save(self.root / "results/local/limits.json", {"credit_only": True, "openai_cap": "72", "dg_source_cap": "190"})
        protocol = {"all_in_limit_nusd": preparation.TOTAL, "nodes": {}}
        protocol["protocol_sha256"] = plan_sha256(protocol)
        self.save(self.evidence / "protocol.json", protocol)
        manifest = {"schema": 1, "protocol_sha256": protocol["protocol_sha256"], "nodes": {}}
        manifest["manifest_sha256"] = plan_sha256(manifest)
        self.manifest = manifest
        self.save(self.evidence / "recognized.json", manifest)
        self.receipt = self.root / "results/local/matched-input-speech/settlement.json"
        self.save(self.receipt, {"status": "posted", "end_utc": "2026-11-01T00:00:00+00:00",
                                 "protocol_sha256": protocol["protocol_sha256"], "recognition_manifest_sha256": manifest["manifest_sha256"],
                                 "requests": 1, "asr_nusd": 200, "caller_synthesis_nusd": 100})
        self.slots = [{"slot": i + 1, "case": f"example-{i}", "arm": "v0" if i % 2 == 0 else "v1",
                       "mode": "clean_audio" if i < 26 else "authored_text"} for i in range(78)]
        self.save(self.evidence / "assignments.json", {"plan_sha256": "fixture-plan", "assignments": self.slots})
        self.enterContext(patch.object(preparation, "PROTOCOL", self.evidence / "protocol.json"))
        self.enterContext(patch("runner.matched_input_pilot.ASSIGNMENTS", self.evidence / "assignments.json"))

    @staticmethod
    def save(path, data):
        atomic_lines(path, [data])

    def open(self):
        return window.open_window(self.root, evidence=self.evidence, reader=self.reader)

    def close(self):
        return window.close_window(self.root, reader=self.reader)

    def populate(self, chars, *, zero_first=False):
        seconds = 1
        now = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self.out / ".run.sqlite")) as db:
            db.executescript("CREATE TABLE run(id text,config text); CREATE TABLE jobs(id integer,plan text,state text,attempt integer,record text);")
            db.execute("INSERT INTO run VALUES (?,?)", ("fixture", json.dumps({
                "plan_sha256": "fixture-plan", "recognized_manifest_sha256": plan_sha256(self.manifest)})))
            for index in range(78):
                audio = index < 26
                record = {}
                if audio:
                    characters = 0 if zero_first and index == 0 else chars
                    units = measured_speech(seconds, characters)
                    listen, speak = f"fixture-listen-{index}", f"fixture-speak-{index}"
                    units["request_meters"] = {"stt": [{"fingerprint": sha256(listen.encode()).hexdigest(), "samples": 16000}],
                                               "tts": [{"fingerprint": sha256(speak.encode()).hexdigest(), "characters": characters}]}
                    record = {"llm_nusd": 2000, "speech_billing": units}
                    ticket = attempt_ticket("fixture", index, 1)
                    self.ledger.reserve("fixture", [(ticket, Bound(llm=5000, deepgram=40_000_000))])
                    self.ledger.audio_estimate(ticket, record)
                    for kind, identity, amount in (("listen", listen, speech_cost_nusd(1, 0)), ("speak", speak, characters * 30000)):
                        response = {"completed": True, "details": {"usd": str(Decimal(amount) / 10**9), "total_audio": "1"},
                                    "tts_details": {"speech_segments": [{"characters": characters}]}}
                        self.reader.requests.append({"request_id": identity, "project_uuid": "invented", "created": now,
                                                     "path": "/v1/" + kind, "response": response})
                        self.reader.charge += amount
                slot = self.slots[index]
                condition = "clean" if audio else "text"
                scenario = {"id": slot["case"], "_version": slot["arm"], "_input_mode": slot["mode"]}
                record.update(scenario_id=slot["case"], agent_version=slot["arm"], input_mode=slot["mode"],
                              call_id=f"fixture-{index+1}", attempt=1, condition=condition)
                db.execute("INSERT INTO jobs VALUES (?,?,?,?,?)",
                           (index, json.dumps([scenario, condition, 1]), "done", 1, json.dumps(record)))
            db.commit()

    def test_open_requires_posted_matching_preparation_and_reuses_exact_opening(self):
        valid = read(self.receipt)
        for wrong in ({**valid, "status": "pending"}, {**valid, "recognition_manifest_sha256": "changed"}):
            self.save(self.receipt, wrong)
            with self.assertRaises(window.WindowError):
                self.open()
        self.assertEqual(self.reader.balance_reads, 0)
        self.save(self.receipt, valid)
        self.assertEqual(self.open()["status"], "open")
        before = (self.out / "opening.json").read_bytes()
        self.assertEqual(self.open()["status"], "open")
        self.assertEqual((self.out / "opening.json").read_bytes(), before)
        self.assertEqual(self.reader.balance_reads, 1)
        self.assertEqual(self.close()["status"], "incomplete")
        self.assertFalse((self.out / "ended.json").exists())
        self.assertEqual(self.reader.usage_reads, 0)

    def test_request_substitution_retains_then_exact_matches_post_once(self):
        self.open()
        self.populate(500)
        held = self.ledger.balances()
        original = self.reader.requests[0]["request_id"]
        self.reader.requests[0]["request_id"] = "different-fixture-socket"
        first = self.close()
        self.assertEqual((first["status"], first["retained_holds"]), ("decision_required", True))
        self.assertEqual(self.ledger.balances(), held)
        self.reader.requests[0]["request_id"] = original
        decision = self.close()
        self.assertEqual(decision["status"], "posted")
        self.assertEqual(decision["console_drop_nusd"], self.reader.charge)
        self.assertEqual((decision["identity_matched_requests"], decision["counter_only_requests"]), (52, 0))
        self.assertNotIn("project_fingerprint", json.dumps(decision))
        self.assertNotIn("invented-meter-project", json.dumps(decision))
        settled = self.ledger.balances()
        readings = self.reader.balance_reads, self.reader.usage_reads
        (self.out / "billing-decision.json").unlink()
        self.assertEqual(window.status(self.root)["status"], "posted")
        self.assertEqual(self.close(), decision)
        self.assertEqual(self.ledger.balances(), settled)
        self.assertEqual((self.reader.balance_reads, self.reader.usage_reads), readings)

    def test_small_verified_post_keeps_full_reservations_and_fixed_end_on_retry(self):
        self.open()
        self.populate(1)
        held = self.ledger.balances()
        self.reader.fail_usage = True
        self.assertTrue(self.close()["retained_holds"])
        end = (self.out / "ended.json").read_bytes()
        self.reader.fail_usage = False
        result = self.close()
        self.assertEqual(result["status"], "deferred_to_first_measured_wave")
        self.assertTrue(result["retained_holds"])
        self.assertEqual((self.out / "ended.json").read_bytes(), end)
        self.assertEqual(self.ledger.balances(), held)

    def test_clock_alignment_requires_exact_same_project_request_set(self):
        self.open()
        self.populate(500)
        start = window._utc(read(self.out / "opening.json")["utc"])
        self.reader.requests[0]["created"] = (start - timedelta(seconds=20)).isoformat()
        extra = {**self.reader.requests[0], "request_id": "outside-fixture-request"}
        self.reader.requests.append(extra)
        self.assertEqual(self.close()["status"], "decision_required")
        self.reader.requests.pop()
        observe = self.reader.observe_usage
        def other_project(root, first, end, **options):
            result = observe(root, first, end, **options)
            if window._utc(first) < start:
                result["project_fingerprint"] = "different-fixture-project"
            return result
        with patch.object(self.reader, "observe_usage", side_effect=other_project):
            self.assertEqual(self.close()["status"], "decision_required")
        decision = self.close()
        self.assertEqual((decision["status"], decision["provider_query_padding_seconds"]), ("posted", 90))
        self.assertEqual(decision["identity_matched_requests"], 52)
        evidence = read(self.out / "acoustic-billing-observation.json")["usage"]
        self.assertEqual(evidence["narrow_requests"], 51)
        self.assertEqual(window._utc(evidence["provider_query_start_utc"]), start - timedelta(seconds=90))
        before = self.reader.usage_reads
        self.assertEqual(self.close(), decision)
        self.assertEqual(self.reader.usage_reads, before)

    def test_missing_local_identity_cannot_be_replaced_by_widened_time_search(self):
        self.open()
        self.populate(500)
        start = window._utc(read(self.out / "opening.json")["utc"])
        self.reader.requests[0]["created"] = (start - timedelta(seconds=20)).isoformat()
        with closing(sqlite3.connect(self.out / ".run.sqlite")) as db:
            record = json.loads(db.execute("SELECT record FROM jobs WHERE id=0").fetchone()[0])
            record["speech_billing"]["request_meters"]["stt"][0]["fingerprint"] = None
            db.execute("UPDATE jobs SET record=? WHERE id=0", (json.dumps(record),))
            db.commit()
        self.assertEqual(self.close()["status"], "decision_required")
        self.assertEqual(self.reader.usage_reads, 1)

    def test_sidecar_alone_cannot_report_a_posted_charge(self):
        self.open()
        self.save(self.out / "billing-decision.json", {"status": "posted"})
        self.assertEqual(window.status(self.root)["status"], "decision_required")

    def test_first_and_retry_socket_receipts_reconcile_under_distinct_tickets(self):
        self.open()
        self.populate(500)
        first_ticket, retry_ticket = (attempt_ticket("fixture", 0, n) for n in (1, 2))
        with closing(sqlite3.connect(self.out / ".run.sqlite")) as journal:
            first = json.loads(journal.execute("SELECT record FROM jobs WHERE id=0").fetchone()[0])
            self.save(self.out / "speech-attempts" / (first_ticket + ".json"), first)
            retry = {**first, "attempt": 2, "speech_billing": {**first["speech_billing"], "request_meters": {}}}
            for kind, metadata, unit in (("stt", self.reader.requests[0], "samples"), ("tts", self.reader.requests[1], "characters")):
                identity = "retried-" + metadata["request_id"]
                self.reader.requests.append({**metadata, "request_id": identity})
                submitted = first["speech_billing"]["request_meters"][kind][0][unit]
                retry["speech_billing"]["request_meters"][kind] = [{unit: submitted, "fingerprint": sha256(identity.encode()).hexdigest()}]
            self.reader.charge += first["speech_billing"]["regular_nusd"]
            self.ledger.reserve("fixture", [(retry_ticket, Bound(llm=5000, deepgram=40_000_000))])
            # Model a crash between the successful terminal journal write and ledger.audio_estimate.
            journal.execute("UPDATE jobs SET attempt=2,record=? WHERE id=0", (json.dumps(retry),))
            journal.commit()
        decision = self.close()
        self.assertEqual((decision["status"], decision["complete_attempts"], decision["identity_matched_requests"]),
                         ("posted", 27, 54))
        self.assertEqual(decision["console_drop_nusd"], self.reader.charge)
        self.assertTrue(window.speech_tickets(self.out)[1] >= {first_ticket, retry_ticket})

    def test_padding_only_adds_known_ids_and_residual_zero_can_have_no_official_request(self):
        self.open()
        self.populate(500, zero_first=True)
        start = window._utc(read(self.out / "opening.json")["utc"])
        inside = self.reader.requests[0]["created"]
        outside = (start - timedelta(seconds=20)).isoformat()
        # One failed attempt supplied complete counters and no request identities.
        with closing(sqlite3.connect(self.out / ".run.sqlite")) as db:
            raw = json.loads(db.execute("SELECT record FROM jobs WHERE id=0").fetchone()[0])
            raw["speech_billing"].pop("request_meters")
            db.execute("UPDATE jobs SET record=? WHERE id=0", (json.dumps(raw),))
            db.commit()
        self.reader.requests[2]["created"] = outside  # independent known boundary request
        self.reader.requests[0]["created"] = outside  # a counter-only request cannot join across the boundary
        self.assertEqual(self.close()["status"], "decision_required")
        self.reader.requests[0]["created"] = inside
        self.reader.requests.append({**self.reader.requests[0], "request_id": "extra-with-identical-units"})
        self.assertEqual(self.close()["status"], "decision_required")
        self.reader.requests.pop()
        self.reader.requests.pop(1)  # no official request for zero locally submitted TTS characters
        decision = self.close()
        self.assertEqual(decision["status"], "posted")
        self.assertEqual((decision["official_requests"], decision["identity_matched_requests"]), (51, 50))
        self.assertEqual((decision["counter_only_stt_requests"], decision["counter_only_tts_requests"],
                          decision["unreported_zero_character_tts"]), (1, 0, 1))
        self.assertEqual((decision["provider_query_padding_seconds"], decision["console_drop_nusd"]),
                         (90, self.reader.charge))
        self.assertEqual(self.close(), decision)

    def test_known_zero_submission_without_a_provider_record_uses_the_original_interval(self):
        self.open()
        self.populate(500, zero_first=True)
        self.reader.requests.pop(1)
        decision = self.close()
        self.assertEqual(decision["status"], "posted")
        self.assertEqual((decision["unreported_zero_character_tts"], decision["known_ids_without_official_zero_unit_request"]),
                         (1, 1))
        self.assertEqual((decision["official_requests"], decision["identity_matched_requests"]), (51, 51))
        self.assertEqual((decision["provider_query_padding_seconds"], self.reader.usage_reads), (0, 1))


if __name__ == "__main__":
    unittest.main()
