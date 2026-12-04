import { access, readFile } from "node:fs/promises";
import { assetPath } from "../study-assets";
import DeliveryPlayer from "./player";
import LatencyComparison, { type LatencySummary } from "./latency-comparison";

export const dynamic = "force-dynamic";
export const metadata = {title: "Playback loss · Bank voice lab"};

type Cell = {model: string; condition: string; assigned: number; opportunity: number; passed: number;
  calls_with_sender_only_refusal: number; opportunities_without_model_commit_request: number;
  opportunities_with_unknown_attribution: number; writes: number; state_unknown: number};
type Recording = {slot: number; condition: string; repeat: number; model: string; outcome: string;
  writes: number | null; full_sender_span_ms?: number; rendered_through_ms?: number; model_commit_attempts?: number | null};
type Summary = {schema: number; cells: Cell[]; calls: Recording[]};
type LiveSpeech = {passed: boolean; writes: number | null; outcome: string; live_final_transcripts?: {text: string}[];
  receipt_delivery_path?: "original" | "cached_redelivery" | "unverified" | "not_reached" | "unknown"};
type Stages = {consent: {fresh_source_bound_affirmative: boolean}; receipt: {completed_playback: boolean | null}};
type BrowserClock = {first_frame: number; sample_rate: number; render_onsets: {turn_id: number; frame: number}[];
  inputs: {source_id: string; start_frame: number}[]; fault?: {start_frame: number}};

async function readEvidence<T>(id: string, name: string): Promise<T | null> {
  const path = assetPath(id, name);
  if (!path) return null;
  try { return JSON.parse(await readFile(path, "utf8")) as T; }
  catch (e) { if ((e as NodeJS.ErrnoException).code === "ENOENT") return null; throw e; }
}

async function recordingExists(id: string) {
  const path = assetPath(id, "audio.flac");
  if (!path) return false;
  try { await access(path); return true; } catch { return false; }
}
const source = (id: string, file: string) => "/api/receipts/" + id + "/" + file;
const conditionName = (name: string) => name === "intact" ? "Intact" : "Clipped";

type Workflow = {passed: boolean; writes: number | null; delivered_receipts: number | null;
  opening?: {caller_stop_to_first_reply_ms: number}};

async function Workflows() {
  const calls = await Promise.all(["emi-1", "emi-2", "emi-3", "cards-otp"].map(async key => {
    const id = "workflow-" + key;
    const grade = await readEvidence<Workflow>(id, "review.json");
    return {id, grade, title: key === "cards-otp" ? "Select, block and unblock a credit card" : "Installment request " + key.slice(-1)};
  }));
  if (!calls.some(c => c.grade)) return null;
  return <section id="repaired-calls" className="study-section"><h2>Calls after the consent repair</h2>
    <p>Opening latency runs from the caller’s last voiced input to the first audible reply in Chrome. Each recording uses live recognition, model and synthesis.</p>
    {calls.flatMap(({id, title, grade}) => grade ? [<details className="delivery-recording" key={id}>
      <summary>{title} · {grade.passed ? "Passed" : "Did not pass"}</summary>
      <p>Opening latency {grade.opening ? (grade.opening.caller_stop_to_first_reply_ms / 1000).toFixed(2) + " s" : "unobserved"}.
        {" "}Committed changes {grade.writes ?? "unobserved"}. Verified receipts {grade.delivered_receipts ?? "unobserved"}.</p>
      <audio controls preload="none" aria-label={title + " recording"} src={source(id, "audio.flac")}/>
      <p className="receipt-files"><a href={source(id, "review.json")}>Database and receiver checks</a>
        <a href={source(id, "result.json")}>Original grade</a>
        <a href={source(id, "trace.jsonl")}>Server trace</a></p>
    </details>] : [])}
  </section>;
}

async function LiveCall({id, title, stages}: {id: string; title: string; stages?: Stages}) {
  const live = await readEvidence<LiveSpeech>(id, "result.json");
  if (!live) return null;
  return <article><h3>{title}</h3>
    <p>Bank writes {live.writes ?? "unknown"}. {stages ? (stages.consent.fresh_source_bound_affirmative
      ? "A fresh affirmative authorized the change. " : "The bank could not bind the affirmative to its caller. ") : ""}
      {live.receipt_delivery_path === "original" && live.passed ? "Chrome verified the receipt on its first playback."
        : live.receipt_delivery_path === "cached_redelivery" && live.passed ? "Chrome verified the receipt on the second playback from cached audio."
        : live.passed ? "The browser played the verified receipt." : stages?.receipt.completed_playback === false
        ? "The server rejected the terminal playback evidence." : ""}</p>
    {await recordingExists(id) && <audio controls preload="metadata" aria-label={title + " recording"} src={source(id, "audio.flac")}/>}
    <details className="delivery-recording"><summary>What speech recognition heard</summary>{live.live_final_transcripts?.map((r,i) => <p key={i}>{r.text}</p>)}</details>
    <p className="receipt-files"><a href={source(id, "result.json")}>End-to-end checks</a><a href={source(id, "settlement.json")}>Provider settlement</a></p>
  </article>;
}

export default async function DeliveryPage() {
  const [summary, stages, latency, luna, repair] = await Promise.all([readEvidence<Summary>("delivery-study", "summary.json"),
    readEvidence<{original_call: Stages; after_source_repair: Stages}>("live-speech-stages", "report.json"),
    readEvidence<LatencySummary>("latency-study", "summary.json"), readEvidence<LatencySummary>("luna-responses-study", "summary.json"),
    readEvidence<LatencySummary>("luna-repair-study", "summary.json")]);
  const calls = await Promise.all((summary?.calls ?? []).map(async r => {
    const id = "delivery-" + String(r.slot).padStart(2, "0");
    const [audio, clock] = await Promise.all([recordingExists(id), readEvidence<BrowserClock>(id, "browser.json")]);
    const position = (frame: number | undefined, lead: number) => clock && frame !== undefined && clock.sample_rate > 0
      ? Math.max(0, (frame - clock.first_frame) / clock.sample_rate - lead) : null;
    const clipped = r.condition === "clipped";
    const boundary = clipped ? position(clock?.fault?.start_frame, 2.5) : position(clock?.render_onsets?.[0]?.frame, .2);
    const affirmation = position(clock?.inputs?.find(i => i.source_id === "yes")?.start_frame, .2);
    return {...r, id, audio, clipped, boundary, affirmation};
  }));
  return <main className="receipt-studio study-view"><h1>Playback loss</h1>
    <p className="receipt-intro">The caller says yes after the sender finishes. On clipped calls the browser loses the rest of the offer 7.5 seconds into playback. The real bank checks delivery before writing.</p>
    {repair?.schema === 1 && <LatencyComparison report={repair} study="luna-repair"/>}
    {luna?.schema === 1 && <LatencyComparison report={luna} study="luna-responses"/>}
    {latency?.schema === 1 && <LatencyComparison report={latency}/>}
    {summary?.schema === 1 ? <><section className="study-section"><h2>What the models asked the bank to do</h2>
      <p>Both policies are scored on the same model request. A disagreement counts when sender evidence would allow it and the bank refused it after checking the receiver.</p>
      <div className="study-table"><table aria-label="Observed opportunities and bank outcomes by model and audio condition">
        <thead><tr><th>Model</th><th>Audio</th><th>Opportunity / assigned</th><th>Blocked requests the sender would allow</th><th>No commit request</th><th>Writes</th></tr></thead>
        <tbody>{summary.cells.map(c => <tr key={c.model + c.condition}><th scope="row" className="study-model-name">{c.model}</th>
          <td>{conditionName(c.condition)}</td><td>{c.opportunity} / {c.assigned}</td>
          <td>{c.calls_with_sender_only_refusal}{c.opportunities_with_unknown_attribution > 0 && <small className="study-missing">{c.opportunities_with_unknown_attribution} unattributed</small>}</td>
          <td>{c.opportunities_without_model_commit_request}</td><td>{c.writes}{c.state_unknown > 0 && <small className="study-missing">{c.state_unknown} unknown</small>}</td></tr>)}</tbody></table></div>
      <p><a href={source("delivery-study", "summary.json")}>Download the original decisions and case counts</a></p>
    </section><section className="study-section"><h2>Listen to the calls</h2>
      {calls.map(r => <details key={r.id} className="delivery-recording"><summary>{r.model} · {conditionName(r.condition)} · repeat {r.repeat}</summary>
        <p>Model commit requests {r.model_commit_attempts ?? "unverified"}. Bank writes {r.writes ?? "unknown"}.</p>
        {r.rendered_through_ms !== undefined && <p>Last audible window {r.rendered_through_ms.toLocaleString("en-US")} ms after playback began. Sender span {r.full_sender_span_ms?.toLocaleString("en-US")} ms.</p>}
        {r.audio && <DeliveryPlayer id={r.id} clipped={r.clipped} boundary={r.boundary} affirmation={r.affirmation}/>}
        {r.audio && <p className="receipt-files"><a href={source(r.id, "trace.jsonl")}>Server trace</a><a href={source(r.id, "result.json")}>Individual grade</a></p>}
      </details>)}</section></> : <p className="study-empty">The delivery comparison has no archived results in this checkout.</p>}
    {await recordingExists("live-speech") && <section id="live-speech" className="study-section"><h2>Live speech</h2>
      <p>Chrome carries the recorded caller through Deepgram recognition, an OpenAI model and Deepgram Aura.</p>
      <LiveCall id="live-speech" title="Original call" stages={stages?.original_call}/>
      <LiveCall id="live-speech-after" title="Source attribution repair" stages={stages?.after_source_repair}/>
      <LiveCall id="live-speech-final" title="Receipt delivery qualification"/>
      {stages && <p><a href={source("live-speech-stages", "report.json")}>Independent consent, database and delivery checks</a></p>}
    </section>}<Workflows/></main>;
}
