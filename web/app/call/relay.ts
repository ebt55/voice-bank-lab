export type G1Case = "cards" | "contact" | "installments";
export type CallingFrom = "registered" | "other";
export type G1Assignment = { case: G1Case; calling_from: CallingFrom };
export type VoiceCapabilities = { supported: boolean; loopback_relay: boolean; g1_assignment?: G1Assignment };
export type RelayLease = { lease_id: string; ice_server: RTCIceServer };

const validCredential = (text: unknown): text is string => typeof text === "string" && text.length > 0 &&
  text.length <= 256 && !/[^!-~]/.test(text);

export function voiceCapabilities(value: unknown): VoiceCapabilities | null {
  if (value === null || typeof value !== "object") return null;
  const { supported, loopback_relay, g1_assignment: assignment } = value as Partial<VoiceCapabilities>;
  if (typeof supported !== "boolean" || supported !== loopback_relay) return null;
  if (assignment === undefined) return { supported, loopback_relay };
  if (!supported || !assignment || !["cards", "contact", "installments"].includes(assignment.case) ||
      !["registered", "other"].includes(assignment.calling_from)) return null;
  return { supported, loopback_relay, g1_assignment: { case: assignment.case, calling_from: assignment.calling_from } };
}

export function relayLease(value: unknown): RelayLease | null {
  if (value === null || typeof value !== "object") return null;
  const { lease_id, ice_server } = value as Partial<RelayLease>;
  if (typeof lease_id !== "string" || lease_id.length !== 32 || /[^a-f0-9]/.test(lease_id) ||
      !ice_server || typeof ice_server.urls !== "string") return null;
  const { urls, username, credential } = ice_server;
  const match = /^turn:127\.0\.0\.1:([1-9][0-9]{0,4})\?transport=tcp$/.exec(urls);
  if (!match || match[0] !== urls || Number(match[1]) > 65535 ||
      !validCredential(username) || !validCredential(credential)) return null;
  return { lease_id, ice_server: { urls, username, credential } };
}

export function hasLoopbackRelayCandidates(sdp: string): boolean {
  const lines = sdp.split(/\r?\n/).filter(line => line.startsWith("a=candidate:"));
  return lines.length > 0 && lines.every(line => {
    const fields = line.split(/\s+/);
    return fields[2]?.toLowerCase() === "udp" && fields[4] === "127.0.0.1" && fields[6] === "typ" && fields[7] === "relay";
  });
}
