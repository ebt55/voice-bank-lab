// Diagnostic taps on decoded remote audio and the ordinary playout worklet.
// In cut modes a gain removes real samples before they reach the product observer.
(() => {
  const summary = () => ({ windows: 0, activeMs: 0, firstMs: null, lastMs: null, renderGaps: [] });
  const observation = window.replayObservation = { decoded: summary(), rendered: summary(), cutAtMs: null,
    playoutMessages: [] };
  const makeChannel = RTCPeerConnection.prototype.createDataChannel;
  RTCPeerConnection.prototype.createDataChannel = function(...args) {
    const channel = makeChannel.apply(this, args);
    channel.addEventListener("message", ({data}) => {
      if (typeof data !== "string" || !data.startsWith("{")) return;
      const message = JSON.parse(data);
      if (["assistant_end", "assistant_render_reference", "playout_challenge"].includes(message.type))
        observation.playoutMessages.push({type: message.type, turn_id: message.turn_id, fields: Object.keys(message).sort()});
    });
    return channel;
  };
  const Observer = AudioWorkletNode;
  const makeSource = AudioContext.prototype.createMediaStreamSource;
  let micId, count = 0;
  const nativeCapture = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = async options => {
    const stream = await nativeCapture(options);
    const track = stream.getAudioTracks()[0];
    micId = track.id;
    window.replayMicState = () => track.readyState;
    return stream;
  };
  function tap(node, stats, onActive) {
    let prevEnd = null, prevRms = 0;
    node.port.addEventListener("message", ({data}) => {
      stats.windows++;
      const start = data.end_ms - data.length_ms;
      if (prevEnd !== null && start - prevEnd > .5 && stats.renderGaps.length < 100)
        stats.renderGaps.push({afterMs: prevEnd, durationMs: start - prevEnd,
          previousActive: prevRms >= .004, nextActive: data.rms >= .004});
      prevEnd = data.end_ms;
      prevRms = data.rms;
      if (data.rms < .004) return;
      stats.firstMs ??= data.end_ms - data.length_ms;
      stats.lastMs = data.end_ms;
      stats.activeMs += data.length_ms;
      onActive?.(data.end_ms - stats.firstMs);
    });
    node.port.start();
  }
  window.AudioWorkletNode = class extends Observer {
    constructor(...args) {
      super(...args);
      if (args[1] === "playout-observer" && ++count === 2) tap(this, observation.rendered);
    }
  };
  AudioContext.prototype.createMediaStreamSource = function(stream) {
    const source = makeSource.call(this, stream);
    if (stream.getAudioTracks()[0].id === micId) return source;
    const probe = new Observer(this, "playout-observer");
    const muted = this.createGain();
    muted.gain.value = 0;
    source.connect(probe).connect(muted).connect(this.destination);
    const cutoff = window.confirmationCutMs;
    const gain = this.createGain();
    source.connect(gain);
    tap(probe, observation.decoded, elapsedMs => {
      if (cutoff != null && elapsedMs >= cutoff && observation.cutAtMs === null) {
        gain.gain.value = 0;
        observation.cutAtMs = elapsedMs;
      }
    });
    return gain;
  };
})();
