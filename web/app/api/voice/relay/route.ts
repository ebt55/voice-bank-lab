export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const unavailable = () => Response.json({ error: "The local voice relay is unavailable." }, {
  status: 503, headers: { "Cache-Control": "no-store" },
});

const validCredential = (text: unknown) => typeof text === "string" && text.length > 0 &&
  text.length <= 256 && !/[^!-~]/.test(text);

export async function POST(request: Request) {
  const origin = request.headers.get("origin");
  if (!origin || origin !== "http://" + request.headers.get("host"))
    return Response.json({ error: "Invalid request origin." }, { status: 403 });
  try {
    const port = Number(process.env.VOICE_BACKEND_PORT ?? 8765);
    if (!Number.isInteger(port) || port < 1 || port > 65535) return unavailable();
    const response = await fetch(`http://127.0.0.1:${port}/api/voice/relay`, {
      method: "POST", headers: { Origin: origin, "Content-Type": "application/json" }, body: "{}",
      cache: "no-store", redirect: "error", signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) return unavailable();
    const lease = await response.json();
    const ice = lease?.ice_server;
    const portMatch = typeof ice?.urls === "string" && /^turn:127\.0\.0\.1:([1-9][0-9]{0,4})\?transport=tcp$/.exec(ice.urls);
    if (!portMatch || portMatch[0] !== ice.urls || Number(portMatch[1]) > 65535 || typeof lease.lease_id !== "string" ||
        lease.lease_id.length !== 32 || /[^a-f0-9]/.test(lease.lease_id) ||
        !validCredential(ice.username) || !validCredential(ice.credential)) return unavailable();
    return Response.json({ lease_id: lease.lease_id, ice_server: {
      urls: ice.urls, username: ice.username, credential: ice.credential,
    } }, { headers: { "Cache-Control": "no-store" } });
  } catch {
    return unavailable();
  }
}
