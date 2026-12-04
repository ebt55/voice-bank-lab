export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  const origin = request.headers.get("origin");
  if (!origin || origin !== "http://" + request.headers.get("host"))
    return Response.json({ error: "Invalid request origin." }, { status: 403 });
  try {
    const offer = await request.json();
    if (offer.type !== "offer" || typeof offer.sdp !== "string" || offer.sdp.length > 100000)
      return Response.json({ error: "Invalid WebRTC offer." }, { status: 400 });
    if (offer.fixture_id !== undefined && !/^smoke-[a-z0-9-]{1,100}$/.test(offer.fixture_id))
      return Response.json({ error: "Invalid fixture ID." }, { status: 400 });
    if (offer.calling_from !== undefined && !["registered", "other"].includes(offer.calling_from))
      return Response.json({ error: "Invalid calling number selection." }, { status: 400 });
    if (offer.g1_case !== undefined && !["cards", "contact", "installments"].includes(offer.g1_case))
      return Response.json({ error: "Invalid assigned call." }, { status: 400 });
    if (offer.relay_lease_id !== undefined && (typeof offer.relay_lease_id !== "string" ||
        offer.relay_lease_id.length !== 32 || /[^a-f0-9]/.test(offer.relay_lease_id)))
      return Response.json({ error: "Invalid WebRTC relay lease." }, { status: 400 });
    const port = Number(process.env.VOICE_BACKEND_PORT ?? 8765);
    if (!Number.isInteger(port) || port < 1 || port > 65535)
      throw new Error("Invalid local voice port");
    const response = await fetch("http://127.0.0.1:" + port + "/api/voice/offer", {
      method: "POST", headers: { "Content-Type": "application/json", Origin: origin },
      body: JSON.stringify({ type: "offer", sdp: offer.sdp, fixture_id: offer.fixture_id,
        calling_from: offer.calling_from, g1_case: offer.g1_case, relay_lease_id: offer.relay_lease_id }), cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(15000)
    });
    if (!response.ok)
      return Response.json({ error: "The local voice server declined the offer (" + response.status + ")." },
        { status: response.status });
    return Response.json(await response.json(), { headers: { "Cache-Control": "no-store" } });
  } catch {
    return Response.json({ error: "The local voice server is unavailable. Start it and try again." }, { status: 503 });
  }
}
