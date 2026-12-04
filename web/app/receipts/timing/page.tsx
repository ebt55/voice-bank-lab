import { readTiming } from "../study-data";
import TimingView from "./timing-view";

export const dynamic = "force-dynamic";
export const metadata = {title: "Interruption timing · Bank voice lab"};

export default async function TimingPage() { return <TimingView study={await readTiming()}/>; }
