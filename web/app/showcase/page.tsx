import ShowcaseClient from "./ShowcaseClient";
import { readerMarkup } from "./reader";

export const metadata = {
  title: "The voice dropped ₹1,000. The test passed. · Voice Agent Battery",
  description: "Compare independently authored synthetic callers, hear normalized offers in rupees and paise, and inspect the original simulated bank outcomes.",
};

export default function ShowcasePage() {
  const basePath = (process.env.NEXT_BASE_PATH || "").trim().replace(/\/+$/, "");
  const assetPrefix = process.env.STATIC_EXPORT === "1" && !basePath ? "./" : basePath + "/showcase/";
  const workbenchPath = process.env.STATIC_EXPORT === "1" ? undefined : basePath + "/receipts";
  return <ShowcaseClient markup={readerMarkup(assetPrefix, workbenchPath)} assetPrefix={assetPrefix} />;
}
