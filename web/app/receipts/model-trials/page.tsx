import { readTrials } from "../study-data";
import TrialView from "./trial-view";

export const dynamic = "force-dynamic";
export const metadata = {title: "Live model trials · Bank voice lab"};

export default async function ModelTrialsPage() { return <TrialView study={await readTrials()}/>; }
