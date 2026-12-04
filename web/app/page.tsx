import Link from "next/link";
import ReceiptsLayout from "./receipts/layout";
import ReceiptsPage from "./receipts/page";

export const dynamic = "force-dynamic";

export default function Home() {
  return (
    <>
      <section aria-label="Voice agent case study" style={{ margin: "0 auto 22px", maxWidth: 1160 }}>
        <h1>The voice dropped ₹1,000. The test passed.</h1>
        <p>Hear the historical loan and a separate verified offer in rupees and paise. Compare the development winner with the baseline on independently authored synthetic callers.</p>
        <Link href="/showcase">Open the case study and recordings</Link>
      </section>
      <ReceiptsLayout><ReceiptsPage /></ReceiptsLayout>
    </>
  );
}
