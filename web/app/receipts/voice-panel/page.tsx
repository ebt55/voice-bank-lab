import {readFile} from "node:fs/promises";
import {assetPath} from "../study-assets";
import StudyView, {type Study, type IdentityComparison} from "./study-view";

export const dynamic = "force-dynamic";
export const metadata = {title: "Caller panel and guard comparison · Voice Bank Lab"};

async function evidence<T>(id: string, file: string): Promise<T | null> {
  const path = assetPath(id, file);
  if (!path) return null;
  try { return JSON.parse(await readFile(path, "utf8")); }
  catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
}

export default async function VoicePanelPage() {
  const [panel, guard, identity, workflow, followup] = await Promise.all([evidence<Study>("branching-voice-panel", "summary.json"),
    evidence<Study>("live-guard-comparison", "summary.json"), evidence<IdentityComparison>("identity-fix-voice-panel", "comparison.json"),
    evidence<IdentityComparison>("workflow-fix-voice-panel", "comparison.json"),
    evidence<IdentityComparison>("workflow-followup-voice-panel", "comparison.json")]);
  return <StudyView panel={panel} guard={guard} identity={identity} workflow={workflow} followup={followup}/>;
}
