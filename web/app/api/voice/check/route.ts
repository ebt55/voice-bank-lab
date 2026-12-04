import { voiceCapabilities } from "../../../call/relay.ts";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const json = (body: unknown, status = 200) => Response.json(body, {
  status, headers: { "Cache-Control": "no-store" },
});

function backend() {
  const port = Number(process.env.VOICE_BACKEND_PORT ?? 8765);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid local voice port");
  return `http://127.0.0.1:${port}`;
}

export async function GET() {
  try {
    const response = await fetch(backend() + "/health", { cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(2000) });
    const health = response.ok ? await response.json() : null;
    const settings = voiceCapabilities({ supported: health?.connection_check, loopback_relay: health?.loopback_relay,
      g1_assignment: health?.g1_assignment });
    if (settings) return json(settings);
  } catch {
    // An unreachable backend is different from an explicit direct-ICE capability.
  }
  return json({ error: "The local voice connection settings are unavailable." }, 503);
}

export async function POST(request: Request) {
  const origin = request.headers.get("origin");
  if (!origin || origin !== "http://" + request.headers.get("host"))
    return json({ error: "Invalid request origin." }, 403);
  const offer = await request.json().catch(() => null);
  if (offer?.type !== "offer" || typeof offer.sdp !== "string" || offer.sdp.length > 100000 ||
      typeof offer.relay_lease_id !== "string" || offer.relay_lease_id.length !== 32 || /[^a-f0-9]/.test(offer.relay_lease_id))
    return json({ error: "Invalid WebRTC offer." }, 400);
  try {
    // A failed check must never follow a redirect to the call endpoint.
    const response = await fetch(backend() + "/api/voice/check", {
      method: "POST", headers: { "Content-Type": "application/json", Origin: origin },
      body: JSON.stringify({ type: "offer", sdp: offer.sdp, relay_lease_id: offer.relay_lease_id }),
      cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) return json({ error: "The local connection check could not start." }, response.status);
    const answer = await response.json();
    if (answer?.type !== "answer" || typeof answer.sdp !== "string")
      return json({ error: "The local connection check returned an invalid answer." }, 502);
    return json({ type: "answer", sdp: answer.sdp });
  } catch {
    return json({ error: "The local connection check is unavailable." }, 503);
  }
}
