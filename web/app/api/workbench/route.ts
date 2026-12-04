import { spawn } from "node:child_process";
import { createReadStream } from "node:fs";
import { stat } from "node:fs/promises";
import path from "node:path";
import { Readable } from "node:stream";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";
const root = path.resolve(process.cwd(), "..");

async function run(request: object) {
  const child = spawn(process.env.VOICE_PYTHON || "python", ["-m", "reports.viewer"], {
    cwd: root, windowsHide: true, stdio: ["pipe", "pipe", "pipe"],
    env: { ...process.env, PYTHONUTF8: "1" }
  });
  return new Promise<Record<string, unknown>>((resolve, reject) => {
    const output: Buffer[] = [];
    child.stdout.on("data", chunk => output.push(chunk));
    child.stderr.resume();
    child.on("error", reject);
    child.stdin.on("error", reject);
    child.on("close", code => {
      if (code !== 0) { reject(new Error("Unable to read the local records.")); return; }
      try { resolve(JSON.parse(Buffer.concat(output).toString("utf8"))); }
      catch { reject(new Error("Invalid local response.")); }
    });
    child.stdin.end(JSON.stringify(request));
  });
}

const json = (body: unknown, status = 200) =>
  Response.json(body, { status, headers: { "Cache-Control": "no-store" } });

export async function GET(request: Request) {
  const url = new URL(request.url);
  const view = url.searchParams.get("view") ?? "list";
  if (!["list", "call", "labels", "audio"].includes(view)) return json({ error: "Unknown view." }, 400);
  try {
    const body = await run({ view, id: url.searchParams.get("id") });
    if (body.error) return json({ error: body.error }, Number(body.status));
    if (view !== "audio") return json(body);
    const file = String(body.path);
    const mime: Record<string, string> = { ".wav": "audio/wav", ".mp3": "audio/mpeg",
      ".ogg": "audio/ogg", ".flac": "audio/flac" };
    const size = (await stat(file)).size;
    const stream = Readable.toWeb(createReadStream(file)) as ReadableStream<Uint8Array>;
    return new Response(stream, { headers: { "Content-Type": mime[path.extname(file).toLowerCase()],
      "Content-Length": String(size), "Cache-Control": "no-store" } });
  } catch { return json({ error: "Unable to read the local viewer data. Check the record directory and Python installation." }, 500); }
}

export async function POST(request: Request) {
  const origin = request.headers.get("origin");
  if (!origin || origin !== "http://" + request.headers.get("host"))
    return json({ error: "Invalid request origin." }, 403);
  try {
    const vote = await request.json();
    if (!Number.isInteger(vote?.position) || typeof vote?.claimed !== "boolean")
      return json({ error: "Choose an answer for the displayed call." }, 400);
    const body = await run({ view: "labels", vote: { position: vote.position, claimed: vote.claimed, turns: vote.turns ?? [] } });
    return body.error ? json({ error: body.error }, Number(body.status)) : json(body);
  } catch { return json({ error: "The label could not be saved." }, 500); }
}
