# Recorded transaction spans

Open the local `/receipts` page, choose **Change six months to twelve**, then expand **Inspect OpenTelemetry spans** beside the SQLite changes. The table and **Download OTLP/JSON** link use the same recorded example. [OTLP file](evidence/telemetry/corrected.otlp.json) · [Original server trace](evidence/spoken-receipts/corrected/trace.jsonl)

The example contains eight spans for one scripted, synthetic Chrome call. They cover the transaction, three caller turns, three playback intervals and the bank audit snapshot. The first playback was interrupted. The two later replies have receiver acknowledgments. The bank snapshot contains 31 ordered observations, including the single committed write and its affirmative and read-back sequence numbers.

## Reproduce the file

Run from the repository root with Python. The exporter reads one local server JSONL file and writes one JSON `ExportTraceServiceRequest`. Without `--output` it writes to standard output.

```sh
python -m tools.export_transaction_otlp docs/evidence/spoken-receipts/corrected/trace.jsonl --output docs/evidence/telemetry/corrected.otlp.json
python -m tools.export_transaction_otlp docs/evidence/spoken-receipts/corrected/trace.jsonl --check docs/evidence/telemetry/corrected.otlp.json
python -m unittest tests.test_transaction_otlp -v
```

The checked-in export has SHA-256 `848421e5d052dd520911719bd9d2eb6d5f6f2984ff6a3ebb62fa522760ee2242`. The schema test decoded it with the official generated `ExportTraceServiceRequest`, serialized it to binary Protobuf and decoded the result. It used the version 1.38.0 descriptors in a temporary directory with `protobuf` 6.33.6. The exporter itself requires only the Python standard library. The optional schema test runs whenever `opentelemetry-proto` is available. [OTLP encoding specification](https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding) · [Official generated descriptors](https://pypi.org/project/opentelemetry-proto/1.38.0/)

## Read the clocks

The server records elapsed milliseconds from session creation. The harness recorded a UTC timestamp before it launched Chrome. The export uses a **display-only UTC origin** of `2000-01-01T00:00:00Z`, identified on the resource. `--display-origin` changes that anchor while preserving all measured intervals and span IDs.

A turn starts at its joined final caller transcript when available. Its playback span starts at the server’s `assistant_start` observation and ends at the observed interruption or delivered reply. A consent wait event reports its configured limit. Receiver audio measurements appear on `voice.playout_ack` events.

The bank starts its own monotonic clock. The server publishes its ordered audit at hangup, so all bank events carry the server timestamp of that collection. `bank.elapsed_ms` preserves each original bank timestamp. `bank.tool_duration_ms` measures a matched bank tool call and result on the same clock. Numeric sequence and proposal references connect the read-back, affirmative, change and receipt.

The exporter selects event types and fields explicitly. It includes measurement values, tool names, boolean outcomes, changed-row counts and sequence references. The source SHA-256 connects the export to the raw evidence. Caller words, banking identifiers, tool arguments, codes and credentials stay in the original trace. The example’s model decisions and generated speech were scripted and local.
