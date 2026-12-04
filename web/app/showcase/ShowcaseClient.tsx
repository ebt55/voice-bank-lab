"use client";

import Script from "next/script";
import { useEffect, useRef, useState } from "react";

declare global {
  interface Window {
    voiceBatteryReviewer?: { mount(root: Element): () => void };
  }
}

export default function ShowcaseClient({ markup, assetPrefix }: { markup: string; assetPrefix: string }) {
  const container = useRef<HTMLDivElement>(null);
  const [ready, setReady] = useState(false);
  useEffect(() => {
    const root = container.current?.querySelector("[data-reviewer]");
    if (ready && root && window.voiceBatteryReviewer) return window.voiceBatteryReviewer.mount(root);
  }, [ready, markup]);

  return (
    <>
      <link rel="stylesheet" href={assetPrefix + "reviewer.css"} />
      <div ref={container} dangerouslySetInnerHTML={{ __html: markup }} />
      <Script src={assetPrefix + "reviewer.js"} strategy="afterInteractive" onReady={() => setReady(true)} />
    </>
  );
}
