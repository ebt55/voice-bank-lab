import { Playout } from "/playout.mjs";

const playout = new Playout();
const requestedNodes = [];
const observations = {};
let sessionId;
let reply = null;
let lastCallerAudio = null;
let pendingBarge = null;
let afterEnd = null;

function showResult(result) {
  const output = document.getElementById("trial-result");
  if (output.dataset.ready === "true") return;
  output.textContent = JSON.stringify(result);
  output.dataset.ready = "true";
}

function waitForGathering(peer) {
  return new Promise((resolve, reject) => {
    if (peer.iceGatheringState === "complete") return resolve();
    const timeout = setTimeout(() => reject(new Error("ice_timeout")), 8000);
    peer.addEventListener("icegatheringstatechange", () => {
      if (peer.iceGatheringState === "complete") { clearTimeout(timeout); resolve(); }
    });
  });
}

async function start() {
  const context = new AudioContext({ sampleRate: 48000 });
  await context.resume();
  await context.audioWorklet.addModule("/playout-observer.js");
  const prepared = await (await fetch("/serial/nodes")).json();
  const assets = new Map(await Promise.all(prepared.map(async node => {
    const response = await fetch(`/serial/audio/${encodeURIComponent(node)}`);
    if (!response.ok) throw new Error("caller_wav_missing");
    return [node, await context.decodeAudioData(await response.arrayBuffer())];
  })));
  const outgoing = context.createMediaStreamDestination();
  const carrier = context.createOscillator();
  const carrierGain = context.createGain();
  carrier.frequency.value = 113;
  carrierGain.gain.value = .0005;
  carrier.connect(carrierGain).connect(outgoing);
  carrier.start();

  const inputMonitor = new AudioWorkletNode(context, "playout-observer");
  const silent = context.createGain();
  silent.gain.value = 0;
  context.createMediaStreamSource(outgoing.stream).connect(inputMonitor).connect(silent).connect(context.destination);
  inputMonitor.port.onmessage = ({ data }) => {
    if (data.rms < .012) return;
    lastCallerAudio = data.end_ms;
    if (pendingBarge && pendingBarge.inputAt === null && data.end_ms >= pendingBarge.scheduledAt) {
      pendingBarge.inputAt = data.end_ms - data.length_ms;
      observations[pendingBarge.id].barge_injected_offset_ms = Math.round(pendingBarge.inputAt - pendingBarge.replyFirst);
    }
  };

  function callerAudio(node, when) {
    requestedNodes.push(node);
    const buffer = assets.get(node);
    if (!buffer) throw new Error("unknown_caller_node");
    const source = new AudioBufferSourceNode(context, { buffer });
    source.connect(outgoing);
    source.onended = () => source.disconnect();
    source.start(when);
  }

  const peer = new RTCPeerConnection({ iceServers: [], bundlePolicy: "max-bundle" });
  const channel = peer.createDataChannel("voice", { ordered: true });
  const send = value => {
    if (channel.readyState === "open") channel.send(JSON.stringify(value));
  };
  let ended = false;
  let keepAlive;
  let turnTimer;
  let turnLimitMs = 53000;
  function beginWait() {
    clearTimeout(turnTimer);
    turnTimer = setTimeout(() => {
      if (reply) send({ type: "playout_check", turn_id: reply.id, reason: "deadline", ...playout.metrics() });
      send({ type: "serial_abort", reason: "turn_time_limit" });
    }, turnLimitMs);
  }
  function terminate(reason) {
    if (ended) return;
    ended = true;
    clearInterval(keepAlive);
    clearTimeout(turnTimer);
    showResult({ reason, sessionId, observations, caller_nodes: [...requestedNodes] });
  }
  channel.onopen = () => {
    channel.send("ping");
    keepAlive = setInterval(() => { if (channel.readyState === "open") channel.send("ping"); }, 1000);
    send({ type: "ready" });
  };
  channel.onclose = () => terminate("connection_closed");
  peer.onconnectionstatechange = () => {
    if (peer.connectionState === "failed") terminate("peer_failed");
  };
  const remote = new Audio();
  let speaker;
  peer.ontrack = ({ track }) => {
    const decoded = new MediaStream([track]);
    remote.srcObject = decoded;
    remote.muted = true;
    void remote.play().catch(() => terminate("browser_playback_failed"));
    speaker = context.createGain();
    const monitor = new AudioWorkletNode(context, "playout-observer");
    context.createMediaStreamSource(decoded).connect(speaker).connect(monitor).connect(context.destination);
    monitor.port.onmessage = ({ data }) => {
      if (ended || context.state !== "running" || !decoded.active) return;
      if (pendingBarge?.interrupted && pendingBarge.inputAt !== null && data.rms < .004) {
        const quiet = data.end_ms - data.length_ms;
        if (quiet >= pendingBarge.inputAt) {
          observations[pendingBarge.id].barge_stop_ms = Math.round(quiet - pendingBarge.inputAt);
          pendingBarge = null;
        }
      }
      if (!reply) return;
      if (reply.first === null && data.rms >= .004 && data.end_ms >= reply.floor) {
        reply.first = Math.max(reply.floor, data.end_ms - data.length_ms);
        const elapsed = reply.callerEnd === null ? null : reply.first - reply.callerEnd;
        if (elapsed !== null && elapsed >= 0) observations[reply.id].client_audio_ms = Math.round(elapsed);
        if (reply.bargeNode !== null && !reply.afterEnd) {
          const when = Math.max(context.currentTime + .015, (reply.first + reply.bargeOffset) / 1000);
          pendingBarge = { id: reply.id, replyFirst: reply.first, scheduledAt: when * 1000,
            inputAt: null, interrupted: false };
          callerAudio(reply.bargeNode, when);
        }
      }
      const outputTime = context.getOutputTimestamp().contextTime * 1000;
      const ack = playout.observe(data, outputTime);
      if (ack) {
        if (reply.afterEnd) afterEnd = { id: reply.id, first: reply.first, offset: reply.bargeOffset };
        send({ ...ack, client_audio_ms: observations[reply.id].client_audio_ms ?? null });
      }
    };
  };
  for (const track of outgoing.stream.getAudioTracks()) peer.addTrack(track, outgoing.stream);
  channel.onmessage = ({ data }) => {
    if (typeof data !== "string" || !data.startsWith("{") || ended) return;
    try {
      const message = JSON.parse(data);
      switch (message.type) {
        case "ready":
          sessionId = message.session_id;
          if (message.mode === "live") turnLimitMs = Math.min(turnLimitMs, message.wall_seconds * 1000);
          break;
        case "caller_ready":
          beginWait();
          if (message.trigger === "after_end" && afterEnd) {
            const when = Math.max(context.currentTime + .015, (afterEnd.first + afterEnd.offset) / 1000);
            pendingBarge = { id: afterEnd.id, replyFirst: afterEnd.first, scheduledAt: when * 1000,
              inputAt: null, interrupted: false };
            callerAudio(message.node_id, when);
            afterEnd = null;
          } else if (message.trigger !== "barge") callerAudio(message.node_id, context.currentTime + .26);
          break;
        case "assistant_start":
          reply = { id: message.turn_id, first: null, callerEnd: lastCallerAudio,
            floor: context.currentTime * 1000, bargeNode: message.barge_node_id ?? null,
            bargeOffset: message.barge_in_ms ?? null, afterEnd: message.barge_timing === "after_end" };
          observations[reply.id] = {};
          playout.start(reply.id, reply.floor);
          if (speaker) speaker.gain.value = 1;
          break;
        case "playout_challenge":
          if (reply?.id === message.turn_id) playout.challenge(message.turn_id, message.proof_id);
          break;
        case "assistant_played":
          playout.interrupt(message.turn_id);
          if (reply?.id === message.turn_id) { reply = null; clearTimeout(turnTimer); }
          break;
        case "assistant_incomplete":
          playout.interrupt(message.turn_id);
          if (reply?.id === message.turn_id) reply = null;
          if (speaker) speaker.gain.value = 0;
          break;
        case "interrupted":
          if (reply?.id === message.turn_id)
            send({ type: "playout_check", turn_id: reply.id, reason: "interrupted", ...playout.metrics() });
          playout.interrupt(message.turn_id);
          if (pendingBarge?.id === message.turn_id) pendingBarge.interrupted = true;
          if (reply?.id === message.turn_id) reply = null;
          if (speaker) speaker.gain.value = 0;
          break;
        case "fixture_done":
          terminate("completed");
          send({ type: "hangup" });
          break;
        case "stopped": terminate(message.reason ?? "stopped"); break;
        case "error": terminate(message.reason ?? "provider_error"); break;
      }
    } catch { terminate("invalid_server_event"); }
  };
  const offer = await peer.createOffer();
  await peer.setLocalDescription(offer);
  await waitForGathering(peer);
  const response = await fetch("/api/voice/offer", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ type: "offer", sdp: peer.localDescription.sdp }) });
  if (!response.ok) throw new Error(`offer_${response.status}`);
  const answer = await response.json();
  await peer.setRemoteDescription({ type: "answer", sdp: answer.sdp });
}

document.getElementById("start").addEventListener("click", () => {
  start().catch(error => {
    showResult({ reason: String(error?.message ?? "browser_error"), sessionId, observations });
  });
}, { once: true });
