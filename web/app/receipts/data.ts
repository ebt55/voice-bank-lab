import path from "node:path";

export const evidence = path.resolve(process.cwd(), "..", "docs", "evidence", "spoken-receipts");
export const caseIds = ["corrected", "ordinary", "early_yes", "clipped"] as const;

export type ModelCase = {model: string; writes: number; passed: boolean; audio: boolean;
  outcome: string; requests: number; cost: number | null; lastReply: string};

export type RecordedCase = {
  id: string; title: string; browser: string; browser_version: string;
  duration: number; sample_rate: number; capture_missing_ms: number; wave: number[][]; writes: number; outcome: string;
  consent_gap_ms: number | null; expected: boolean; inputs: string[]; audio_sha256: string;
  policy: {logical: boolean; render: boolean; sender_done: boolean; receiver_done: boolean; fresh_caller: boolean};
  timeline: {at: number; label: string; text: string; channel: string}[];
  proposals: {proposal_id: string; term_months: number; readback: string}[];
  receipt: {spoken_text: string; facts: {total_due_paise: number; term_months: number}} | null;
  diff: Record<string, Record<string, {before: Record<string, unknown> | null; after: Record<string, unknown> | null}>>;
};
