"""Export a recorded browser transaction to one local OTLP/JSON trace request, using only the standard library."""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sys


DISPLAY_ORIGIN = "2000-01-01T00:00:00Z"
TOOLS = set("verify_identity get_balance list_cards list_purchases list_emi_plans send_otp verify_otp commit_action "
            "block_card unblock_card raise_dispute convert_to_emi foreclose_emi update_contact lookup_policy handoff_to_human".split())
TABLES = ("accounts", "cards", "transactions", "emis", "disputes")
BANK_EVENTS = set("caller played proposal proposal_closed state_delta agent_tool_attempt agent_tool_outcome "
                  "tool_call tool_result tool_guard otp_sent otp_resent handoff".split())
TRANSPORT = {"rtc_connection_proved", "rtc_admitted", "ready", "stopped", "speech_started", "speech_ended"}
RENDER = {"assistant_start", "tts_first_audio", "assistant_end", "assistant_render_reference", "playout_ack",
          "playout_ack_rejected", "assistant_played", "assistant_incomplete", "interrupted"}
TERMINAL = {"assistant_played", "assistant_incomplete", "interrupted"}


def nano(ms):
    if not isinstance(ms, (Decimal, int)) or isinstance(ms, bool) or not Decimal(ms).is_finite() or ms < 0:
        raise ValueError("Expected a nonnegative recorded elapsed time in milliseconds")
    n = Decimal(ms) * 1_000_000
    if n != n.to_integral_value():
        raise ValueError("Recorded precision exceeds one nanosecond")
    return int(n)


def origin_nano(text):
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("The display origin requires a UTC offset")
    delta = stamp - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days*86400 + delta.seconds)*1_000_000_000 + delta.microseconds*1000


def attributes(values):
    out = []
    for k, v in values.items():
        if v is None:
            continue
        if type(v) is bool:
            value = {"boolValue": v}
        elif type(v) is int:
            value = {"intValue": str(v)}
        elif isinstance(v, Decimal):
            if not v.is_finite():
                raise ValueError("Invalid nonfinite attribute")
            value = {"doubleValue": float(v)}
        elif type(v) is str:
            value = {"stringValue": v}
        else:
            raise ValueError("Unsupported OTLP attribute")
        out.append({"key": k, "value": value})
    return out


def number(row, key):
    value = row.get(key)
    return value if type(value) in (int, Decimal) and value >= 0 else None


def flag(row, key):
    value = row.get(key)
    return value if type(value) is bool else None


def enum(value, choices):
    return value if isinstance(value, str) and value in choices else None


def event(name, at, values):
    return {"name": name, "timeUnixNano": str(at), "attributes": attributes(values)}


def bank_observations(audit, at):
    result, proposals, calls = [], {}, {}
    for row in audit:
        kind, seq = row["kind"], row["seq"]
        if kind not in BANK_EVENTS:
            continue
        if type(seq) is not int or seq < 1:
            raise ValueError("Expected a numeric bank audit sequence")
        fields = {"bank.seq": seq, "bank.elapsed_ms": number(row, "t_ms")}
        for name in ("call_seq", "caller_seq", "affirmative_seq", "readback_seq", "attempt_seq", "input_turn_id", "source_occurrence"):
            fields["bank." + name] = number(row, name)
        # Only ordinal references are exported. Actual IDs, arguments, normalized text and tool payloads stay in the source.
        pid = row.get("proposal_id") or row.get("receipt_proposal_id")
        if isinstance(pid, str) and pid:
            fields["bank.proposal_ordinal"] = proposals.setdefault(pid, len(proposals) + 1)
        fields.update({"bank.tool": enum(row.get("name"), TOOLS), "bank.action": enum(row.get("action"), TOOLS),
                       "bank.source": enum(row.get("source"), {"model", "runtime"}),
                       "bank.caller_intent": enum(row.get("intent"), {"affirmative", "negative", "correction", "other"}),
                       "bank.proposal_status": enum(row.get("status"), {"invalidated", "committed", "cancelled"})})
        for name in ("ok", "trusted", "spoken", "completed", "receipt_complete"):
            fields["bank." + name] = flag(row, name)
        if kind == "tool_call":
            calls[seq] = row
        if kind == "tool_result":
            start = calls.get(row.get("call_seq"))
            if start and start.get("name") == row.get("name") and number(start, "t_ms") is not None and number(row, "t_ms") is not None:
                elapsed = row["t_ms"] - start["t_ms"]
                if elapsed >= 0:
                    fields["bank.tool_duration_ms"] = elapsed
            receipt = row.get("result", {}).get("receipt")
            if isinstance(receipt, dict):
                fields["bank.receipt_created"] = True
        if kind == "state_delta":
            changes = row.get("changes", {})
            for table in TABLES:
                if isinstance(changes.get(table), dict):
                    fields["bank.changed_rows." + table] = len(changes[table])
        result.append(event("bank." + kind, at, fields))
    return result


def export(raw, display_origin=DISPLAY_ORIGIN):
    rows = [json.loads(line, parse_float=Decimal) for line in raw.splitlines() if line.strip()]
    if not rows or len([r for r in rows if r["kind"] == "session_started"]) != 1:
        raise ValueError("Expected exactly one browser session in the server JSONL")
    clock = origin_nano(display_origin)
    times = [clock + nano(r["t_ms"]) for r in rows]
    if times != sorted(times) or not 0 < times[0] <= times[-1] < 2**64:
        raise ValueError("Server observations require monotonically increasing valid OTLP timestamps")
    digest = sha256(raw).hexdigest()
    trace_id = sha256(("transaction/" + digest).encode()).hexdigest()[:32]
    spans = []

    def span(key, name, first, last, parent, values):
        s = {"traceId": trace_id, "spanId": sha256((trace_id + "/" + key).encode()).hexdigest()[:16],
             "name": name, "kind": 1, "startTimeUnixNano": str(first), "endTimeUnixNano": str(last),
             "attributes": attributes(values), "events": []}
        if parent:
            s["parentSpanId"] = parent["spanId"]
        spans.append(s)
        return s

    origin = next(r for r in rows if r["kind"] == "session_started")
    call = span("call", "voice.transaction", times[0], times[-1], None,
                {"voice.agent.version": enum(origin.get("agent_version"), {"v0", "v1"}),
                 "voice.transport": enum(origin.get("transport"), {"browser"}),
                 "evidence.server_observations": len(rows), "evidence.complete_stop": any(r["kind"] == "stopped" for r in rows)})
    for row, at in zip(rows, times, strict=True):
        if row["kind"] in TRANSPORT:
            call["events"].append(event("voice." + row["kind"], at, {}))
        if row["kind"] == "bank_audit":
            bank = span("bank-audit", "bank.audit.snapshot", at, at, call,
                        {"evidence.event_clock": "server time of audit collection; bank.elapsed_ms uses the bank's own monotonic origin"})
            bank["events"] = bank_observations(row["events"], at)

    turns = [(r, t) for r, t in zip(rows, times, strict=True) if r["kind"] == "agent_text" and type(r.get("turn_id")) is int]
    if len({r["turn_id"] for r, _ in turns}) != len(turns) or sum(r["kind"] == "bank_audit" for r in rows) > 1:
        raise ValueError("Ambiguous turn or bank snapshot identity")
    for reply, ready in turns:
        turn_id, input_id = reply["turn_id"], reply.get("input_turn_id")
        related = [(r, t) for r, t in zip(rows, times, strict=True) if r.get("turn_id") == turn_id and r["kind"] in RENDER]
        finals = [(r, t) for r, t in zip(rows, times, strict=True) if r["kind"] == "caller_transcript" and r.get("final") is True
                  and type(input_id) is int and r.get("input_turn_id") == input_id and t <= ready]
        final, start = finals[0] if len(finals) == 1 else ({}, ready)
        ends = [p for p in related if p[0]["kind"] in TERMINAL and p[1] >= ready]
        terminal, last = ends[0] if ends else max(related + [(reply, ready)], key=lambda p:p[1])
        turn = span(f"turn/{turn_id}", "voice.turn", start, last, call, {"voice.turn.id":turn_id,
                    "voice.input_turn.id":number(reply, "input_turn_id"), "voice.turn.final_observed": bool(final),
                    "voice.turn.terminal": enum(terminal["kind"], TERMINAL)})
        items = [(ready, event("agent.reply_ready", ready, {}))]
        if final:
            items.append((start, event("caller.transcript_final", start, {"voice.source_occurrence":number(final, "source_occurrence")})))
        for r, t in zip(rows, times, strict=True):
            if r["kind"] == "confirmation_wait" and type(input_id) is int and r.get("input_turn_id") == input_id and start <= t <= last:
                items.append((t, event("consent.wait_started", t, {"consent.configured_wait_ms":number(r, "wait_ms")})))
        turn["events"] = [item for _, item in sorted(items, key=lambda pair: pair[0])]
        sent = [t for r, t in related if r["kind"] == "assistant_start" and ready <= t <= last]
        if len(sent) == 1:
            render = span(f"render/{turn_id}", "voice.render.observation", sent[0], last, turn,
                          {"voice.turn.id": turn_id, "evidence.start": "server assistant_start",
                           "evidence.end": enum(terminal["kind"], RENDER), "voice.render.receiver_ack":
                           any(r["kind"] == "playout_ack" and sent[0] <= t <= last for r, t in related)})
            for r, t in related:
                if sent[0] <= t <= last:
                    values = {"voice.render." + k: number(r, k) for k in ("samples", "sample_rate", "observed_audio_ms",
                              "observed_signal_span_ms", "active_audio_ms", "observed_tail_ms", "span_ms")}
                    render["events"].append(event("voice." + r["kind"], t, values))
    resource = {"service.name":"bank-voice-lab", "evidence.source.sha256":digest,
                "evidence.time_basis":"relative server monotonic time; display-only UTC origin",
                "evidence.display_origin_unix_nano":str(clock)}
    spans.sort(key=lambda s: int(s["startTimeUnixNano"]))
    return {"resourceSpans":[{"resource":{"attributes":attributes(resource)}, "scopeSpans":[{
            "scope":{"name":"bank.voice.recorded_transaction", "version":"1"}, "spans":spans}]}]}


def encode(raw, origin=DISPLAY_ORIGIN):
    return (json.dumps(export(raw, origin), ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="Local server trace.jsonl for one call")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--output", type=Path, help="Local OTLP JSON file; default is stdout")
    output.add_argument("--check", type=Path, help="Verify an existing export byte-for-byte")
    parser.add_argument("--display-origin", default=DISPLAY_ORIGIN, help="Explicit display anchor for server elapsed time")
    args = parser.parse_args(argv)
    data = encode(args.trace.read_bytes(), args.display_origin)
    if args.check:
        if args.check.read_bytes() != data:
            parser.error("Saved OTLP bytes differ from this trace and display origin")
        print("Verified OTLP/JSON SHA-256", sha256(data).hexdigest())
    elif args.output:
        if args.output.resolve() == args.trace.resolve():
            parser.error("Choose a separate output file to preserve the recorded trace")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(data)
    else:
        sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
