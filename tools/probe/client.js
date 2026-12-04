const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const expectedDownlinkHz = 880;
const intervals = 3;

function loopbackSdp(sdp) {
  const lines = sdp.split("\r\n");
  const candidates = lines.filter((line) => line.startsWith("a=candidate:"));
  const loopback = candidates.filter((line) => {
    const fields = line.split(/\s+/);
    return fields[2]?.toLowerCase() === "udp" && fields[4] === "127.0.0.1" &&
      fields[6] === "typ" && fields[7] === "host";
  });
  if (loopback.length === 0) {
    const kinds = candidates.map((line) => {
      const fields = line.split(/\s+/);
      const address = fields[4];
      const category = address.endsWith(".local") ? "mDNS" : address.includes(":") ? "IPv6" : "IPv4";
      return `${fields[2]} ${fields[7]} ${category}`;
    });
    throw new Error(`No IPv4 loopback ICE candidate was gathered (${kinds.join(", ") || "none"})`);
  }
  return lines.filter((line) => !line.startsWith("a=candidate:") || loopback.includes(line))
    .join("\r\n");
}

async function until(test, description, timeoutMs = 8000) {
  const end = performance.now() + timeoutMs;
  while (!test()) {
    if (performance.now() >= end) throw new Error(`Timed out waiting for ${description}`);
    await delay(25);
  }
}

async function readRtp(peer) {
  const stats = await peer.getStats();
  const flow = {};
  for (const entry of stats.values()) {
    if (entry.kind === "audio" && entry.type === "outbound-rtp") flow.out = entry;
    if (entry.kind === "audio" && entry.type === "inbound-rtp") flow.in = entry;
  }
  if (!flow.in || !flow.out) throw new Error("Browser has no audio RTP in both directions");
  const transport = stats.get(flow.in.transportId);
  const pair = stats.get(transport?.selectedCandidatePairId);
  const local = stats.get(pair?.localCandidateId);
  const remote = stats.get(pair?.remoteCandidateId);
  return {
    connectionState: peer.connectionState,
    dtlsState: transport?.dtlsState,
    candidatePair: {
      state: pair?.state,
      localAddress: local?.address,
      remoteAddress: remote?.address,
      localType: local?.candidateType,
      remoteType: remote?.candidateType,
      protocol: local?.protocol,
    },
    up: {
      packets: flow.out.packetsSent,
      bytes: flow.out.bytesSent,
      codec: stats.get(flow.out.codecId)?.mimeType,
    },
    down: {
      packets: flow.in.packetsReceived,
      bytes: flow.in.bytesReceived,
      lost: flow.in.packetsLost,
      codec: stats.get(flow.in.codecId)?.mimeType,
    },
  };
}

function measure(analyser, timeData, frequencyData, sampleRate) {
  analyser.getFloatTimeDomainData(timeData);
  analyser.getFloatFrequencyData(frequencyData);
  const meanSquare = timeData.reduce((sum, sample) => sum + sample * sample, 0) / timeData.length;
  let peakBin = 1;
  for (let i = 2; i < frequencyData.length; i++) {
    if (frequencyData[i] > frequencyData[peakBin]) peakBin = i;
  }
  return {
    rms: Math.sqrt(meanSquare),
    peakHz: peakBin * sampleRate / analyser.fftSize,
  };
}

async function readServer() {
  const response = await fetch("/sample", {cache: "no-store"});
  if (!response.ok) throw new Error(`Server PCM sample failed with HTTP ${response.status}`);
  return response.json();
}

async function runProbe(secondsPerInterval) {
  const context = new AudioContext({sampleRate: 48000});
  const peer = new RTCPeerConnection({iceServers: [], bundlePolicy: "max-bundle"});
  const playback = document.createElement("audio");
  playback.autoplay = true;
  document.body.append(playback);
  try {
    await context.resume();
    const oscillator = context.createOscillator();
    oscillator.frequency.value = 440;
    const gain = context.createGain();
    gain.gain.value = 0.2;
    const uplink = context.createMediaStreamDestination();
    oscillator.connect(gain).connect(uplink);
    oscillator.start();
    peer.addTrack(uplink.stream.getAudioTracks()[0], uplink.stream);

    const analyser = context.createAnalyser();
    analyser.fftSize = 4096;
    analyser.smoothingTimeConstant = 0;
    const mutingGain = context.createGain();
    mutingGain.gain.value = 0;
    analyser.connect(mutingGain).connect(context.destination);
    peer.addEventListener("track", ({track}) => {
      const remote = new MediaStream([track]);
      playback.srcObject = remote;
      context.createMediaStreamSource(remote).connect(analyser);
    });
    const timeData = new Float32Array(analyser.fftSize);
    const frequencyData = new Float32Array(analyser.frequencyBinCount);
    const sample = () => measure(analyser, timeData, frequencyData, context.sampleRate);

    await peer.setLocalDescription(await peer.createOffer());
    await until(() => peer.iceGatheringState === "complete", "ICE gathering");
    const response = await fetch("/offer", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({type: "offer", sdp: loopbackSdp(peer.localDescription.sdp)}),
    });
    if (!response.ok) throw new Error(`SDP offer failed with HTTP ${response.status}: ${await response.text()}`);
    const answer = await response.json();
    await peer.setRemoteDescription({type: answer.type, sdp: loopbackSdp(answer.sdp)});
    await until(() => peer.connectionState === "connected", "peer connection");
    try {
      await until(() => {
        const tone = sample();
        return tone.rms >= 0.01 && Math.abs(tone.peakHz - expectedDownlinkHz) <= 25;
      }, "decoded downlink tone");
    } catch (error) {
      return {error: error.message, contextState: context.state, browserPcm: sample(),
        browserRtp: await readRtp(peer).catch((error) => ({error: error.message})),
        serverPcm: await readServer()};
    }
    await delay(250);

    const started = performance.now();
    const initialRtp = await readRtp(peer);
    await readServer();
    const windows = [];
    for (let i = 0; i < intervals; i++) {
      const observations = [];
      const intervalEnd = performance.now() + secondsPerInterval * 1000;
      while (performance.now() < intervalEnd) {
        observations.push(sample());
        await delay(200);
      }
      windows.push({
        seconds: (performance.now() - started) / 1000,
        browserRtp: await readRtp(peer),
        browserPcm: {
          observations: observations.length,
          toneObservations: observations.filter(({rms, peakHz}) =>
            rms >= 0.01 && Math.abs(peakHz - expectedDownlinkHz) <= 25).length,
          minRms: Math.min(...observations.map(({rms}) => rms)),
          minPeakHz: Math.min(...observations.map(({peakHz}) => peakHz)),
          maxPeakHz: Math.max(...observations.map(({peakHz}) => peakHz)),
        },
        serverPcm: await readServer(),
      });
    }
    return {initialRtp, windows};
  } catch (error) {
    return {error: error.message, connectionState: peer.connectionState,
      iceGatheringState: peer.iceGatheringState, iceConnectionState: peer.iceConnectionState};
  } finally {
    playback.remove();
    peer.close();
    await context.close();
  }
}

document.querySelector("button").addEventListener("click", (event) => {
  event.currentTarget.disabled = true;
  const seconds = Number(new URLSearchParams(location.search).get("seconds")) || 10;
  window.probeResult = runProbe(seconds);
});
