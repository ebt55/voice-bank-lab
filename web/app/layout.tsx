import type { ReactNode } from "react";
import Link from "next/link";
import "./style.css";

export const metadata = { title: "Voice Bank Lab" };

export default function Layout({ children }: { children: ReactNode }) {
  return <html lang="en"><body>
    <header><strong>Voice Bank Lab</strong><nav aria-label="Main">
      <Link href="/receipts">Transaction receipts</Link><Link href="/call">Call</Link><Link href="/reports">Call records</Link><Link href="/labels">Blind review</Link><Link href="/showcase">Replay Studio</Link>
    </nav></header>
    <main>{children}</main>
  </body></html>;
}
