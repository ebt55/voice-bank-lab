import base64
import json
from pathlib import Path
import re
import unittest

from tools.export_transaction_otlp import encode, export


ROOT = Path(__file__).resolve().parents[1]
TRACE = ROOT / "docs/evidence/spoken-receipts/corrected/trace.jsonl"
EXAMPLE = ROOT / "docs/evidence/telemetry/corrected.otlp.json"


def fields(row):
    return {entry["key"]: next(iter(entry["value"].values())) for entry in row["attributes"]}


def spans(data):
    return data["resourceSpans"][0]["scopeSpans"][0]["spans"]


class OtlpTransaction(unittest.TestCase):
    def test_fixed_export_and_clock_parentage(self):
        raw = TRACE.read_bytes()
        self.assertEqual(EXAMPLE.read_bytes(), encode(raw))
        tree = json.loads(EXAMPLE.read_bytes())
        items = spans(tree)
        results = {r["spanId"]: r for r in items}
        root, = [r for r in items if "parentSpanId" not in r]
        self.assertEqual(root["name"], "voice.transaction")
        self.assertEqual(len(items), len(results))
        self.assertEqual(len({r["traceId"] for r in items}), 1)
        for s in items:
            self.assertRegex(s["traceId"], r"^[a-f0-9]{32}$")
            self.assertRegex(s["spanId"], r"^[a-f0-9]{16}$")
            first, last = (int(s[k]) for k in ("startTimeUnixNano", "endTimeUnixNano"))
            parent = results.get(s.get("parentSpanId"), root)
            self.assertLessEqual(int(parent["startTimeUnixNano"]),first)
            self.assertTrue(first <= last <= int(parent["endTimeUnixNano"]))
            self.assertTrue(all(first <= int(e["timeUnixNano"]) <= last for e in s["events"]))
        shifted = spans(export(raw, "2000-01-01T00:00:01Z"))
        for a, b in zip(items, shifted, strict=True):
            self.assertEqual(b["spanId"], a["spanId"])
            for key in ("startTimeUnixNano", "endTimeUnixNano"):
                self.assertEqual(int(b[key]) - int(a[key]), 1_000_000_000)

    def test_bank_observation_preserves_real_sequence_without_guessing_absolute_commit_time(self):
        original = [json.loads(line) for line in TRACE.read_bytes().splitlines()]
        items = spans(export(TRACE.read_bytes()))
        bank, = [s for s in items if s["name"] == "bank.audit.snapshot"]
        envelope = next(r for r in original if r["kind"] == "bank_audit")
        self.assertEqual(len(bank["events"]), len(envelope["events"]))
        delta, = [e for e in bank["events"] if e["name"] == "bank.state_delta"]
        actual = next(e for e in envelope["events"] if e["kind"] == "state_delta")
        self.assertEqual(fields(delta)["bank.elapsed_ms"], actual["t_ms"])
        self.assertEqual(int(fields(delta)["bank.affirmative_seq"]), actual["affirmative_seq"])
        self.assertEqual(fields(delta)["bank.changed_rows.emis"], "1")
        self.assertEqual({r["timeUnixNano"] for r in bank["events"]}, {bank["startTimeUnixNano"]})
        self.assertEqual(len([s for s in items if s["name"] == "voice.turn"]), 3)
        render = [s for s in items if s["name"] == "voice.render.observation"]
        self.assertEqual([fields(s)["voice.render.receiver_ack"] for s in render], [False, True, True])
        self.assertEqual(sum(e["name"] == "consent.wait_started" for s in items for e in s["events"]), 1)

    def test_unknown_or_sensitive_strings_are_never_exported(self):
        rows = [json.loads(line) for line in TRACE.read_bytes().splitlines()]
        marker = "private-779931-secret"
        for r in rows:
            for name in ("text", "model_id", "subject", "session_id", "proof_id", "error"):
                r[name] = marker
            if r["kind"] == "bank_audit":
                for e in r["events"]:
                    e.update(args={"otp":marker}, readback=marker, text=marker, normalized=marker,
                             name=marker, source=marker, action=marker, proposal_id=marker)
                    if e["kind"] == "tool_result": e["result"] = {"code":marker, "receipt":{"spoken_text":marker}}
        raw = b"\n".join(json.dumps(r).encode() for r in rows)
        data = encode(raw)
        self.assertNotIn(marker.encode(), data)
        self.assertNotRegex(data.decode(), r"Skyloom|I confirm|gpt-|TokenUsage|input_tokens")
        bank = next(r for r in rows if r["kind"] == "bank_audit")
        bank["events"][0]["seq"] = marker
        with self.assertRaisesRegex(ValueError, "numeric bank audit sequence"):
            encode(b"\n".join(json.dumps(r).encode() for r in rows))

    def test_invalid_server_clock_is_rejected_and_display_anchor_is_explicit(self):
        with self.assertRaises(ValueError):
            encode(TRACE.read_bytes(), "2026-11-28T00:00:00")
        with self.assertRaisesRegex(ValueError, "monotonically increasing"):
            export(b'{"kind":"session_started","t_ms":3}\n{"kind":"stopped","t_ms":2}')
        self.assertIn("display-only", fields(export(TRACE.read_bytes())["resourceSpans"][0]["resource"])["evidence.time_basis"])

    def test_official_generated_export_message_when_available(self):
        try:
            from google.protobuf.json_format import ParseDict
            from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
        except ImportError:
            # The normal offline suite has no telemetry dependency. Always validate
            # the OTLP-specific encodings, even when the extra protobuf pass is unavailable.
            for span in spans(json.loads(EXAMPLE.read_bytes())):
                self.assertIs(type(span["kind"]), int)
                self.assertTrue(span["startTimeUnixNano"].isdigit() and span["endTimeUnixNano"].isdigit())
                for item in (span, *span["events"]):
                    for entry in item["attributes"]:
                        self.assertEqual(len(entry["value"]), 1)
                        self.assertLessEqual(set(entry["value"]), {"intValue", "stringValue", "doubleValue", "boolValue"})
            return
        payload = json.loads(EXAMPLE.read_bytes())
        # OTLP/JSON encodes IDs as hex. Google's generic protobuf JSON parser uses base64 for bytes.
        for s in spans(payload):
            for key in ("traceId", "spanId", "parentSpanId"):
                if key in s:
                    expected = 32 if key == "traceId" else 16
                    self.assertTrue(re.fullmatch(r"[a-f0-9]{" + str(expected) + "}", s[key]))
                    s[key] = base64.b64encode(bytes.fromhex(s[key])).decode("ascii")
        message = ParseDict(payload, ExportTraceServiceRequest(), ignore_unknown_fields=False)
        restored = ExportTraceServiceRequest.FromString(message.SerializeToString())
        self.assertEqual(restored, message)
        self.assertEqual(len(restored.resource_spans[0].scope_spans[0].spans), 8)


if __name__ == "__main__":
    unittest.main()
