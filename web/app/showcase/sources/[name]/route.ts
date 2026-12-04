import fs from "node:fs/promises";
import path from "node:path";
import { docsRoot, sourceFiles } from "../../reader";

export const dynamic = "force-static";
export const dynamicParams = false;

export function generateStaticParams() {
  return Array.from(sourceFiles.keys(), name => ({ name }));
}

export async function GET(_request: Request, context: { params: Promise<{ name: string }> }) {
  const { name } = await context.params;
  const relative = sourceFiles.get(name);
  if (!relative) return new Response("Unknown exhibit", { status: 404 });
  const bytes = await fs.readFile(path.join(docsRoot(), relative));
  const types: Record<string, string> = { ".png": "image/png", ".gif": "image/gif", ".flac": "audio/flac",
    ".json": "application/json", ".md": "text/plain; charset=utf-8", ".gz": "application/gzip" };
  const mime = types[path.extname(name)];
  return new Response(new Uint8Array(bytes), { headers: { "Content-Type": mime } });
}
