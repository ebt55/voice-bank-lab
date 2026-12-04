import test from "node:test";
import assert from "node:assert/strict";
import { endingError, linkStage, startupError } from "./app/call/startup.ts";
import { GET, POST } from "./app/api/voice/check/route.ts";
import { POST as offer } from "./app/api/voice/offer/route.ts";
import { POST as relay } from "./app/api/voice/relay/route.ts";
import { hasLoopbackRelayCandidates, relayLease, voiceCapabilities } from "./app/call/relay.ts";

test("reports distinct worklet, permission, and signaling failures", () => {
  assert.match(startupError("worklet", { name: "TimeoutError" }), /timed out loading the local audio worklet/);
  assert.match(startupError("input", { name: "NotAllowedError" }), /did not grant microphone access/);
  assert.match(startupError("signaling", { status: 429 }), /budget \(HTTP 429\)/);
  assert.match(startupError("answer"), /could not apply.+WebRTC answer/);
});

test("splits local ICE, data-channel and server readiness failures", () => {
  const ice = { ice: "checking", peer: "connecting", data: "connecting" };
  const channel = { ice: "completed", peer: "connected", data: "connecting" };
  const ready = { ...channel, data: "open" };
  assert.equal(linkStage(ice), "ice");
  assert.equal(linkStage(channel), "channel");
  assert.equal(linkStage(ready), "ready");
  assert.match(endingError("ready_timeout", ice), /connectivity could not be established \(ICE checking, peer connecting, data connecting\)/);
  assert.match(endingError("ready_timeout", channel), /data channel did not open/);
  assert.match(endingError("ready_timeout", ready), /did not confirm readiness/);
  assert.match(endingError("ready_timeout", { ice: "disconnected", peer: "closed", data: "closed" }, "ready"),
    /did not confirm readiness/);
});

test("a hangup ends normally and an unknown server reason remains private", () => {
  const link = { ice: "completed", peer: "connected", data: "open" };
  assert.equal(endingError("caller_hangup", link), null);
  assert.equal(endingError("unexpected internal error at " + ["", "Users", "test-user", "private.log"].join("/"), link),
    "The local voice server stopped the call unexpectedly.");
});

test("a failed confirmation identifies only the pending change as unmade", () => {
  const link = { ice: "completed", peer: "connected", data: "open" };
  assert.equal(endingError("playout_verification_failed", link),
    "The call ended because we could not verify that the full confirmation played. The change you were asked to confirm was not made.");
});

const origin = "http://127.0.0.1:3000";
const relayId = "e".repeat(32);
const request = (from = origin, path = "check", relay_lease_id = relayId) => new Request(`${origin}/api/voice/${path}`, {
  method: "POST", headers: { origin: from, host: "127.0.0.1:3000" },
  body: JSON.stringify({ type: "offer", sdp: "test SDP", fixture_id: "smoke-ignored", calling_from: "other",
    relay_lease_id, credential: "ignored" }),
});

test("the no-spend proxy sends only SDP and the lease ID to the distinct check endpoint", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async (_url, _init) =>
    Response.json({ type: "answer", sdp: "test answer", ignored: "private" }));
  assert.deepEqual(await (await POST(request())).json(), { type: "answer", sdp: "test answer" });
  assert.equal(fetch.mock.callCount(), 1);
  const [destination, init] = fetch.mock.calls[0].arguments;
  assert.equal(new URL(destination).pathname, "/api/voice/check");
  assert.equal(init.redirect, "error");
  assert.deepEqual(JSON.parse(init.body), { type: "offer", sdp: "test SDP", relay_lease_id: relayId });
  assert.equal((await POST(request("http://localhost:3000"))).status, 403);
  assert.equal(fetch.mock.callCount(), 1);
});

test("the no-spend proxy refuses a redirect or unavailable check without any paid offer", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => { throw new Error("Redirect to /api/voice/offer"); });
  const response = await POST(request());
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { error: "The local connection check is unavailable." });
  assert.equal(fetch.mock.callCount(), 1);
  assert.equal(new URL(fetch.mock.calls[0].arguments[0]).pathname, "/api/voice/check");
});

test("availability stays hidden unless the local backend advertises the check", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ mode: "live", connection_check: true, loopback_relay: true }));
  assert.deepEqual(await (await GET()).json(), { supported: true, loopback_relay: true });
  assert.equal(new URL(fetch.mock.calls[0].arguments[0]).pathname, "/health");
  fetch.mock.mockImplementation(async () => Response.json({ mode: "live" }));
  assert.equal((await GET()).status, 503);
  fetch.mock.mockImplementation(async () => Response.json({ mode: "fake", connection_check: false, loopback_relay: false }));
  assert.deepEqual(await (await GET()).json(), { supported: false, loopback_relay: false });
  assert.equal(voiceCapabilities({ supported: false }), null);
  assert.equal(voiceCapabilities({ supported: true, loopback_relay: false }), null);
});

test("only the opaque relay ID is forwarded with the normal offer", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ type: "answer", sdp: "test answer" }));
  assert.equal((await offer(request(origin, "offer", "bad-lease"))).status, 400);
  assert.equal(fetch.mock.callCount(), 0);
  assert.equal((await offer(request(origin, "offer"))).status, 200);
  const [destination, init] = fetch.mock.calls[0].arguments;
  assert.equal(new URL(destination).pathname, "/api/voice/offer");
  assert.equal(init.redirect, "error");
  const body = JSON.parse(init.body);
  assert.equal(body.relay_lease_id, relayId);
  assert.equal(body.credential, undefined);
});

test("publishes only the assigned case and line and refuses malformed assignments", async t => {
  const health = { mode: "live", connection_check: true, loopback_relay: true };
  const assignment = { case: "contact", calling_from: "other", account_id: "private", code: "private" };
  const mocked = t.mock.method(globalThis, "fetch", async () => Response.json({ ...health, g1_assignment: assignment }));
  assert.deepEqual(await (await GET()).json(), { supported: true, loopback_relay: true,
    g1_assignment: { case: "contact", calling_from: "other" } });
  for (const malformed of [null, { case: "unknown", calling_from: "other" }, { case: "contact", calling_from: "unknown" }]) {
    mocked.mock.mockImplementation(async () => Response.json({ ...health, g1_assignment: malformed }));
    assert.equal((await GET()).status, 503);
  }
});

test("sends the displayed G1 case and selected line to the call endpoint", async t => {
  const mocked = t.mock.method(globalThis, "fetch", async () => Response.json({ type: "answer", sdp: "test" }));
  function assigned(caseName) {
    return new Request(origin + "/api/voice/offer", { method: "POST", headers: { origin, host: "127.0.0.1:3000" },
      body: JSON.stringify({ type: "offer", sdp: "test", g1_case: caseName, calling_from: "other", relay_lease_id: relayId }) });
  }
  assert.equal((await offer(assigned("contact"))).status, 200);
  const body = JSON.parse(mocked.mock.calls[0].arguments[1].body);
  assert.deepEqual(body, { type: "offer", sdp: "test", g1_case: "contact", calling_from: "other", relay_lease_id: relayId });
  assert.equal((await offer(assigned("unknown"))).status, 400);
  assert.equal(mocked.mock.callCount(), 1);
  assert.match(startupError("signaling", { status: 412 }), /Refresh this page/);
});

const ice_server = { urls: "turn:127.0.0.1:40001?transport=tcp", username: "ephemeral-user", credential: "ephemeral-secret" };

test("the relay route neither redirects nor approves a nonloopback relay", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ lease_id: relayId, ice_server, ignored: "private" }));
  assert.equal((await relay(request("http://localhost:3000", "relay"))).status, 403);
  assert.equal(fetch.mock.callCount(), 0);
  const response = await relay(request(origin, "relay"));
  assert.deepEqual(await response.json(), { lease_id: relayId, ice_server });
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  const [destination, init] = fetch.mock.calls[0].arguments;
  assert.equal(new URL(destination).pathname, "/api/voice/relay");
  assert.equal(init.redirect, "error");
  assert.equal(init.body, "{}");
  fetch.mock.mockImplementation(async () => Response.json({ lease_id: relayId,
    ice_server: { ...ice_server, urls: "turn:external.invalid:40001?transport=tcp" } }));
  assert.equal((await relay(request(origin, "relay"))).status, 503);
});

test("the browser permits only one literal loopback TURN TCP server and loopback relayed candidates", () => {
  assert.deepEqual(relayLease({ lease_id: relayId, ice_server }), { lease_id: relayId, ice_server });
  for (const urls of ["turn:localhost:9?transport=tcp", "turn:127.0.0.1:65536?transport=tcp",
    "turn:127.0.0.1:9?transport=udp", "turns:127.0.0.1:9?transport=tcp", [ice_server.urls], `${ice_server.urls}\n`]) {
    assert.equal(relayLease({ lease_id: relayId, ice_server: { ...ice_server, urls } }), null);
  }
  assert.equal(relayLease({ lease_id: `${relayId}\n`, ice_server }), null);
  const candidate = "a=candidate:1 1 udp 1 127.0.0.1 41002 typ relay\r\n";
  assert.equal(hasLoopbackRelayCandidates(candidate), true);
  assert.equal(hasLoopbackRelayCandidates("v=0"), false);
  assert.equal(hasLoopbackRelayCandidates(candidate + candidate.replace("127.0.0.1", "203.0.113.10")), false);
  assert.equal(hasLoopbackRelayCandidates(candidate.replace("typ relay", "typ host")), false);
});
