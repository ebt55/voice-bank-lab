export const startupStatus = {
  audio: "Starting browser audio",
  worklet: "Loading the audio worklet",
  capabilities: "Checking the local voice server settings",
  input: "Preparing caller audio",
  relay: "Preparing the private loopback relay",
  offer: "Preparing the WebRTC offer",
  candidates: "Gathering local ICE candidates",
  relayCandidates: "Gathering the loopback relay candidate",
  signaling: "Connecting to the local voice server",
  answer: "Applying the server’s WebRTC answer",
  ice: "Establishing local WebRTC connectivity",
  channel: "Waiting for the WebRTC data channel",
  ready: "Waiting for the voice server’s ready response",
  activation: "Starting the call on the checked connection",
} as const;

export type StartupStage = keyof typeof startupStatus;
export type LinkState = { ice: RTCIceConnectionState; peer: RTCPeerConnectionState; data: RTCDataChannelState };

export function linkStage({ ice, peer, data }: LinkState): "ice" | "channel" | "ready" {
  if (data === "open") return "ready";
  if (ice === "connected" || ice === "completed" || peer === "connected") return "channel";
  return "ice";
}

export function pendingLinkStage(link: LinkState, stage?: StartupStage) {
  if (stage === "ready" || stage === "activation") return stage;
  const observed = linkStage(link);
  return stage === "channel" && observed === "ice" ? stage : observed;
}

export function startupError(stage: StartupStage, { name, status, link }: {
  name?: string; status?: number; link?: LinkState;
} = {}): string {
  const timedOut = name === "TimeoutError";
  switch (stage) {
    case "audio": return "The browser could not start its audio engine.";
    case "worklet": return timedOut ? "The browser timed out loading the local audio worklet."
      : "The browser could not load or initialize the local audio worklet.";
    case "capabilities": return "The browser could not confirm the local voice server’s connection settings. No call was started.";
    case "input": return name === "NotAllowedError" ? "The browser did not grant microphone access."
      : name === "NotFoundError" ? "The browser could not find a microphone."
      : "The browser could not prepare caller audio.";
    case "relay": return "The browser could not configure the private loopback relay. No call was started.";
    case "offer": return "The browser could not create the local WebRTC offer.";
    case "candidates": return "The browser could not gather local WebRTC candidates.";
    case "relayCandidates": return "The browser could not gather an approved loopback relay candidate. No call was started.";
    case "signaling": {
      if (status === 412) return "The assigned test or calling line changed. Refresh this page to load the current call.";
      if (status === 409) return "The local voice server reports an active call (HTTP 409).";
      if (status === 429) return "The local voice server declined the call budget (HTTP 429).";
      if (status && status >= 400 && status <= 599) return `The local voice server could not accept the offer (HTTP ${status}).`;
      return timedOut ? "The local voice server took too long to answer the WebRTC offer."
        : "The browser could not send the WebRTC offer to the local voice server.";
    }
    case "answer": return "The browser could not apply the local voice server’s WebRTC answer.";
    case "activation": return "The local connection checked out, but the voice service did not finish starting the call.";
    default: {
      const diagnostic = link ? ` (ICE ${link.ice}, peer ${link.peer}, data ${link.data})` : "";
      if (stage === "ready") return `The voice server did not confirm readiness${diagnostic}.`;
      if (stage === "channel") return `The WebRTC data channel did not open${diagnostic}.`;
      return `Local WebRTC connectivity could not be established${diagnostic}.`;
    }
  }
}

export function endingError(reason: unknown, link: LinkState, stage?: StartupStage): string | null {
  switch (reason) {
    case "caller_hangup":
    case "fixture_complete":
    case "connection_check_complete": return null;
    case "ready_timeout": return startupError(pendingLinkStage(link, stage), { link });
    case "budget_cap": return "The local voice server declined the call budget.";
    case "setup_failed": return "The local voice server could not finish setting up the call.";
    case "activation_timeout": return startupError("activation");
    case "speech_provider_error": return "A speech service could not continue the call.";
    case "playout_verification_failed": return "The call ended because we could not verify that the full confirmation played. The change you were asked to confirm was not made.";
    case "model_error": return "The model service could not continue the call.";
    case "session_time_limit": return "The call reached its time limit.";
    case "cost_envelope": return "The call reached its usage limit.";
    case "peer_disconnected": return "The local WebRTC connection closed before the call ended.";
    case "server_shutdown": return "The local voice server stopped before the call ended.";
    default: return "The local voice server stopped the call unexpectedly.";
  }
}
