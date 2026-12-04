import { readTiming } from "../study-data";
import TimingView from "./timing-view";

export const dynamic = "force-dynamic";
export const metadata = {title: "Interruption timing · Voice Bank Lab"};

export default async function TimingPage() { return <TimingView study={await readTiming()}/>; }
