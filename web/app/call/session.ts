import { Playout, type Ack, type TurnId, type Window as SampleWindow } from "./playout";
import { ReceiverInterruption, type ReceiverHold } from "./interruption";
import { hasLoopbackRelayCandidates, relayLease, voiceCapabilities, type CallingFrom, type G1Case } from "./relay";
import { endingError, linkStage, pendingLinkStage, startupError, startupStatus, type LinkState, type StartupStage } from "./startup";

type Notice = { role: "Caller" | "Agent" | "Interrupted"; text: string };
export type Outcome = { grade: { passed: boolean; reason: string }; db_diff: unknown; tool_calls: unknown[] };
export type PhoneMessage = { issue: number; deliveryId: number; text: string };
type CallEnding = "Ended" | "Connection checked" | "Stopped locally";
type Hooks = { status: (value: string) => void; turn: (value: Notice) => void;
  mode: (value: string) => void; done: (outcome?: Outcome, ending?: CallEnding) => void; error: (message: string) => void;
  recording: (value: string) => void; phone: (message: PhoneMessage) => void };

export const fixtures = {
  "smoke-single-verified-funds": "Balance lookup",
  "smoke-single-blocked-card-recovered": "Confirmed card change",
  "smoke-barge-replace-confirmation-after-interruption": "Interrupt and amend an installment",
} as const;

async function gather(peer: RTCPeerConnection) {
  if (peer.iceGatheringState === "complete") return;
  return new Promise<void>((resolve, reject) => {
    const clear = () => { clearTimeout(timer); peer.removeEventListener("icegatheringstatechange", update); };
    const update = () => { if (peer.iceGatheringState === "complete") { clear(); resolve(); } };
    const timer = setTimeout(() => { clear(); reject(new Error("Local ICE gathering timed out.")); }, 8000);
    peer.addEventListener("icegatheringstatechange", update);
    update();
  });
}

async function audioDeadline<T>(work: Promise<T>): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([work, new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new DOMException("", "TimeoutError")), 8000);
    })]);
  } finally {
    clearTimeout(timer);
  }
}

export class VoiceCall {
  private readonly ctx = new AudioContext();
  private readonly peer = new RTCPeerConnection({ iceServers: [], bundlePolicy: "max-bundle" });
  private readonly channel = this.peer.createDataChannel("voice", { ordered: true });
  private readonly playout = new Playout();
  private readonly detector = new ReceiverInterruption();
  private receiverInterruption = false;
  private acknowledgementTurn: TurnId | null = null;
  private committedReceiptProof: string | null = null;
  private receiptRenderId: string | null = null;
  private held: { id: TurnId; metrics: ReturnType<Playout["metrics"]>; abandoned: boolean } | null = null;
  private recoveryTimeout?: ReturnType<typeof setTimeout>;
  private readonly aborter = new AbortController();
  private readonly nodes: AudioNode[] = [];
  private readonly monitors: AudioWorkletNode[] = [];
  private readonly remote = new Audio();
  private mic?: MediaStream;
  private input?: MediaStreamAudioDestinationNode;
  private fixtureClock?: OscillatorNode;
  private speaker?: GainNode;
  private ping?: ReturnType<typeof setInterval>;
  private timeout?: ReturnType<typeof setTimeout>;
  private playbackTimeout?: ReturnType<typeof setTimeout>;
  private burst?: ReturnType<typeof setTimeout>;
  private closed = false;
  private stopping = false;
  private lastCallerMs: number | null = null;
  private previousCallerEnd: number | null = null;
  private callerOnsetMs: number | null = null;
  private interruptionOnsetMs: number | null = null;
  private interruptionCutMs = 0;
  private lastAgentSignalMs: number | null = null;
  private lastCallerActive = false;
  private currentTurn: TurnId | null = null;
  private bargeStopMs: number | null = null;
  private ready = false;
  private proofSent = false;
  private connectionChecked = false;
  private stage: StartupStage = "audio";
  private scriptedInterruptionMs: number | null = null;
  private bargeTurn: TurnId | null = null;
  private afterEnd = false;
  private scheduledAfterEnd: number | null = null;
  private sampleInput?: ChannelMergerNode;
  private recorder?: MediaRecorder;
  private recordingTimer?: ReturnType<typeof setTimeout>;
  private sampleId = "local";

  constructor(private readonly fixture: string | null, private readonly hooks: Hooks,
    private readonly recordSample = false, private readonly callingFrom: CallingFrom = "registered",
    private readonly connectionCheck = false, private readonly g1Case?: G1Case) {}

  phoneShown({ issue, deliveryId }: PhoneMessage) {
    this.send({ type: "phone_message_shown", issue, delivery_id: deliveryId });
  }

  private prepareRecording(input: AudioNode) {
    const mimeType = "audio/webm;codecs=opus";
    if (typeof MediaRecorder === "undefined" || !MediaRecorder.isTypeSupported(mimeType)) {
      this.hooks.recording("Local recording requires WebM audio support.");
      return;
    }
    const destination = this.ctx.createMediaStreamDestination();
    this.sampleInput = this.ctx.createChannelMerger(2);
    input.connect(this.sampleInput, 0, 0);
    this.sampleInput.connect(destination);
    this.nodes.push(this.sampleInput, destination);
    this.recorder = new MediaRecorder(destination.stream, { mimeType });
    const chunks: Blob[] = [];
    this.recorder.ondataavailable = ({ data }) => { if (data.size) chunks.push(data); };
    this.recorder.onerror = () => this.hooks.recording("Local recording failed.");
    this.recorder.onstop = () => {
      if (!chunks.length) { this.hooks.recording("No local recording data was captured."); return; }
      const url = URL.createObjectURL(new Blob(chunks, { type: mimeType }));
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `call-sample-${this.sampleId}.webm`;
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
      this.hooks.recording("Local sample downloaded.");
    };
  }

  private startRecording(sessionId: unknown) {
    if (!this.recorder) return;
    if (typeof sessionId === "string" && /^[a-f0-9]{32}$/.test(sessionId)) this.sampleId = sessionId;
    this.recorder.start(1000);
    this.hooks.recording("Recording a local sample for up to 60 seconds.");
    this.recordingTimer = setTimeout(() => this.stopRecording(), 60_000);
  }

  private stopRecording() {
    clearTimeout(this.recordingTimer);
    if (this.recorder?.state === "recording") this.recorder.stop();
  }

  private send(message: object) {
    if (this.channel.readyState === "open") this.channel.send(JSON.stringify(message));
  }
  private fail(message: string) {
    if (this.closed || this.stopping) return;
    this.dispose(); this.hooks.error(message);
  }

  private progress(stage: StartupStage) {
    if (this.closed || this.stopping || this.ready) return;
    this.stage = stage;
    this.hooks.status(startupStatus[stage]);
  }

  private link(): LinkState {
    return { ice: this.peer.iceConnectionState, peer: this.peer.connectionState, data: this.channel.readyState };
  }

  private failLink() {
    const link = this.link();
    this.fail(startupError(pendingLinkStage(link, this.stage), { link }));
  }

  async start() {
    try {
      await this.connect();
    } catch (error) {
      const name = error instanceof Error ? error.name : undefined;
      this.fail(startupError(this.stage, { name }));
    }
  }

  private async connect() {
    this.progress("audio");
    await audioDeadline(this.ctx.resume());
    if (this.closed || this.stopping) return;
    this.progress("worklet");
    await audioDeadline(this.ctx.audioWorklet.addModule("/playout-observer.js"));
    if (this.closed || this.stopping) return;
    const monitor = new AudioWorkletNode(this.ctx, "playout-observer");
    this.monitors.push(monitor);
    this.nodes.push(monitor);
    let useRelay = false;
    if (!this.fixture) {
      this.progress("capabilities");
      const response = await fetch("/api/voice/check", { cache: "no-store", redirect: "error",
        signal: AbortSignal.any([this.aborter.signal, AbortSignal.timeout(3500)]) });
      const capabilities = response.ok ? voiceCapabilities(await response.json()) : null;
      if (!capabilities || this.connectionCheck && !capabilities.supported) {
        this.fail(startupError("capabilities")); return;
      }
      if (this.closed || this.stopping) return;
      useRelay = capabilities.loopback_relay;
      if (!this.connectionCheck && (capabilities.g1_assignment?.case !== this.g1Case ||
          (capabilities.g1_assignment && capabilities.g1_assignment.calling_from !== this.callingFrom))) {
        this.fail(startupError("signaling", { status: 412 }));
        return;
      }
    }
    this.progress("input");
    if (this.fixture) {
      this.input = this.ctx.createMediaStreamDestination();
      // Keep the outgoing track running between bursts. The tiny continuous
      // signal stays below both the fixture VAD threshold and the caller RMS gate.
      this.fixtureClock = this.ctx.createOscillator();
      const bed = this.ctx.createGain(); bed.gain.value = .0005;
      this.fixtureClock.frequency.value = 113;
      this.fixtureClock.connect(bed).connect(this.input); this.fixtureClock.start();
      this.nodes.push(this.fixtureClock, bed);
      this.mic = this.input.stream;
    } else {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true,
        noiseSuppression: true, autoGainControl: true }, video: false });
      if (this.closed || this.stopping) { stream.getTracks().forEach(t => t.stop()); return; }
      stream.getAudioTracks().forEach(track => { track.enabled = false; });
      this.mic = stream;
    }
    let relayLeaseId: string | undefined;
    if (useRelay) {
      this.progress("relay");
      const response = await fetch("/api/voice/relay", { method: "POST", headers: { "Content-Type": "application/json" },
        body: "{}", cache: "no-store", redirect: "error",
        signal: AbortSignal.any([this.aborter.signal, AbortSignal.timeout(6500)]) });
      const lease = response.ok ? relayLease(await response.json()) : null;
      if (!lease) { this.fail(startupError("relay")); return; }
      if (this.closed || this.stopping) return;
      this.peer.setConfiguration({ iceServers: [lease.ice_server], iceTransportPolicy: "relay", bundlePolicy: "max-bundle" });
      relayLeaseId = lease.lease_id;
    }
    const input = this.ctx.createMediaStreamSource(this.mic);
    if (this.recordSample) this.prepareRecording(input);
    const silent = this.ctx.createGain(); silent.gain.value = 0;
    input.connect(monitor).connect(silent).connect(this.ctx.destination);
    this.nodes.push(input, silent);
    monitor.port.onmessage = ({ data }: MessageEvent<SampleWindow>) => {
      const active = data.rms >= .012;
      if (active) {
        this.lastCallerMs = data.end_ms;
        if (!this.lastCallerActive && this.currentTurn !== null && this.callerOnsetMs === null)
          this.callerOnsetMs = data.end_ms - data.length_ms;
      }
      this.lastCallerActive = active;
      if (!this.closed && !this.stopping && this.receiverInterruption && this.ctx.state === "running") {
        const hold = this.detector.input(data);
        if (hold) this.holdOutput(hold);
      }
    };
    for (const track of this.mic.getAudioTracks()) this.peer.addTrack(track, this.mic);
    this.peer.ontrack = ({ track }) => {
      if (this.closed || this.stopping) return;
      try { this.attachOutput(new MediaStream([track])); }
      catch { this.fail("The browser could not initialize its remote audio output."); }
    };
    this.channel.onopen = () => {
      if (this.closed || this.stopping) return;
      this.progress("ready");
      try {
        this.channel.send("ping");
        this.ping = setInterval(() => { if (this.channel.readyState === "open") this.channel.send("ping"); }, 1000);
        this.send({ type: "ready", ...(this.fixture ? { fixture_id: this.fixture } : {}) });
      } catch { this.failLink(); }
    };
    this.channel.onmessage = ({ data }) => {
      if (typeof data !== "string" || !data.startsWith("{") || this.closed) return;
      try {
        const event = JSON.parse(data);
        if (!this.stopping || event.type === "stopped") this.event(event);
      }
      catch { this.fail("The voice server sent an unreadable event."); }
    };
    const linkChanged = () => {
      if (this.closed || this.stopping) return;
      if (this.peer.connectionState === "failed" || this.peer.iceConnectionState === "failed") {
        if (this.ready) this.fail("The local WebRTC connection failed during the call.");
        else this.failLink();
      } else if (!this.ready && this.stage === "ice") {
        this.progress(linkStage(this.link()));
      }
    };
    this.peer.onconnectionstatechange = linkChanged;
    this.peer.oniceconnectionstatechange = linkChanged;
    const channelEnded = () => {
      if (!this.closed && !this.stopping) {
        if (this.ready) this.fail("The local WebRTC data channel closed during the call.");
        else this.failLink();
      }
    };
    this.channel.onclose = channelEnded;
    this.channel.onerror = channelEnded;
    this.progress("offer");
    const offer = await this.peer.createOffer();
    await this.peer.setLocalDescription(offer);
    this.progress(useRelay ? "relayCandidates" : "candidates");
    await gather(this.peer);
    if (this.closed || this.stopping) return;
    const sdp = this.peer.localDescription?.sdp;
    if (useRelay && (!sdp || !hasLoopbackRelayCandidates(sdp))) {
      this.fail(startupError("relayCandidates")); return;
    }
    this.progress("signaling");
    const description = { type: "offer", sdp, relay_lease_id: relayLeaseId };
    const path = this.connectionCheck ? "/api/voice/check" : "/api/voice/offer";
    const body = this.connectionCheck ? description : { ...description, fixture_id: this.fixture ?? undefined,
      calling_from: this.fixture ? undefined : this.callingFrom, g1_case: this.g1Case };
    const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), redirect: "error",
      signal: AbortSignal.any([this.aborter.signal, AbortSignal.timeout(17000)]) });
    if (!response.ok) { this.fail(startupError("signaling", { status: response.status })); return; }
    this.progress("answer");
    const answer = await response.json();
    if (this.closed || this.stopping) return;
    if (typeof answer?.sdp !== "string") { this.fail(startupError("answer")); return; }
    this.timeout = setTimeout(() => this.failLink(), 16000);
    await this.peer.setRemoteDescription({ type: "answer", sdp: answer.sdp });
    if (this.stage === "answer") this.progress(linkStage(this.link()));
  }

  private attachOutput(stream: MediaStream) {
    // Activate the Chromium decoder. The only audible path is the observed Web Audio route.
    this.remote.srcObject = stream; this.remote.muted = true;
    void this.remote.play().catch(() => this.fail("Browser audio did not start. Retry using the Start call button."));
    const source = this.ctx.createMediaStreamSource(stream);
    const gain = this.ctx.createGain();
    const observer = new AudioWorkletNode(this.ctx, "playout-observer", { processorOptions: { duplex: this.receiverInterruption } });
    this.monitors.push(observer);
    source.connect(gain).connect(observer).connect(this.ctx.destination);
    if (this.sampleInput) gain.connect(this.sampleInput, 0, 1);
    this.speaker = gain; this.nodes.push(source, gain, observer);
    observer.port.onmessage = ({ data }: MessageEvent<SampleWindow>) => {
      if (this.closed || this.stopping || this.ctx.state !== "running" || !stream.active) return;
      if (this.receiverInterruption) this.detector.output(data);
      if (data.rms < .004 && this.interruptionOnsetMs !== null) {
        const quietAt = data.end_ms - data.length_ms;
        if (quietAt >= Math.max(this.interruptionOnsetMs, this.interruptionCutMs)) {
          this.bargeStopMs = Math.round(quietAt - this.interruptionOnsetMs);
          this.interruptionOnsetMs = null;
          this.interruptionCutMs = 0;
        }
      }
      if (data.rms >= .004) {
        this.lastAgentSignalMs = data.end_ms;
        if (this.fixture && this.currentTurn !== null && this.scriptedInterruptionMs !== null) {
          const delay = Math.max(0, this.scriptedInterruptionMs - data.length_ms);
          this.scriptedInterruptionMs = null;
          if (this.afterEnd) this.scheduledAfterEnd = data.end_ms + delay;
          else this.burst = setTimeout(() => this.fixtureBurst(), delay);
        }
      }
      const outputTime = this.ctx.getOutputTimestamp?.().contextTime;
      if (typeof outputTime !== "number") return;
      const ack = this.playout.observe(data, outputTime * 1000);
      if (ack) this.reportPlayout(ack);
    };
  }

  private reportPlayout(ack: Ack) {
    if (ack.turn_id !== this.currentTurn || this.held) return;
    // After reporting completion, only the authoritative response may settle this turn.
    this.acknowledgementTurn = ack.turn_id;
    this.detector.clear();
    const latency = this.previousCallerEnd === null ? null : ack.first_signal_ms - this.previousCallerEnd;
    this.send({ ...ack, ...(this.receiptRenderId ? {render_attempt_id: this.receiptRenderId} : {}),
      client_audio_ms: latency !== null && latency >= 0 ? Math.round(latency) : null,
      barge_stop_ms: this.bargeStopMs });
    this.bargeStopMs = null;
  }

  private fixtureBurst() {
    if (!this.input || this.closed || this.stopping) return;
    const tone = this.ctx.createOscillator(), amp = this.ctx.createGain();
    const t = this.ctx.currentTime + .015;
    tone.frequency.value = 440;
    amp.gain.setValueAtTime(0, t); amp.gain.linearRampToValueAtTime(.25, t + .02);
    amp.gain.setValueAtTime(.25, t + .48); amp.gain.linearRampToValueAtTime(0, t + .5);
    tone.connect(amp).connect(this.input);
    tone.onended = () => { tone.disconnect(); amp.disconnect(); };
    tone.start(t); tone.stop(t + .51);
  }

  private holdOutput(hold: ReceiverHold) {
    if (hold.turn_id !== this.currentTurn || this.acknowledgementTurn === hold.turn_id || !this.speaker || this.held) return;
    const cut = this.ctx.currentTime * 1000;
    this.speaker.gain.value = 0;
    this.interruptionOnsetMs = hold.onset_clock_ms;
    this.interruptionCutMs = cut;
    const metrics = this.playout.metrics();
    this.playout.interrupt(hold.turn_id);
    const held = { id: hold.turn_id, metrics, abandoned: false };
    const attempt = { ...(this.receiptRenderId ? { render_attempt_id: this.receiptRenderId } : {}),
      ...(this.committedReceiptProof ? { proof_id: this.committedReceiptProof } : {}) };
    this.held = held;
    this.send({ type: "playout_check", reason: "receiver_hold", ...hold, ...attempt, cut_clock_ms: Math.round(cut), ...metrics });
    this.recoveryTimeout = setTimeout(() => {
      if (this.closed || this.stopping || this.held !== held || this.currentTurn !== held.id) return;
      held.abandoned = true;
      this.send({ type: "receiver_playout_abandoned", turn_id: held.id, ...attempt });
    }, 1800);
  }

  private clearHold() {
    clearTimeout(this.recoveryTimeout);
    this.held = null;
    this.detector.clear();
  }

  private waitForPlayout(id: TurnId, timeoutMs: number) {
    clearTimeout(this.playbackTimeout);
    this.playbackTimeout = setTimeout(() => {
      this.send({ type: "playout_check", turn_id: id, reason: "deadline", ...this.playout.metrics() });
      if (this.committedReceiptProof && id === this.currentTurn && !this.held) {
        this.send({type: "receipt_playout_timeout", turn_id: id, proof_id: this.committedReceiptProof, render_attempt_id: this.receiptRenderId});
        this.playbackTimeout = setTimeout(() => this.fail("The change was recorded. Delivery of the spoken receipt could not be verified."), 4000);
        return;
      }
      if (this.receiptRenderId) { this.fail("The change was recorded. Delivery of the spoken receipt could not be verified."); return; }
      this.fail("Read-back delivery could not be verified. Start a new call to retry.");
    }, timeoutMs);
  }

  private event(message: Record<string, unknown>) {
    const id = message.turn_id as TurnId;
    switch (message.type) {
      case "connection_challenge":
        if (this.ready || this.proofSent) return;
        if (typeof message.nonce !== "string" || !/^[a-f0-9]{32}$/.test(message.nonce)) {
          this.fail("The local voice server returned an invalid connection check."); break;
        }
        this.proofSent = true;
        try { this.send({ type: "connection_proof", nonce: message.nonce }); }
        catch { this.failLink(); break; }
        if (!this.connectionCheck) {
          this.progress("activation");
          clearTimeout(this.timeout);
          this.timeout = setTimeout(() => this.fail(startupError("activation")), 16000);
        }
        break;
      case "connection_checked":
        if (this.connectionCheck && this.proofSent) {
          this.connectionChecked = true;
          this.stop();
        }
        break;
      case "ready":
        if (this.ready || this.connectionCheck) return;
        this.ready = true; clearTimeout(this.timeout); this.hooks.status("Connected");
        this.receiverInterruption = message.receiver_interruption === true && !this.fixture;
        if (this.receiverInterruption) this.monitors.forEach(monitor => monitor.port.postMessage({ type: "enable_duplex" }));
        if (!this.fixture) this.mic?.getAudioTracks().forEach(track => { track.enabled = true; });
        this.hooks.mode(message.mode === "live" ? "Live speech services" : "Scripted speech services");
        this.startRecording(message.session_id);
        if (this.fixture) this.burst = setTimeout(() => this.fixtureBurst(), 350);
        break;
      case "caller_transcript":
        if (message.final !== false && typeof message.text === "string")
          this.hooks.turn({ role: "Caller", text: message.text });
        break;
      case "phone_message":
        if (Number.isInteger(message.issue) && Number.isInteger(message.delivery_id) && typeof message.text === "string")
          this.hooks.phone({ issue: Number(message.issue), deliveryId: Number(message.delivery_id), text: message.text });
        break;
      case "assistant_start":
        if (typeof id !== "number" && typeof id !== "string") return;
        this.clearHold();
        this.acknowledgementTurn = null;
        this.receiptRenderId = this.committedReceiptProof = null;
        if (this.receiverInterruption) this.detector.start(id);
        this.currentTurn = id; this.callerOnsetMs = null; this.lastAgentSignalMs = null;
        this.scriptedInterruptionMs = typeof message.barge_in_ms === "number" ? message.barge_in_ms : null;
        this.afterEnd = message.barge_timing === "after_end";
        this.scheduledAfterEnd = null;
        this.bargeTurn = this.scriptedInterruptionMs === null || this.afterEnd ? null : id;
        this.previousCallerEnd = this.lastCallerMs;
        this.playout.start(id, this.ctx.currentTime * 1000);
        if (this.speaker) this.speaker.gain.value = 1;
        this.hooks.status("Agent speaking"); break;
      case "assistant_end":
        // TTS can finish well ahead of paced RTP. The supported turn limit is 59 seconds.
        if (id === this.currentTurn) this.waitForPlayout(id, 70_000);
        break;
      case "playout_challenge":
        if (id === this.currentTurn && (message.render_attempt_id ?? null) === this.receiptRenderId) {
          this.playout.challenge(id, message.proof_id);
          if (message.committed_receipt === true && typeof message.proof_id === "string" && /^[a-f0-9]{32}$/.test(message.proof_id))
            this.committedReceiptProof = message.proof_id;
          this.waitForPlayout(id, 10_000);
        }
        break;
      case "receipt_replay_start": {
        const renderId = message.render_attempt_id;
        if (id !== this.currentTurn || this.held || this.receiptRenderId || typeof renderId !== "string" || !/^[a-f0-9]{32}$/.test(renderId)) return;
        this.receiptRenderId = renderId; this.committedReceiptProof = null;
        this.acknowledgementTurn = null; this.lastAgentSignalMs = null;
        this.playout.start(id, this.ctx.currentTime * 1000);
        if (this.receiverInterruption) this.detector.start(id);
        if (this.speaker) this.speaker.gain.value = 1;
        this.hooks.status("Replaying the recorded bank receipt");
        this.waitForPlayout(id, 70_000);
        this.send({type: "receipt_replay_ready", turn_id: id, render_attempt_id: renderId});
        break;
      }
      case "assistant_played":
        if (id !== this.currentTurn) return;
        this.clearHold();
        clearTimeout(this.playbackTimeout);
        this.playout.interrupt(id);
        if (typeof message.text === "string") this.hooks.turn({ role: "Agent", text: message.text });
        this.currentTurn = null; this.hooks.status("Listening");
        if (this.fixture && this.bargeTurn !== id) {
          const delay = this.scheduledAfterEnd === null ? 300 : Math.max(0, this.scheduledAfterEnd - this.ctx.currentTime * 1000);
          this.burst = setTimeout(() => this.fixtureBurst(), delay);
        }
        break;
      case "assistant_incomplete":
        if (this.currentTurn !== null && id !== this.currentTurn) return;
        this.clearHold();
        clearTimeout(this.playbackTimeout); clearTimeout(this.burst);
        this.scriptedInterruptionMs = null;
        this.playout.interrupt(id);
        if (this.speaker) this.speaker.gain.value = 0;
        this.currentTurn = null;
        this.hooks.turn({ role: "Interrupted", text: message.reason === "receipt_delivery_unverified"
          ? "The change was recorded. Delivery of the spoken receipt could not be verified."
          : message.reason === "playout_reference_unavailable"
            ? "Playback of the last reply could not be verified." : "Full read-back delivery was unconfirmed." });
        this.hooks.status("Listening");
        if (this.fixture) this.burst = setTimeout(() => this.fixtureBurst(), 300);
        break;
      case "interrupted":
        if (id !== this.currentTurn) return;
        const held = this.held;
        this.clearHold();
        clearTimeout(this.playbackTimeout);
        this.scriptedInterruptionMs = null;
        this.send({ type: "playout_check", turn_id: id, reason: "interrupted", ...(held?.metrics ?? this.playout.metrics()) });
        this.playout.interrupt(id);
        if (this.speaker) this.speaker.gain.value = 0;
        this.currentTurn = null;
        if (!held && this.callerOnsetMs !== null && this.lastAgentSignalMs !== null &&
            this.lastAgentSignalMs >= this.callerOnsetMs) {
          this.interruptionOnsetMs = this.callerOnsetMs;
          this.interruptionCutMs = 0;
        }
        this.hooks.turn({ role: "Interrupted", text: held?.abandoned
          ? "Audio paused before delivery was verified. Please repeat your request or ask for its current status."
          : "Read-back interrupted. Full delivery unconfirmed." });
        this.hooks.status("Listening"); break;
      case "fixture_done":
        clearTimeout(this.burst); this.dispose();
        this.hooks.done({ grade: message.grade as Outcome["grade"], db_diff: message.db_diff,
          tool_calls: (message.tool_calls as unknown[]) ?? [] }); break;
      case "stopped": {
        const error = endingError(message.reason, this.link(), this.stage);
        if (error && !this.stopping) { this.fail(error); break; }
        const ending = this.connectionChecked ? "Connection checked" : this.stopping && error ? "Stopped locally" : "Ended";
        this.dispose(); this.hooks.done(undefined, ending); break;
      }
      case "error": this.fail(endingError(message.reason, this.link(), this.stage) ?? "The local voice server reported a call error."); break;
    }
  }

  stop() {
    if (this.closed || this.stopping) return;
    this.clearHold();
    this.stopping = true; clearTimeout(this.burst); clearTimeout(this.timeout); clearTimeout(this.playbackTimeout); this.playout.interrupt();
    try { this.send({ type: "hangup" }); } catch { /* The local close below is still needed. */ }
    if (this.speaker) this.speaker.gain.value = 0;
    this.mic?.getTracks().forEach(t => t.stop());
    this.timeout = setTimeout(() => {
      this.dispose(); this.hooks.done(undefined, this.connectionChecked ? "Connection checked" : "Stopped locally");
    }, 1000);
  }
  dispose() {
    if (this.closed) return;
    this.clearHold();
    this.closed = true; clearTimeout(this.burst); clearTimeout(this.timeout); clearTimeout(this.playbackTimeout); clearInterval(this.ping);
    this.stopRecording();
    this.aborter.abort(); this.playout.interrupt();
    this.fixtureClock?.stop();
    this.mic?.getTracks().forEach(t => t.stop());
    this.remote.pause(); this.remote.srcObject = null;
    this.nodes.forEach(n => n.disconnect());
    this.channel.close(); this.peer.close(); void this.ctx.close();
  }
}
