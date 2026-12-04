import { createReadStream } from "node:fs";
import { realpath, stat } from "node:fs/promises";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import type { NextApiRequest, NextApiResponse } from "next";
import { assetPath, byteRange, evidenceRoot } from "../../../../app/receipts/study-assets";

export const config = { api: { bodyParser: false, responseLimit: false } };

// The Node response preserves Content-Length on full and partial FLAC requests.
export default async function recording(req: NextApiRequest, res: NextApiResponse) {
  if (req.method !== "HEAD" && req.method !== "GET") {
    res.setHeader("Allow", "GET, HEAD");
    return res.status(405).end();
  }
  const { caseId, asset } = req.query;
  if (typeof caseId !== "string" || typeof asset !== "string") return res.status(404).end();
  const file = assetPath(caseId, asset);
  if (!file) return res.status(404).end();
  let info;
  try {
    const [root, actual, metadata] = await Promise.all([realpath(evidenceRoot), realpath(file), stat(file)]);
    if (path.relative(path.join(root, path.relative(evidenceRoot, file)), actual) !== "" || !metadata.isFile()) {
      return res.status(404).end();
    }
    info = metadata;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return res.status(404).end();
    throw error;
  }

  res.setHeader("Content-Type", asset.endsWith(".flac") ? "audio/flac" : asset.endsWith(".wav") ? "audio/wav" :
    asset.endsWith(".jsonl") ? "application/x-ndjson" : "application/json");
  res.setHeader("Accept-Ranges", "bytes");
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("Cache-Control", "private, no-cache, no-transform");
  const range = req.headers.range;
  const selection = range === undefined ? null : byteRange(range, info.size);
  if (range !== undefined && !selection) {
    res.setHeader("Content-Range", "bytes */" + info.size);
    return res.status(416).end();
  }
  if (selection) res.setHeader("Content-Range", `bytes ${selection[0]}-${selection[1]}/${info.size}`);
  res.setHeader("Content-Length", selection ? selection[1] - selection[0] + 1 : info.size);
  res.status(selection ? 206 : 200);
  if (req.method === "HEAD" || info.size === 0) return res.end();

  const stream = createReadStream(file, selection ? {start: selection[0], end: selection[1]} : {});
  try {
    await pipeline(stream, res);
  } catch (error) {
    // Browsers routinely cancel a read when the reviewer seeks to another timestamp.
    if ((error as NodeJS.ErrnoException).code !== "ERR_STREAM_PREMATURE_CLOSE") throw error;
  }
}
