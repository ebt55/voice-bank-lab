// Replace the caller microphone with prerecorded synthetic speech. All other call
// audio and data-channel behavior belongs to the normal production browser client.
(() => {
  const nativeWorklet = AudioWorkletNode;
  const buffers = new Map(), blocks = [];
  const observations = {inputs: [], events: [], render_onsets: [], rtp: [], rtp_samples: [], capture_clock_steps: []};
  let ctx, inputMonitor, merger, recorder, mic, peer, currentTurn, firstFrame, lastFrame;
  let observedFrames = 0;
  let resolveComplete, armed, clip, receiverGain;
  const frame = () => Math.round(ctx.currentTime * ctx.sampleRate);
  const now = () => ({frame: frame(), performance_ms: performance.now()});
  const finished = new Promise(resolve => { resolveComplete = resolve; });
  let statsTimer, pendingStats;

  async function readStats(connection, reason) {
    const stamp = {reason, peer_state: connection.connectionState, frame: ctx ? frame() : null, performance_ms: performance.now()};
    const streams = [];
    try {
      const stats = await connection.getStats();
      for (const s of stats.values()) {
        if (s.type !== "inbound-rtp" && s.type !== "outbound-rtp") continue;
        const codec = stats.get(s.codecId);
        streams.push({type: s.type, codec: codec?.mimeType, clock_rate: codec?.clockRate,
          packets: s.packetsReceived ?? s.packetsSent, bytes: s.bytesReceived ?? s.bytesSent,
          packets_lost: s.packetsLost ?? null, concealed_samples: s.concealedSamples ?? null,
          samples_removed_for_acceleration: s.removedSamplesForAcceleration ?? null,
          samples_inserted_for_deceleration: s.insertedSamplesForDeceleration ?? null,
          jitter_buffer_delay_seconds: s.jitterBufferDelay ?? null, jitter_buffer_emitted_count: s.jitterBufferEmittedCount ?? null});
      }
      observations.rtp_samples.push({...stamp, streams});
    } catch {
      observations.rtp_samples.push({...stamp, streams, outcome: "stats_unavailable"});
    }
    return streams;
  }

  function observeStats(connection, reason) {
    if (!pendingStats) pendingStats = readStats(connection, reason).finally(() => { pendingStats = null; });
  }

  function speak(sourceId, at, trigger) {
    const {entry, buffer} = buffers.get(sourceId);
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(mic);
    source.onended = () => source.disconnect();
    const start = Math.round(Math.max(at, ctx.currentTime + .03) * ctx.sampleRate);
    source.start(start / ctx.sampleRate);
    observations.inputs.push({...entry, trigger, scheduled_at_frame: frame(),
      start_frame: start, end_frame: start + buffer.length});
  }

  window.AudioWorkletNode = class extends nativeWorklet {
    constructor(...args) {
      super(...args);
      if (args[1] !== "playout-observer") return;
      if (!inputMonitor) { inputMonitor = this; ctx = args[0]; return; }
      // This is the node whose ordinary rendered samples feed the destination.
      this.connect(merger, 0, 1);
      this.port.addEventListener("message", ({data}) => {
        if (currentTurn == null || data.rms < .004) return;
        if (observations.render_onsets.some(e => e.turn_id === currentTurn)) return;
        const first = Math.round((data.end_ms - data.length_ms) * ctx.sampleRate / 1000);
        observations.render_onsets.push({turn_id: currentTurn, frame: first});
        if (clip?.turn === currentTurn) {
          const start = first / ctx.sampleRate + clip.offsetMs / 1000;
          receiverGain.gain.setValueAtTime(0, start);
          observations.fault = {kind: "receiver_muted_tail", turn_id: currentTurn,
            start_frame: Math.round(start * ctx.sampleRate), offset_ms: clip.offsetMs};
        }
        if (armed?.turn === currentTurn) {
          speak(armed.source, first / ctx.sampleRate + armed.offsetMs / 1000,
            {kind: "render_onset", turn_id: currentTurn, offset_ms: armed.offsetMs});
          armed = null;
        }
      });
      this.port.start();
    }
  };

  const makeSource = AudioContext.prototype.createMediaStreamSource;
  AudioContext.prototype.createMediaStreamSource = function(stream) {
    const source = makeSource.call(this, stream);
    if (!clip || stream.getAudioTracks()[0].id === mic?.stream.getAudioTracks()[0].id) return source;
    receiverGain = this.createGain();
    source.connect(receiverGain);
    return receiverGain;
  };

  const createChannel = RTCPeerConnection.prototype.createDataChannel;
  RTCPeerConnection.prototype.createDataChannel = function(...args) {
    peer = this;
    const connection = this;
    connection.addEventListener("connectionstatechange", () => {
      if (connection.connectionState === "connected" && !statsTimer) {
        observeStats(connection, "connected");
        statsTimer = setInterval(() => observeStats(connection, "interval"), 2000);
      } else if (["closed", "failed"].includes(connection.connectionState)) {
        clearInterval(statsTimer);
        statsTimer = null;
      }
    });
    const channel = createChannel.apply(this, args);
    channel.addEventListener("message", ({data}) => {
      if (typeof data !== "string" || !data.startsWith("{") || !ctx) return;
      const msg = JSON.parse(data);
      const event = {type: msg.type, turn_id: msg.turn_id ?? null, ...now()};
      if (["receipt_replay_start", "playout_challenge", "assistant_played"].includes(msg.type)) {
        if (typeof msg.render_attempt_id === "string") event.render_attempt_id = msg.render_attempt_id;
        if (Number.isInteger(msg.delivery_attempt)) event.delivery_attempt = msg.delivery_attempt;
        if (msg.type === "receipt_replay_start" && typeof msg.proposal_id === "string") event.proposal_id = msg.proposal_id;
      }
      observations.events.push(event);
      if (msg.type === "playout_challenge") observeStats(connection, "playout_challenge");
      if (msg.type === "assistant_start") {
        currentTurn = msg.turn_id;
        if (receiverGain && currentTurn !== clip.turn) receiverGain.gain.setValueAtTime(1, ctx.currentTime);
      }
      if (["interrupted", "assistant_incomplete", "assistant_played"].includes(msg.type)) currentTurn = null;
    });
    return channel;
  };

  let sources, captureScript;
  navigator.mediaDevices.getUserMedia = async options => {
    if (!options.audio || options.video || !ctx || !sources) throw Error("Synthetic audio configuration missing");
    const url = URL.createObjectURL(new Blob([captureScript], {type: "text/javascript"}));
    try {
      await ctx.audioWorklet.addModule(url);
    } catch (e) {
      observations.capture_error = String(e);
      throw e;
    } finally {
      URL.revokeObjectURL(url);
    }
    mic = ctx.createMediaStreamDestination();
    const silence = ctx.createConstantSource();
    silence.offset.value = 0;
    silence.connect(mic);
    silence.start();
    for (const {wav, ...entry} of sources) {
      const bytes = Uint8Array.from(atob(wav), c => c.charCodeAt(0));
      buffers.set(entry.source_id, {entry, buffer: await ctx.decodeAudioData(bytes.buffer)});
    }
    merger = ctx.createChannelMerger(2);
    recorder = new nativeWorklet(ctx, "receipt-stereo-capture", {
      channelCount: 2, channelCountMode: "explicit", channelInterpretation: "discrete", outputChannelCount: [1]
    });
    inputMonitor.connect(merger, 0, 0);
    merger.connect(recorder).connect(ctx.destination);
    recorder.port.onmessage = ({data}) => {
      if (data.complete) { resolveComplete(); return; }
      firstFrame ??= data.frame;
      if (lastFrame !== undefined && lastFrame !== data.frame)
        observations.capture_clock_steps.push({observed_frame: observedFrames, expected_frame: lastFrame,
          reported_frame: data.frame});
      lastFrame = data.frame + data.pcm.length / 2;
      observedFrames += data.pcm.length / 2;
      blocks.push(data.pcm);
    };
    return mic.stream;
  };

  window.receiptJourney = {
    state() { return {...observations, capture_started: !!recorder, context_state: ctx?.state}; },
    armInterruption(sourceId, turn, offsetMs) {
      if (armed || !buffers.has(sourceId) || !Number.isInteger(turn) || turn < 1 || !Number.isFinite(offsetMs) || offsetMs < 0)
        return false;
      const onset = observations.render_onsets.find(row => row.turn_id === turn);
      if (onset) {
        const at = onset.frame / ctx.sampleRate + offsetMs / 1000;
        if (currentTurn !== turn || at < ctx.currentTime + .03) return false;
        speak(sourceId, at, {kind: "render_onset", turn_id: turn, offset_ms: offsetMs});
      } else {
        if (observations.events.some(row => row.turn_id === turn && ["assistant_played", "interrupted", "assistant_incomplete"].includes(row.type)))
          return false;
        armed = {source: sourceId, turn, offsetMs};
      }
      return true;
    },
    configure(entries, interruption, fault, worklet) {
      sources = entries; armed = interruption; clip = fault; captureScript = worklet;
    },
    speak(source, reason) { speak(source, ctx.currentTime, {kind: reason}); },
    async finish() {
      clearInterval(statsTimer);
      statsTimer = null;
      if (ctx.state !== "closed") {
        recorder.port.postMessage("finish");
        await finished;
      }
      await pendingStats;
      observations.rtp = await readStats(peer, "finish");
      return {...observations, sample_rate: ctx.sampleRate, first_frame: firstFrame, end_frame: lastFrame,
        blocks: blocks.length, channels: ["caller browser input", "remote after production render gain"]};
    },
    readBlocks(start, count) {
      let joined = "";
      for (const block of blocks.slice(start, start + count)) {
        joined += String.fromCharCode(...new Uint8Array(block.buffer, block.byteOffset, block.byteLength));
      }
      return btoa(joined);
    }
  };
})();
