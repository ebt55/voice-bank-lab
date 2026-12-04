import { readFile } from "node:fs/promises";
import path from "node:path";
import { evidence, type ModelCase, type RecordedCase } from "./data";
import Inspector from "./inspector";
import TransactionSpans from "./transaction-spans";

export const dynamic = "force-dynamic";
export const metadata = { title: "Spoken transaction receipts · Voice Bank Lab" };

export default async function ReceiptsPage() {
  let cases: RecordedCase[];
  try {
    const bundle = JSON.parse(await readFile(path.join(evidence, "index.json"), "utf8"));
    if (bundle.schema !== 1 || !Array.isArray(bundle.cases)) throw new Error("Unknown listening guide format");
    cases = bundle.cases;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    return <><h1>Spoken transaction receipts</h1><p role="status">This checkout has no recorded listening guide yet.</p></>;
  }
  let model: ModelCase | null = null;
  const journal = path.join(evidence, "model-browser");
  try {
    const [record, settled, events] = await Promise.all(["result.json", "settlement.json", "trace.jsonl"].map(
      file => readFile(path.join(journal, file), "utf8")));
    const result = JSON.parse(record), billing = JSON.parse(settled);
    const trace = events.trim().split("\n").map(line => JSON.parse(line));
    if (result.mode !== "real_openai_model_local_speech") throw new Error("Unexpected model evidence");
    model = {model: result.model_id, writes: result.writes, passed: result.passed, audio: Boolean(result.sha256["audio.flac"]),
      outcome: String(result.outcome || "unfinished").replaceAll("_", " "), requests: billing.completed_provider_receipts,
      cost: billing.held_nusd === 0 ? billing.settled_nusd / 1e9 : null,
      lastReply: trace.filter(row => row.kind === "assistant_played").at(-1)?.text || ""};
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
  }
  return <Inspector cases={cases} model={model} telemetry={<TransactionSpans/>}/>;
}
