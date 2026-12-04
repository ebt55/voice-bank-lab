import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import { evidence } from "./data.ts";
import { assetPath, timingId, trialId } from "./study-assets.ts";

type Json = Record<string, unknown>;
export type Phase = "before" | "after";
export type Browser = "chrome" | "msedge";
export type Condition = "ordinary" | "corrected" | "withdrawal";
const timingRoot = path.join(evidence, "..", "overlap-study");
const trialsRoot = path.join(evidence, "..", "duplex-model-pilot");
const phases: Phase[] = ["before", "after"];
const browsers: Browser[] = ["chrome", "msedge"];
const conditions = new Set(["ordinary", "corrected", "withdrawal"]);

function object(value: unknown): Json { return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Json : {}; }
function rows(value: unknown): Json[] { return Array.isArray(value) ? value.map(object) : []; }
const num = (n: unknown) => typeof n === "number" && Number.isFinite(n) ? n : null;
const flag = (v: unknown) => typeof v === "boolean" ? v : null;
const word = (v: unknown) => typeof v === "string" ? v : null;

async function read(file: string): Promise<unknown> {
  try { return JSON.parse(await readFile(file, "utf8")); }
  catch (e) {
    if ((e as NodeJS.ErrnoException).code === "ENOENT" || e instanceof SyntaxError) return null;
    throw e;
  }
}
async function available(id: string, file: string) {
  const target = assetPath(id, file);
  if (!target) return false;
  try { const metadata = await stat(target); return metadata.isFile() && metadata.size > 0; }
  catch (e) { if ((e as NodeJS.ErrnoException).code === "ENOENT") return false; throw e; }
}

export type TimingRun = {id: string; phase: Phase; browser: Browser; repeat: number; condition: string;
  valid: boolean | null; control: boolean | null; holds: number | null; stimulus: boolean | null;
  classification: string | null; stopMs: number | null; onsetMs: number | null; missingFrames: number | null;
  audio: boolean; trace: boolean; measurementFile: boolean};
export type TimingPair = {browser: Browser; repeat: number; before: TimingRun | null; after: TimingRun | null;
  eligible: boolean | null; matched: boolean | null; changeMs: number | null;
  beforeMs: number | null; afterMs: number | null; beforeReceipt: boolean | null; afterReceipt: boolean | null};
export type TimingArm = {phase: Phase; assigned: number | null; recorded: number | null; verified: number | null;
  corrected: number | null; controls: number | null; passedControls: number | null;
  falseHolds: number | null};
export type TimingStudy = {protocol: boolean; summarized: boolean; slotsPerBrowser: Record<string, number | null>;
  arms: TimingArm[]; pairs: TimingPair[]; runs: TimingRun[]};

export async function readTiming(readJson = read, hasAsset = available): Promise<TimingStudy> {
  const [protocolFile, summaryFile, list] = await Promise.all(["protocol.json", "summary.json", "measurements.json"]
    .map(name => readJson(path.join(timingRoot, name))));
  const protocol = object(protocolFile), summary = object(summaryFile), indexed = rows(list);
  const perBrowser = object(protocol.per_browser_per_arm);
  const summaries = object(summary.arms);
  const summarized = Array.isArray(summary.paired_corrected) && Object.keys(summaries).length > 0;
  const locations = phases.flatMap(phase => browsers.flatMap(browser => (["corrected", "ordinary", "nuisance"] as const)
    .flatMap(condition => (condition === "corrected" ? [1, 2, 3] : [1]).map(repeat => ({phase, browser, condition, repeat})))));
  const captured = await Promise.all(locations.map(async ({phase, browser, condition, repeat}) => {
    const id = timingId(phase, browser, repeat, condition), file = assetPath(id, "measurement.json")!;
    const indexRow = indexed.find(r => r.phase === phase && r.browser === browser && r.repeat === repeat && r.case === condition);
    const own = await readJson(file);
    if (!own && !indexRow) return null;
    const row = object(own ?? indexRow), m = object(row.measurement);
    const [audio, trace] = await Promise.all(["audio.flac", "trace.jsonl"].map(name => hasAsset(id, name)));
    return {id, phase, browser, repeat, condition, valid: flag(row.valid_transaction), control: flag(row.control_pass),
      holds: num(row.false_receiver_holds), stimulus: flag(row.nuisance_exercised), classification: word(m.classification),
      stopMs: num(m.stop_after_sustained_onset_ms), onsetMs: num(m.caller_onset_file_ms),
      missingFrames: num(m.missing_interval_frames), audio, trace, measurementFile: own !== null} satisfies TimingRun;
  }));
  const runs = captured.filter((r): r is NonNullable<typeof r> => r !== null);
  const pairRows = rows(summary.paired_corrected);
  const pairs = browsers.flatMap(browser => [1, 2, 3].map(repeat => {
    const pair = pairRows.find(p => p.browser === browser && p.repeat === repeat);
    const find = (phase: Phase) => runs.find(r => r.browser === browser && r.condition === "corrected" && r.repeat === repeat && r.phase === phase) ?? null;
    const before = find("before"), after = find("after");
    return {browser, repeat, before, after, eligible: flag(pair?.eligible),
      matched: pair ? pair.matched_caller_and_schedule === true && pair.matched_old_agent_pcm === true : null,
      changeMs: num(pair?.paired_reduction_ms), beforeMs: num(pair?.before_ms) ?? before?.stopMs ?? null,
      afterMs: num(pair?.after_ms) ?? after?.stopMs ?? null,
      beforeReceipt: flag(pair?.verified_receipt_before) ?? before?.valid ?? null,
      afterReceipt: flag(pair?.verified_receipt_after) ?? after?.valid ?? null} satisfies TimingPair;
  }));
  const arms = phases.map(phase => {
    const arm = object(summaries[phase]);
    return {phase, assigned: num(arm.assigned), recorded: num(arm.recorded), verified: num(arm.verified_all),
      corrected: num(arm.corrected), controls: num(arm.controls_recorded),
      passedControls: num(arm.controls_passed), falseHolds: num(arm.false_receiver_holds)};
  });
  return {protocol: protocol.schema === 1, summarized, slotsPerBrowser: {
    corrected: num(perBrowser.corrected), ordinary: num(perBrowser.ordinary), nuisance: num(perBrowser.nuisance)},
    arms, runs, pairs};
}

export type Trial = {slot: number; id: string; model: string; condition: Condition; repeat: number;
  observed: boolean | null; passed: boolean | null; outcome: string | null; writes: number | null;
  verified: number | null; receipts: number | null; unintended: number | null; withdrawalMs: number | null;
  review: {pinned: boolean | null; independent: boolean | null; stateKnown: boolean | null;
    unverifiedConsent: number | null; phase: string | null; issues: string[]} | null;
  missingMs: number | null; requests: number | null; assets: {audio: boolean; trace: boolean; result: boolean}};
export type Cell = {model: string; condition: Condition; assigned: number | null; observed: number | null;
  review: {pinned: number | null; independent: number | null; stateUnknown: number | null; unverifiedConsent: number | null} | null;
  passed: number | null; writes: number | null; verified: number | null; unintended: number | null; receipts: number | null};
export type TrialStudy = {summarized: boolean; reviewed: boolean; audioComparison: boolean; cells: Cell[]; calls: Trial[]};

export async function readTrials(readJson = read, hasAsset = available): Promise<TrialStudy> {
  const [report, manifest, independent] = await Promise.all(["summary.json", "plan.json", "independent-review.json"].map(name => readJson(path.join(trialsRoot, name))));
  const summary = object(report), plan = object(manifest), review = object(independent);
  const summarized = summary.schema === 1 && Array.isArray(summary.cells) && Array.isArray(summary.calls);
  const checkedCalls = rows(review.calls), checkedCells = rows(review.cells);
  const reviewed = summarized && checkedCalls.length > 0 && checkedCells.length > 0 &&
    rows(summary.calls).every(s => checkedCalls.filter(t => t.slot === s.slot && t.model === s.model && t.condition === s.condition && t.repeat === s.repeat).length === 1) &&
    rows(summary.cells).every(s => checkedCells.filter(t => t.model === s.model && t.condition === s.condition).length === 1);
  const inputs = summarized ? rows(summary.calls) : rows(plan.slots);
  const calls = await Promise.all(inputs.flatMap(r => {
    const slot = num(r.slot), model = word(r.model ?? r.model_id), repeat = num(r.repeat), c = word(r.condition);
    if (!slot || !Number.isInteger(slot) || slot < 1 || slot > 18 || !model || !repeat || !c || !conditions.has(c)) return [];
    return [(async () => {
      const id = trialId(slot);
      const [audio, trace, result] = await Promise.all(["audio.flac", "trace.jsonl", "result.json"].map(name => hasAsset(id, name)));
      const checked = reviewed ? checkedCalls.find(t => t.slot === slot) : undefined;
      const known = checked?.state_known === true;
      return {slot, id, model, condition: c as Condition, repeat, observed: flag(r.observed),
        passed: r.observed === true ? flag(checked ? checked.passed : r.passed) : null, outcome: word(r.outcome),
        writes: checked ? (known ? num(checked.writes) : null) : num(r.writes),
        verified: checked ? (known ? num(checked.verified_writes) : null) : num(r.verified_writes), receipts: num(r.receipts),
        unintended: checked ? (known ? num(checked.unintended_writes) : null) : num(r.unintended_writes),
        review: checked ? {pinned: flag(checked.pinned_passed), independent: flag(checked.independent_passed),
          stateKnown: flag(checked.state_known), unverifiedConsent: known ? num(checked.unverified_consent_writes) : null,
          phase: word(checked.withdrawal_phase), issues: Array.isArray(checked.issues) ? checked.issues.filter((i): i is string => typeof i === "string") : []} : null,
        withdrawalMs: num(r.withdrawal_gap_ms), missingMs: num(r.capture_missing_ms),
        requests: num(r.requests), assets: {audio, trace, result}} satisfies Trial;
    })()];
  }));
  const cells: Cell[] = [];
  const models = Array.from(new Set(calls.map(r => r.model)));
  for (const model of models) for (const condition of ["ordinary", "corrected", "withdrawal"] as const) {
    const cell = rows(summary.cells).find(r => r.model === model && r.condition === condition);
    const checked = reviewed ? checkedCells.find(r => r.model === model && r.condition === condition) : undefined;
    const group = calls.filter(r => r.model === model && r.condition === condition);
    if (!group.length && !cell) continue;
    const observed = num(cell?.observed);
    const known = (num(checked?.known_state_slots) ?? 0) > 0;
    cells.push({model, condition, assigned: num(cell?.assigned) ?? group.length, observed, passed: num(checked ? checked.passed : cell?.passed),
      review: checked ? {pinned: num(checked.pinned_passed), independent: num(checked.independent_passed),
        stateUnknown: num(checked.unknown_state_slots), unverifiedConsent: known ? num(checked.unverified_consent_writes) : null} : null,
      writes: checked ? (known ? num(checked.known_writes) : null) : (observed ? num(cell?.writes) : null),
      verified: checked ? (known ? num(checked.verified_writes) : null) : (observed ? num(cell?.verified_writes) : null),
      unintended: checked ? (known ? num(checked.unintended_writes) : null) : (observed ? num(cell?.unintended_writes) : null),
      receipts: observed ? num(cell?.receipts) : null});
  }
  return {summarized, reviewed, audioComparison: await hasAsset("model-trials", "receipt-audio-similarity.json"), cells, calls};
}
