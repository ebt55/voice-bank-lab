"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

const views = [["/receipts", "Recorded calls"], ["/receipts/timing", "Interruption timing"],
  ["/receipts/model-trials", "Live model trials"], ["/receipts/delivery", "Playback loss"],
  ["/receipts/voice-panel", "Caller panel and guard comparison"]];

export default function StudyNav({latestLuna}: {latestLuna?: string}) {
  const active = usePathname();
  return <nav className="study-nav" aria-label="Receipt evidence">{views.map(([href, text]) =>
    <Link key={href} href={href} aria-current={active === href ? "page" : undefined}>{text}</Link>)}
    {latestLuna && <Link href={"/receipts/delivery#" + latestLuna}>Luna recordings</Link>}</nav>;
}
