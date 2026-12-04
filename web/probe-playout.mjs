// Offline replay of the call page's render worklet and ACK state machine.
// stdin is the saved WAV's mono PCM resampled to a 48 kHz render clock.
import fs from "node:fs";
import { Playout, signalRms } from "./app/call/playout.ts";

const bytes = fs.readFileSync(0);
const rate = 48000, quantum = 128, outputLagMs = 20;
const sourceSamples = Number(process.argv[2]);
const sourceRate = Number(process.argv[3]);
const sourceSignal = JSON.parse(process.argv[4]);
const lengthMs = 1000 * sourceSamples / sourceRate;
const sourceSpanMs = sourceSignal ? 1000 * (sourceSignal.last_sample - sourceSignal.first_sample) / sourceRate : 0;
const sourceTailMs = sourceSignal ? 1000 * (sourceSamples - sourceSignal.last_sample) / sourceRate : 0;
const sourceActiveMs = sourceSignal ? 1000 * sourceSignal.active_samples / sourceRate : 0;
const tolerance = Math.min(40, .12 * sourceSpanMs);
if (!Number.isFinite(lengthMs) || lengthMs < 0 ||
    Math.abs(bytes.length / 2 - rate * lengthMs / 1000) > 1) throw Error("Invalid PCM duration");
const playout = new Playout();
playout.start(1, 0);
let first = null, last = null, ack = null, ackAt = null;
globalThis.sampleRate = rate;
globalThis.AudioWorkletProcessor = class {
  port = { postMessage(frame) {
    if (frame.rms >= signalRms) {
      first ??= Math.max(0, frame.end_ms - frame.length_ms);
      last = frame.end_ms;
    }
    const result = playout.observe(frame, frame.end_ms - outputLagMs);
    // This historical calibration compares receiver observations with provider PCM in the
    // offline harness. Real browser calls compare against Opus on the server.
    if (result && sourceSignal && Math.abs(result.observed_signal_span_ms - sourceSpanMs) <= tolerance + 1 &&
        result.active_audio_ms >= sourceActiveMs - Math.min(180, .12 * sourceActiveMs) - 1 &&
        result.observed_tail_ms >= Math.max(100, sourceTailMs) - 1 &&
        result.observed_audio_ms >= sourceSpanMs + sourceTailMs - 1) {
      ack = result;
      ackAt = frame.end_ms;
    }
  } };
};
let observer;
globalThis.registerProcessor = (_name, Worklet) => { observer = new Worklet(); };
await import("./public/playout-observer.js");
// Issue a turn challenge at source end, then let the worklet measure the tail.
for (let pos = 0; pos < bytes.length / 2 + rate * (10 + lengthMs / 1000); pos += quantum) {
  globalThis.currentFrame = pos;
  if (pos < bytes.length / 2 + quantum && pos + quantum >= bytes.length / 2)
    playout.challenge(1, "01".repeat(16));
  const samples = new Float32Array(quantum);
  for (let i = 0; i < quantum && (pos + i) * 2 < bytes.length; i++)
    samples[i] = bytes.readInt16LE((pos + i) * 2) / 32768;
  observer.process([[samples]], [[new Float32Array(quantum)]]);
  if (ack) break;
}
console.log(JSON.stringify({ method: "offline_browser_worklet_and_playout", render_rate: rate,
  quantum_samples: quantum, simulated_output_lag_ms: outputLagMs, rms_threshold: signalRms,
  declared_ms: lengthMs, source_signal: sourceSignal, source_signal_span_ms: sourceSpanMs,
  tolerance_ms: tolerance,
  leading_silence_ms: first, trailing_silence_ms: last === null ? null : Math.max(0, lengthMs - last),
  signal_span_ms: last === null ? 0 : last - first, ack_render_ms: ackAt, ack }));
