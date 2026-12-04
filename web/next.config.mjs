import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const isStaticExport = process.env.STATIC_EXPORT === "1";
const rawBasePath = (process.env.NEXT_BASE_PATH || "").trim().replace(/\/+$/, "");

/** @type {import("next").NextConfig} */
const nextConfig = isStaticExport
  ? {
      output: "export",
      trailingSlash: true,
      images: { unoptimized: true },
      ...(rawBasePath ? { basePath: rawBasePath } : {}),
    }
  : {};

export default nextConfig;

function removeJunctionSafely(linkPath) {
  try {
    const stat = fs.lstatSync(linkPath);
    if (stat.isSymbolicLink()) {
      fs.unlinkSync(linkPath);
    }
  } catch {
    // Link absent.
  }
}

function relativizeHtmlAssets(outDir) {
  if (rawBasePath) return;
  const stack = [outDir];
  while (stack.length > 0) {
    const current = stack.pop();
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const full = path.join(current, entry.name);
      if (entry.isDirectory()) {
        stack.push(full);
        continue;
      }
      if (path.extname(entry.name).toLowerCase() !== ".html") continue;
      const relDir = path.relative(outDir, path.dirname(full));
      const depth = relDir ? relDir.split(path.sep).filter(Boolean).length : 0;
      const prefix = depth === 0 ? "./" : "../".repeat(depth);
      const html = fs.readFileSync(full, "utf8");
      const updated = html.replace(/(["'])\/_next\//g, `$1${prefix}_next/`);
      if (updated !== html) {
        fs.writeFileSync(full, updated, "utf8");
      }
    }
  }
}

function assertCleanStaticBundle(outDir) {
  const showcaseIndex = path.join(outDir, "showcase", "index.html");
  if (!fs.existsSync(showcaseIndex)) {
    throw new Error(`Expected static export page missing: ${showcaseIndex}`);
  }
  const textExtensions = new Set([".html", ".js", ".css", ".json", ".txt"]);
  const stack = [outDir];
  let audioCount = 0;
  let htmlCount = 0;
  while (stack.length > 0) {
    const current = stack.pop();
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const full = path.join(current, entry.name);
      if (entry.isDirectory()) {
        stack.push(full);
        continue;
      }
      const ext = path.extname(entry.name).toLowerCase();
      if (ext === ".mp3" || ext === ".flac") {
        audioCount += 1;
      }
      if (ext === ".html") {
        htmlCount += 1;
      }
      if (textExtensions.has(ext)) {
        const content = fs.readFileSync(full, "utf8");
        if (content.includes("127.0.0.1")) {
          throw new Error(`Static export file contains loopback URL (127.0.0.1): ${full}`);
        }
        if (/(?:[a-z]:[\\/]+users[\\/]+|\/(?:Users|home)\/)\w+/i.test(content)) {
          throw new Error(`Static export file contains local workstation path: ${full}`);
        }
      }
    }
  }
  return { htmlCount, audioCount };
}

function runStaticExport() {
  const webDir = path.dirname(fileURLToPath(import.meta.url));
  const repoRoot = path.resolve(webDir, "..");
  const workRoot = path.join(repoRoot, ".work");
  const stageDir = path.join(workRoot, "next-static-export");
  const outDir = path.join(webDir, "out");

  fs.mkdirSync(workRoot, { recursive: true });
  removeJunctionSafely(path.join(stageDir, "node_modules"));
  fs.rmSync(stageDir, { recursive: true, force: true });
  fs.mkdirSync(path.join(stageDir, "app"), { recursive: true });

  fs.symlinkSync(
    path.join(webDir, "node_modules"),
    path.join(stageDir, "node_modules"),
    process.platform === "win32" ? "junction" : "dir",
  );

  for (const file of ["package.json", "tsconfig.json", "next-env.d.ts", "next.config.mjs"]) {
    const src = path.join(webDir, file);
    if (fs.existsSync(src)) {
      fs.copyFileSync(src, path.join(stageDir, file));
    }
  }

  fs.cpSync(path.join(webDir, "public"), path.join(stageDir, "public"), { recursive: true });
  fs.copyFileSync(path.join(webDir, "app", "style.css"), path.join(stageDir, "app", "style.css"));
  fs.cpSync(path.join(webDir, "app", "showcase"), path.join(stageDir, "app", "showcase"), { recursive: true });

  fs.writeFileSync(
    path.join(stageDir, "app", "layout.tsx"),
    `import type { ReactNode } from "react";
import "./style.css";

export const metadata = {
  title: "Voice Agent Battery · Paired policy evaluation",
  description:
    "Paired development and blind audio results, original recordings and simulated bank outcomes.",
};

export default function StaticRootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
`,
    "utf8",
  );

  fs.writeFileSync(
    path.join(stageDir, "app", "page.tsx"),
    `export default function StaticRootRedirect() {
  return (
    <>
      <meta httpEquiv="refresh" content="0; url=./showcase/" />
      <script
        dangerouslySetInnerHTML={{
          __html:
            "if (typeof window !== 'undefined') { var p = window.location.pathname.replace(/\\/index\\.html$/, '').replace(/\\/$/, ''); window.location.replace(p + '/showcase/' + window.location.search + window.location.hash); }",
        }}
      />
      <main style={{ maxWidth: 720, margin: "64px auto", padding: "0 20px", fontFamily: "system-ui, sans-serif" }}>
        <h1 style={{ fontSize: 28, marginBottom: 12 }}>Transactional Voice Agent · Replay Studio</h1>
        <p>
          <a href="./showcase/" style={{ color: "#124740", fontWeight: 600 }}>
            Open the case study and recordings
          </a>
        </p>
      </main>
    </>
  );
}
`,
    "utf8",
  );

  try {
    const nextBin = path.join(webDir, "node_modules", "next", "dist", "bin", "next");
    const result = spawnSync(process.execPath, [nextBin, "build", "--webpack"], {
      cwd: stageDir,
      stdio: "inherit",
      env: {
        ...process.env,
        STATIC_EXPORT: "1",
        NEXT_TELEMETRY_DISABLED: "1",
      },
    });
    if (result.status !== 0) {
      process.exit(result.status ?? 1);
    }

    fs.rmSync(outDir, { recursive: true, force: true });
    fs.cpSync(path.join(stageDir, "out"), outDir, { recursive: true });
    relativizeHtmlAssets(outDir);
    const stats = assertCleanStaticBundle(outDir);
    console.log(
      `Static Replay Studio exported to ${outDir} (${stats.htmlCount} HTML pages, ${stats.audioCount} audio files, 0 loopback/local-path leaks).`,
    );
  } finally {
    removeJunctionSafely(path.join(stageDir, "node_modules"));
    fs.rmSync(stageDir, { recursive: true, force: true });
  }
}

const isDirectEntry =
  typeof process.argv[1] === "string" &&
  import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;

if (isDirectEntry && process.argv.includes("--export")) {
  runStaticExport();
}
