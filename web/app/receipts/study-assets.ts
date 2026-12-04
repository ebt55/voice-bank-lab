import path from "node:path";

export const evidenceRoot = path.resolve(process.cwd(), "..", "docs", "evidence");
const originalIds = new Set(["ordinary", "corrected", "early_yes", "clipped", "model-browser"]);
const originalFiles = new Set(["audio.flac", "trace.jsonl", "browser.json", "result.json"]);
const timingFiles = new Set([...originalFiles, "measurement.json"]);
const trialFiles = new Set([...originalFiles, "transport.json"]);
const workflowRoots: Record<string, string> = {
  workflow: "voice-workflow-qa", latency: "voice-latency-round2", "luna-responses": "voice-luna-responses", "luna-repair": "voice-luna-repair",
};

export function timingId(phase: string, browser: string, repeat: number, condition = "corrected") {
  return ["timing", phase, browser, String(repeat).padStart(2, "0"), condition].join("-");
}

export function trialId(slot: number) { return "trial-" + String(slot).padStart(2, "0"); }

export function assetPath(id: string, file: string): string | null {
  const panel = /^public-voice-(panel|identity-fix|workflow-fix|workflow-followup)-v1-r[1-3]-(card|fallback|contact|dispute|hinglish|retired|hinglish-line|card-packet)$/.exec(id);
  const guard = /^public-voice-guard-v1-r[1-3]-(intact|shortened)-(guard-on|logging-only)$/.exec(id);
  const recordingFile = ["audio.flac", "trace.jsonl", "result.json", "settlement.json"].includes(file);
  if (panel?.[0] === id && (recordingFile || file === "unmapped-stereo.flac" || (panel[2] === "card-packet" && file === "network.json"))) {
    return path.join(evidenceRoot, panel[1] === "panel" ? "branching-voice-panel" : panel[1] + "-voice-panel", id, file);
  }
  if (guard?.[0] === id && recordingFile) {
    return path.join(evidenceRoot, "live-guard-comparison", id, file);
  }
  if (["identity-fix-voice-panel", "workflow-fix-voice-panel", "workflow-followup-voice-panel"].includes(id) && file === "comparison.json") return path.join(evidenceRoot, id, file);
  if (["branching-voice-panel", "live-guard-comparison", "identity-fix-voice-panel", "workflow-fix-voice-panel", "workflow-followup-voice-panel"].includes(id) && file === "summary.json") {
    return path.join(evidenceRoot, id, file);
  }
  const workflow = /^(workflow|latency|luna-responses|luna-repair)-(emi-[1-3]|cards-otp)$/.exec(id);
  if (workflow && workflow[0] === id && (["audio.flac", "result.json", "review.json", "trace.jsonl", "settlement.json"].includes(file)
    || workflow[1].startsWith("luna-") && file === "review-v2.json")) {
    return path.join(evidenceRoot, workflowRoots[workflow[1]], workflow[2], file);
  }
  if (["latency-study", "luna-responses-study", "luna-repair-study"].includes(id) && ["summary.json", "listen-emi-2.wav"].includes(file)) {
    return path.join(evidenceRoot, workflowRoots[id.slice(0, -"-study".length)], file);
  }
  if (id === "delivery-study" && file === "summary.json") return path.join(evidenceRoot, "duplex-delivery-pilot", file);
  if (id === "live-speech-stages" && file === "report.json") return path.join(evidenceRoot, "live-speech-receipt-stages", file);
  if (["live-speech", "live-speech-after", "live-speech-final"].includes(id) && ["audio.flac", "result.json", "trace.jsonl", "settlement.json"].includes(file)) {
    const suffix = id.slice("live-speech".length);
    return path.join(evidenceRoot, "live-speech-receipt" + suffix, file);
  }
  const delivery = /^delivery-(0[1-9]|1[0-2])$/.exec(id);
  if (delivery && delivery[0] === id && trialFiles.has(file)) return path.join(evidenceRoot, "duplex-delivery-pilot", "call-" + delivery[1], file);
  if (id === "corrected" && file === "otlp.json") return path.join(evidenceRoot, "telemetry", "corrected.otlp.json");
  if (originalIds.has(id) && originalFiles.has(file)) return path.join(evidenceRoot, "spoken-receipts", id, file);
  if (id === "timing-study" && ["summary.json", "protocol.json", "measurements.json"].includes(file)) {
    return path.join(evidenceRoot, "overlap-study", file);
  }
  if (id === "model-trials" && ["summary.json", "independent-review.json", "receipt-audio-similarity.json"].includes(file)) {
    return path.join(evidenceRoot, "duplex-model-pilot", file);
  }
  const timing = /^timing-(before|after)-(chrome|msedge)-(0[1-3])-(corrected|ordinary|nuisance)$/.exec(id);
  if (timing && timing[0] === id && timingFiles.has(file) && (timing[4] === "corrected" || timing[3] === "01")) {
    return path.join(evidenceRoot, "overlap-study", timing[1], timing[2], timing[3], timing[4], file);
  }
  const slot = /^trial-(0[1-9]|1[0-8])$/.exec(id);
  if (slot && slot[0] === id && trialFiles.has(file)) return path.join(evidenceRoot, "duplex-model-pilot", "call-" + slot[1], file);
  return null;
}

export function byteRange(value: string, size: number): [number, number] | null {
  const match = /^bytes=(\d*)-(\d*)$/.exec(value);
  if (!match || match[0] !== value || !(match[1] || match[2]) || !size) return null;
  const first = match[1] ? Number(match[1]) : undefined;
  const last = match[2] ? Number(match[2]) : undefined;
  if ((first !== undefined && !Number.isSafeInteger(first)) || (last !== undefined && !Number.isSafeInteger(last))) return null;
  const start = first ?? Math.max(0, size - (last ?? 0));
  const end = first === undefined || last === undefined ? size - 1 : Math.min(size - 1, last);
  return start >= 0 && start <= end && start < size ? [start, end] : null;
}
