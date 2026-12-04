import { readFile } from "node:fs/promises";
import { assetPath } from "./study-assets";

type Attribute = {key: string; value: {intValue?: string; stringValue?: string; boolValue?: boolean}};
type Span = {name: string; spanId: string; startTimeUnixNano: string; endTimeUnixNano: string;
             attributes: Attribute[]; events: {name:string}[]};
const seconds = (end: string, start: string) => (Number(BigInt(end) - BigInt(start)) / 1e9).toFixed(3) + " s";

export default async function TransactionSpans() {
  const file = assetPath("corrected", "otlp.json");
  if (!file) return null;
  let payload;
  try { payload = JSON.parse(await readFile(file, "utf8")); }
  catch (error) { if ((error as NodeJS.ErrnoException).code === "ENOENT") return null; throw error; }
  const resource = payload.resourceSpans[0], spans: Span[] = resource.scopeSpans[0].spans;
  const origin = resource.resource.attributes.find((a: Attribute) => a.key === "evidence.display_origin_unix_nano").value.stringValue;
  return <details className="transaction-spans"><summary>Inspect OpenTelemetry spans</summary>
    <p>Times use the server session clock. Reply intervals run from sender start to the playout acknowledgment or interruption. Bank events carry their own elapsed times inside the audit snapshot.</p>
    <div className="study-table"><table><thead><tr><th scope="col">Observation</th><th scope="col">Start</th><th scope="col">Interval</th></tr></thead>
      <tbody>{spans.map(span => {
        const turn = span.attributes.find(a => a.key === "voice.turn.id")?.value.intValue;
        const name = span.name === "voice.turn" ? "Turn " + turn : span.name === "voice.render.observation" ? "Reply " + turn + " playout events" :
          span.name === "bank.audit.snapshot" ? "Bank audit · " + span.events.length + " events" : "Transaction";
        return <tr key={span.spanId}><th scope="row">{name}</th><td>{seconds(span.startTimeUnixNano, origin)}</td>
          <td>{span.startTimeUnixNano === span.endTimeUnixNano ? "Point" : seconds(span.endTimeUnixNano, span.startTimeUnixNano)}</td></tr>;
      })}</tbody></table></div>
    <a href="/api/receipts/corrected/otlp.json" download="corrected.otlp.json">Download OTLP/JSON</a>
  </details>;
}
