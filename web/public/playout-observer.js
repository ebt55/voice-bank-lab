/* Measure the actual buffer this worklet writes to its output on each render quantum. */
class PlayoutObserver extends AudioWorkletProcessor {
  constructor(options = {}) {
    super();
    this.frames = 0;
    this.squares = 0;
    this.lastEnd = 0;
    this.lastStart = null;
    this.repeatedBuffers = [];
    this.clockUncertain = false;
    this.confirmedRepeats = 0;
    this.windowSamples = Math.round(sampleRate / 100);
    // In the duplex call, a 4 kHz local signature lets the microphone monitor
    // distinguish voiced input and a delayed copy of the speaker signal.
    this.signature = options.processorOptions?.duplex === true ? new Float32Array(40) : null;
    this.port.onmessage = ({data}) => {
      if (data?.type === "enable_duplex" && !this.signature) this.signature = new Float32Array(40);
    };
  }
  report(endSample) {
    const data = { end_ms: 1000 * endSample / sampleRate,
      length_ms: 1000 * this.frames / sampleRate, rms: Math.sqrt(this.squares / this.frames),
      clock_uncertain: this.clockUncertain, confirmed_clock_repeats: this.confirmedRepeats };
    if (this.signature) {
      if (this.frames === this.windowSamples) data.signature = this.signature.slice();
      this.signature.fill(0);
    }
    this.port.postMessage(data);
    this.frames = 0;
    this.squares = 0;
    this.clockUncertain = false;
    this.confirmedRepeats = 0;
  }
  measure(samples, start) {
    this.lastEnd = start + samples.length;
    for (let i = 0; i < samples.length; i++) {
      this.squares += samples[i] * samples[i];
      if (this.signature) this.signature[Math.floor(this.frames * 40 / this.windowSamples)] += samples[i];
      if (++this.frames === this.windowSamples) this.report(start + i + 1);
    }
  }
  process(inputs, outputs) {
    const input = inputs[0] || [];
    const output = outputs[0] || [];
    const samples = output[0];
    if (!samples?.length) {
      this.clockUncertain = true;
      this.repeatedBuffers = null;
      return true;
    }
    // During digital silence a connected Chromium input may have no active channels.
    // Its rendered output is still a buffer of observed zeros.
    for (let ch = 0; ch < output.length; ch++) {
      if (input[ch]) output[ch].set(input[ch]);
      else output[ch].fill(0);
    }
    if (currentFrame < this.lastEnd) {
      // Retain at most one 10 ms measurement window, or one native quantum if it
      // is longer. Only an exact clock advance establishes each buffer's position.
      if (this.repeatedBuffers && currentFrame === this.lastStart && currentFrame + samples.length === this.lastEnd
          && (this.repeatedBuffers.length + 1) * samples.length <= Math.max(this.windowSamples, samples.length)) {
        this.repeatedBuffers.push(samples.slice());
      } else {
        this.clockUncertain = true;
        this.repeatedBuffers = null;
      }
      return true;
    }
    if (this.repeatedBuffers?.length) {
      const pendingSamples = this.repeatedBuffers.length * (this.lastEnd - this.lastStart);
      if (currentFrame === this.lastEnd + pendingSamples) {
        for (const measured of this.repeatedBuffers) {
          this.confirmedRepeats++;
          this.measure(measured, this.lastEnd);
        }
      } else this.clockUncertain = true;
      this.repeatedBuffers.length = 0;
    } else if (this.repeatedBuffers === null) {
      this.repeatedBuffers = [];
    }
    if (currentFrame !== this.lastEnd && this.frames) this.report(this.lastEnd);
    this.lastStart = currentFrame;
    this.measure(samples, currentFrame);
    return true;
  }
}
registerProcessor("playout-observer", PlayoutObserver);
