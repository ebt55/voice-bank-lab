import fs from "node:fs";
import path from "node:path";

// The full checkout contains billing and acquisition records. Only these
// curated proof files travel with the standalone web export.
export const sourceFiles = new Map([
  ["text-to-voice.png", "figures/text-to-voice.png"],
  ["text-to-voice.gif", "figures/text-to-voice.gif"],
  ["blind-audio.png", "figures/blind-audio.png"],
  ["confirmation-path.png", "figures/confirmation-path.png"],
  ["showcase-audio.md", "evidence/showcase-audio/README.md"],
  ["showcase-transcripts.json", "evidence/showcase-audio/transcripts.json"],
  ["showcase-nemotron.json", "evidence/showcase-audio/nemotron.json"],
  ["cancellation-timing.json", "evidence/showcase-audio/cancellation-timing.json"],
  ["currency-replay.json", "evidence/readback-number-fidelity/currency-replay.json"],
  ["ranking-reversal.json", "evidence/ranking-reversal.json"],
  ["matched-input-results.json", "evidence/matched-input/results.json"],
  ["matched-input-notes.md", "evidence/matched-input/README.md"],
  ["matched-input-recognized.json", "evidence/matched-input/recognized.json"],
  ["matched-input-simulator-records.jsonl.gz", "evidence/matched-input/simulator-records.jsonl.gz"],
  ["full-turns.json", "evidence/readback-number-fidelity/full-turns.json"],
  ["slot-06.json", "evidence/readback-number-fidelity/slot-06.json"],
  ["offer-r1-clean.flac", "evidence/readback-number-fidelity/offer-r1-clean.flac"],
  ["offer-r2-clean.flac", "evidence/readback-number-fidelity/offer-r2-clean.flac"],
  ["offer-r3-clean.flac", "evidence/readback-number-fidelity/offer-r3-clean.flac"],
  ["slot-06-offer.flac", "evidence/readback-number-fidelity/slot-06-offer.flac"],
]);

export function docsRoot() {
  const candidates = [
    path.resolve(process.cwd(), "docs"),
    path.resolve(process.cwd(), "../docs"),
    path.resolve(process.cwd(), "../../docs"),
  ];
  const dir = candidates.find(candidate => fs.existsSync(path.join(candidate, "listen.html")));
  if (!dir) throw new Error("The local reviewer document docs/listen.html is missing.");
  return dir;
}

export function readerMarkup(assetPrefix: string, workbenchPath?: string) {
  const source = fs.readFileSync(path.join(docsRoot(), "listen.html"), "utf8");
  const match = source.match(/<!--reviewer-start-->([\s\S]*?)<!--reviewer-end-->/);
  if (!match) throw new Error("The generated reviewer document is incomplete.");
  let body = match[1]
    .replace(/<!--checkout-only-->[\s\S]*?<!--\/checkout-only-->/g, "")
    .replace("<!--local-workbench-->", workbenchPath ? '<a href="' + workbenchPath + '">Local workbench</a>' : "")
    .replaceAll("../web/public/showcase/", assetPrefix);
  for (const [name, file] of sourceFiles) {
    for (const attr of ["href", "src"]) {
      body = body.replaceAll(attr + '="' + file + '"', attr + '="' + assetPrefix + 'sources/' + name + '"');
    }
  }
  return body;
}
