// Browser diagnostic. Only replace the microphone with a PCM WAV source.
// For cut/no-render, insert attenuation on the decoded remote input to the normal render chain.
(() => {
  const evidence = window.callerEvidence = { inputs: [], events: [], outboundAcks: [], turns: {}, renderFaultApplied: false,
    remoteWindows: 0, activeRemoteWindows: 0, firstActiveMs: null, lastActiveMs: null };
  let context, capture, settings, cutGain, turn;
  const buffers = new Map();
  const challenges = new Map();
  window.setupSyntheticCaller = s => { settings = s; };
  navigator.mediaDevices.getUserMedia = async constraints => {
    if (!settings || !constraints.audio || constraints.video) throw Error("Expected synthetic audio only");
    context = new AudioContext();
    await context.resume();
    capture = context.createMediaStreamDestination();
    // A connected silent PCM source keeps the synthetic microphone clock running between utterances.
    const silence = context.createBufferSource();
    silence.buffer = context.createBuffer(1, context.sampleRate, context.sampleRate);
    silence.loop = true;
    silence.connect(capture);
    silence.start();
    for (const [key, encoded] of Object.entries(settings.wavs)) {
      const bytes = Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
      buffers.set(key, await context.decodeAudioData(bytes.buffer));
    }
    return capture.stream;
  };
  window.speakSynthetic = key => {
    const source = context.createBufferSource();
    source.buffer = buffers.get(key);
    source.connect(capture);
    source.onended = () => source.disconnect();
    source.start();
    evidence.inputs.push(key);
  };
  const makeSource = AudioContext.prototype.createMediaStreamSource;
  AudioContext.prototype.createMediaStreamSource = function(stream) {
    const source = makeSource.call(this, stream);
    if (stream.getAudioTracks()[0]?.id === capture?.stream.getAudioTracks()[0]?.id) return source;
    if (settings?.mode !== "no-render" && settings?.mode !== "cut") return source;
    cutGain = this.createGain();
    if (settings.mode === "no-render") { cutGain.gain.value = 0; evidence.renderFaultApplied = true; }
    source.connect(cutGain);
    return cutGain;
  };
  const originalSend = RTCDataChannel.prototype.send;
  RTCDataChannel.prototype.send = function(data) {
    if (typeof data === "string" && data.startsWith("{")) {
      const msg = JSON.parse(data);
      if (msg.type === "playout_ack") {
        const { proof_id, ...observation } = msg;
        evidence.outboundAcks.push({ ...observation, matchingProof: typeof proof_id === "string" &&
          proof_id === challenges.get(msg.turn_id), at: performance.now() });
      }
    }
    return originalSend.call(this, data);
  };
  const makeChannel = RTCPeerConnection.prototype.createDataChannel;
  RTCPeerConnection.prototype.createDataChannel = function(...args) {
    const channel = makeChannel.apply(this, args);
    channel.addEventListener("message", e => {
      if (typeof e.data !== "string" || !e.data.startsWith("{")) return;
      const msg = JSON.parse(e.data);
      evidence.events.push({ type: msg.type, turn_id: msg.turn_id, fields: Object.keys(msg).sort(), at: performance.now() });
      if (msg.type === "playout_challenge" || msg.type === "assistant_render_reference")
        challenges.set(msg.turn_id, msg.proof_id);
      if (msg.type === "assistant_start") turn = msg.turn_id;
      if (msg.type === "assistant_played" || msg.type === "interrupted") turn = null;
    });
    return channel;
  };
  const Observer = window.AudioWorkletNode;
  let count = 0;
  window.AudioWorkletNode = class extends Observer {
    constructor(...args) {
      super(...args);
      if (args[1] !== "playout-observer" || ++count !== 2) return;
      this.port.addEventListener("message", ({data}) => {
        if (turn == null) return;
        const stats = evidence.turns[turn] ??= {windows: 0, active: 0, first: null, last: null,
          firstOutputClock: null, lastOutputClock: null, lastFrame: null};
        stats.windows++;
        const output = args[0].getOutputTimestamp?.().contextTime;
        stats.firstOutputClock ??= output;
        stats.lastOutputClock = output;
        stats.lastFrame = data.end_ms;
        if (data.rms >= .004) {
          stats.active++;
          stats.first ??= data.end_ms - data.length_ms;
          stats.last = data.end_ms;
        }
        if (turn !== 1) return;
        evidence.remoteWindows++;
        if (data.rms < .004) return;
        evidence.activeRemoteWindows++;
        evidence.firstActiveMs ??= data.end_ms - data.length_ms;
        evidence.lastActiveMs = data.end_ms;
        if (settings.mode === "cut" && !evidence.renderFaultApplied &&
            data.end_ms - evidence.firstActiveMs > 600) {
          cutGain.gain.value = 0;
          evidence.renderFaultApplied = true;
        }
      });
      this.port.start();
    }
  };
})();
