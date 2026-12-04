// Silent side tap. Both inputs share the production call AudioContext and sample clock.
class ReceiptStereoCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.block = new Int16Array(4096 * 2);
    this.used = 0;
    this.done = false;
    this.port.onmessage = () => {
      this.done = true;
      this.flush();
      this.port.postMessage({complete: true});
    };
  }
  flush() {
    if (!this.used) return;
    const pcm = this.block.slice(0, this.used * 2);
    this.port.postMessage({frame: this.first, pcm}, [pcm.buffer]);
    this.used = 0;
  }
  process(inputs, outputs) {
    if (this.done) return false;
    const size = outputs[0][0].length;
    if (this.next !== undefined && currentFrame !== this.next) this.flush();
    this.next = currentFrame + size;
    const [caller, rendered] = inputs[0];
    for (let i = 0; i < size; i++) {
      if (!this.used) this.first = currentFrame + i;
      const offset = this.used++ * 2;
      this.block[offset] = Math.max(-32768, Math.min(32767, Math.round((caller?.[i] || 0) * 32768)));
      this.block[offset + 1] = Math.max(-32768, Math.min(32767, Math.round((rendered?.[i] || 0) * 32768)));
      if (this.used * 2 === this.block.length) this.flush();
    }
    return true;
  }
}
registerProcessor("receipt-stereo-capture", ReceiptStereoCapture);
