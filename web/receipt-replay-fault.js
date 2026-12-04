// Offline test stimulus. Only the receiver's real Web Audio gain is changed; ACKs use the production observer.
(() => {
  let peer, gain, context;
  const notes = [];
  const originalChannel = RTCPeerConnection.prototype.createDataChannel;
  RTCPeerConnection.prototype.createDataChannel = function(...args) {
    peer = this;
    const dc = originalChannel.apply(this, args);
    dc.addEventListener('message', event => {
      if (typeof event.data !== 'string' || !event.data.startsWith('{') || !gain) return;
      const m = JSON.parse(event.data);
      if (m.turn_id !== 2 || !['assistant_start', 'receipt_replay_start'].includes(m.type)) return;
      const second = m.type === 'receipt_replay_start', now = context.currentTime;
      gain.gain.cancelScheduledValues(now);
      gain.gain.setValueAtTime(1, now);
      if ((!second && window.receiptControl !== 'healthy') || (second && window.receiptControl === 'double')) {
        gain.gain.setValueAtTime(0, now + 3);
        gain.gain.setValueAtTime(1, now + 6);
        notes.push({attempt: second ? 2 : 1, muted_from: now + 3, muted_until: now + 6});
      }
    });
    return dc;
  };
  const originalSource = AudioContext.prototype.createMediaStreamSource;
  AudioContext.prototype.createMediaStreamSource = function(stream) {
    const source = originalSource.call(this, stream);
    if (!peer?.getReceivers().some(receiver => receiver.track?.id === stream.getAudioTracks()[0]?.id)) return source;
    context = this; gain = this.createGain(); source.connect(gain);
    return gain;
  };
  window.receiptFaults = notes;
})();
