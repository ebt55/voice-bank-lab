import { existsSync } from "node:fs";
import type { ReactNode } from "react";
import { assetPath } from "./study-assets";
import StudyNav from "./study-nav";
import "./receipts.css";

export default function ReceiptsLayout({children}: {children: ReactNode}) {
  const latest = ["luna-repair", "luna-responses"].find(study => {
    const file = assetPath(study + "-study", "summary.json");
    return file && existsSync(file);
  });
  return <div className="receipt-layout"><StudyNav latestLuna={latest}/>{children}</div>;
}
