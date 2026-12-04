// Opt-in experimental signal comparison. This module is never imported by the call page.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { ReceiverInterruption } from "../web/app/call/interruption.ts";

globalThis.sampleRate = 48000;
globalThis.AudioWorkletProcessor = class { port = {}; };
let Worklet;
globalThis.registerProcessor = (_name, processor) => { Worklet = processor; };
await import("../web/public/playout-observer.js");

function append(history, sample, count) {
  const prev = history.at(-1);
  if (!sample.signature || sample.clock_uncertain || Math.abs(sample.length_ms - 10) > .1 ||
      (prev && Math.abs(sample.end_ms - prev.end_ms - 10) > .1)) history.length = 0;
  if (sample.signature?.length === 40 && !sample.clock_uncertain && Math.abs(sample.length_ms - 10) <= .1) {
    history.push(sample);
    if (history.length > count) history.shift();
  }
}
function signal(frames) {
  const samples = new Float32Array(40 * frames.length);
  frames.forEach((f, i) => samples.set(f.signature, 40 * i));
  return samples;
}

// Same 70 ms normalized AC correlation and 0–200 ms lag domain as the release.
function echoes(near, far) {
  const x = signal(near.slice(-7)), y = signal(far);
  const end = y.length + Math.round((near.at(-1).end_ms - far.at(-1).end_ms) * 4);
  let sx = 0, xx = 0;
  for (const v of x) { sx += v; xx += v * v; }
  const n = x.length, px = xx - sx * sx / n;
  for (let at = Math.max(0, end - n - 800); at <= Math.min(end - n, y.length - n); at++) {
    let sy = 0, yy = 0, xy = 0;
    for (let i = 0; i < n; i++) {
      const v = y[at + i];
      sy += v; yy += v * v; xy += x[i] * v;
    }
    const power = px * (yy - sy * sy / n);
    if (power > 0 && Math.abs(xy - sx * sy / n) >= .62 * Math.sqrt(power)) return true;
  }
  return false;
}

function observe(nearBytes, farBytes, scores, length, variants) {
  const release = new ReceiverInterruption();
  const input = new Worklet({ processorOptions: { duplex: true } });
  const output = new Worklet({ processorOptions: { duplex: true } });
  const near = [], far = [];
  let floor = .004, original = null, pure = null, hybrid = null;
  release.start(1);
  output.port.postMessage = w => { release.output(w); append(far, w, 34); };
  input.port.postMessage = w => {
    const originalDecision = release.input(w);
    if (originalDecision) original = originalDecision;
    append(near, w, 12);
    const level = Math.min(.055, w.rms);
    floor += (level - floor) * (level < floor ? .16 : .005);
    if ((pure && hybrid) || near.length < 12 || far.length < 12 ||
        Math.abs(w.end_ms - far.at(-1).end_ms) > 40) return;
    // Only consume a probability after all 512 input samples for its frame were observed.
    const index = Math.floor(w.end_ms / 32) - 1;
    if (index < 1) return;
    const prev = scores[index - 1], now = scores[index];
    const pureReady = variants.includes("posterior") && !pure && Math.min(prev, now) >= .70;
    const independent = Math.min(prev, now) >= .80;
    const corroborated = original && w.end_ms >= original.detected_clock_ms &&
      w.end_ms - original.detected_clock_ms <= 120 && now >= .5;
    const hybridReady = variants.includes("agreement") && !hybrid && (independent || corroborated);
    if (!pureReady && !hybridReady) return;
    const threshold = Math.max(.012, 2.8 * floor);
    const active = near.filter(f => f.rms >= threshold);
    if (w.rms < threshold || active.length < 6) return;
    const shared = active.some(a => far.reduce((ms, b) => ms + (b.rms < .004 ? 0 : Math.max(0,
      Math.min(a.end_ms, b.end_ms) - Math.max(a.end_ms - a.length_ms, b.end_ms - b.length_ms))), 0) >= 9.99);
    if (!shared || echoes(near, far)) return;
    const row = { detected_clock_ms: Math.round(w.end_ms), sustained_ms: active.length * 10,
      current_probability: now, previous_probability: prev };
    if (pureReady) pure = { ...row, basis: "two_070_frames" };
    if (hybridReady) hybrid = { ...row, basis: corroborated ? "signal_and_050" : "two_080_frames" };
  };
  const nx = new Float32Array(128), fx = new Float32Array(128), no = new Float32Array(128), fo = new Float32Array(128);
  for (let f = 0; f < length; f += 128) {
    globalThis.currentFrame = f;
    for (let i = 0; i < 128; i++) {
      const p = 2 * (f + i);
      nx[i] = p + 1 < nearBytes.length ? nearBytes.readInt16LE(p) / 32768 : 0;
      fx[i] = p + 1 < farBytes.length ? farBytes.readInt16LE(p) / 32768 : 0;
    }
    output.process([[fx]], [[fo]]); input.process([[nx]], [[no]]);
  }
  return { release: original, posterior: pure, agreement: hybrid };
}

const root = process.argv[2], far = readFileSync(join(root, "far.pcm"));
for await (const line of createInterface({ input: process.stdin })) {
  const { trial, samples, variants } = JSON.parse(line);
  const bytes = readFileSync(join(root, "scores.f32"));
  const scores = Array.from({ length: bytes.length / 4 }, (_, i) => bytes.readFloatLE(i * 4));
  const result = observe(readFileSync(join(root, "near.pcm")), far, scores, samples, variants);
  process.stdout.write(JSON.stringify({ trial, ...result }) + "\n");
}
