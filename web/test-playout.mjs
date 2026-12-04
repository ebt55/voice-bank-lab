import test from "node:test";
import assert from "node:assert/strict";
import { Playout } from "./app/call/playout.ts";

const token = "ab".repeat(16);

function windows(playout, start, end, rms, output = ms => ms - 20) {
  const reports = [];
  for (let ms = start; ms <= end; ms += 10) {
    const observed = playout.observe({ end_ms: ms, length_ms: 10, rms }, output(ms));
    if (observed) reports.push(observed);
  }
  return reports;
}

test("silence and a challenge have no observed speech", () => {
  const p = new Playout();
  p.start(1, 0);
  p.challenge(1, token);
  assert.deepEqual(windows(p, 10, 1000, 0), []);
  assert.equal(p.metrics().active_ms, 0);
});

test("the receiver bins its own signal from local onset", () => {
  const p = new Playout();
  p.start(1, 0);
  windows(p, 10, 120, 0);
  windows(p, 130, 260, .1);
  windows(p, 270, 380, 0);
  windows(p, 390, 550, .1);
  assert.deepEqual(windows(p, 560, 760, 0), []);
  p.challenge(1, token);
  const [report] = windows(p, 770, 900, 0);
  assert.equal(report.proof_id, token);
  assert.equal(report.first_signal_ms, 120);
  assert.equal(report.observed_signal_span_ms, 430);
  assert.equal(report.active_audio_ms, 310);
  assert.deepEqual(report.observed_activity_regions_ms, [100, 40, 40, 100, 30]);
  assert.equal(report.observed_audio_ms, report.observed_signal_span_ms + report.observed_tail_ms);
  p.interrupt(1);
  assert.deepEqual(windows(p, 910, 1800, 0), []);
});

test("only windows reached on the output clock count, including on interruption", () => {
  const p = new Playout();
  p.start(1, 0);
  p.challenge(1, token);
  windows(p, 10, 400, .1, ms => Math.min(ms, 250));
  assert.deepEqual(windows(p, 410, 1200, 0, () => 250), []);
  assert.equal(p.metrics().span_ms, 250);
  assert.equal(p.metrics().active_ms, 250);
  assert.deepEqual(p.metrics().observed_activity_regions_ms, [100, 100, 50]);
  p.interrupt(1);
  assert.deepEqual(windows(p, 1210, 1400, 0), []);
});

test("the ended turn cannot lend its challenge to a new turn", () => {
  const p = new Playout();
  p.start(1, 0);
  p.challenge(1, token);
  windows(p, 10, 150, .1);
  p.interrupt(1);
  p.start(2, 200);
  p.challenge(1, token);
  windows(p, 210, 500, .1);
  assert.deepEqual(windows(p, 510, 800, 0), []);
});

test("a missing window after onset prevents a complete observation", () => {
  const p = new Playout();
  p.start(1, 0);
  p.challenge(1, token);
  windows(p, 10, 200, .1);
  windows(p, 220, 400, .1);
  assert.deepEqual(windows(p, 410, 1200, 0), []);
  assert.equal(p.metrics().render_continuous, false);
});

test("a truly missing render quantum prevents positive evidence, including during silence", () => {
  for (const previousRms of [0, .1]) {
    const p = new Playout();
    p.start(1, 0);
    windows(p, 10, 100, .1);
    windows(p, 110, 200, previousRms);
    p.challenge(1, token);
    const reports = windows(p, 212.667, 552.667, 0);
    assert.deepEqual(p.metrics().observed_render_gaps_ms, [[200, 202.667]]);
    assert.deepEqual(reports, []);
  }
});

test("RTP arriving after a quiet interval updates the still-pending observation", () => {
  const p = new Playout();
  p.start(1, 0);
  windows(p, 10, 250, .1);
  p.challenge(1, token);
  const [prefix] = windows(p, 260, 420, 0);
  assert.equal(prefix.observed_signal_span_ms, 250);
  windows(p, 430, 750, .1);
  const [full] = windows(p, 760, 1000, 0);
  assert.equal(full.observed_signal_span_ms, 750);
  assert.equal(full.active_audio_ms, 580);
});

let Observer;
async function newObserver(frames) {
  if (!Observer) {
    globalThis.sampleRate = 48_000;
    globalThis.AudioWorkletProcessor = class { port = {}; };
    globalThis.registerProcessor = (_name, processor) => { Observer = processor; };
    await import("./public/playout-observer.js");
  }
  const observer = new Observer();
  observer.port.postMessage = frame => frames.push(frame);
  return observer;
}

test("a rendered silent buffer with no active input channel is still measured", async () => {
  const frames = [];
  const observer = await newObserver(frames);
  for (let i = 0; i < 15; i++) {
    globalThis.currentFrame = i * 128;
    const output = new Float32Array(128).fill(1);
    observer.process([[]], [[output]]);
    assert.ok(output.every(sample => sample === 0));
  }
  assert.deepEqual(frames.map(frame => [frame.end_ms, frame.rms]), [[10, 0], [20, 0], [30, 0], [40, 0]]);
  globalThis.currentFrame = 1920;
  observer.process([[]], [[new Float32Array(128)]]);
  globalThis.currentFrame = 2176; // One unobserved quantum after a partial window.
  observer.process([[]], [[new Float32Array(128)]]);
  assert.equal(frames.at(-1).end_ms, 1000 * 2048 / 48000);
  assert.equal(frames.at(-1).length_ms, 1000 * 128 / 48000);
});

test("duplicate native timestamps preserve both actual output buffers only after exact catch-up", async () => {
  async function measureStamps(stamps) {
    const frames = [];
    const worklet = await newObserver(frames);
    stamps.forEach((start, i) => {
      globalThis.currentFrame = start;
      const input = new Float32Array(128).fill(i / 4);
      worklet.process([[input]], [[new Float32Array(128)]]);
    });
    return frames[0];
  }
  // Four distinct buffers were rendered. The second carried a duplicated native stamp.
  const paired = await measureStamps([0, 0, 256, 384]);
  const expectedMeanSquare = (128 * .25 ** 2 + 128 * .5 ** 2 + 96 * .75 ** 2) / 480;
  assert.equal(paired.rms, Math.sqrt(expectedMeanSquare));
  assert.deepEqual([paired.end_ms, paired.length_ms, paired.clock_uncertain, paired.confirmed_clock_repeats],
    [10, 10, false, 1]);
  const ambiguous = await measureStamps([0, 0, 128, 256, 384]);
  assert.equal(ambiguous.clock_uncertain, true);
  assert.equal(ambiguous.confirmed_clock_repeats, 0);
});

test("multiple measured quanta retain their distinct samples only on exact catch-up", async () => {
  const frames = [];
  const observer = await newObserver(frames);
  const output = new Float32Array(128);
  for (const [index, stamp] of [0, 0, 0, 384].entries()) {
    globalThis.currentFrame = stamp;
    observer.process([[new Float32Array(128).fill(index / 4)]], [[output]]);
    if (index < 3) assert.equal(frames.length, 0);
  }
  const expected = Math.sqrt((128 * (.25 ** 2 + .5 ** 2) + 96 * .75 ** 2) / 480);
  assert.deepEqual(frames.map(f => [f.end_ms, f.rms, f.clock_uncertain, f.confirmed_clock_repeats]),
    [[10, expected, false, 2]]);
});

test("a single longer native quantum can reconcile on a low-rate audio device", async () => {
  await newObserver([]);
  globalThis.sampleRate = 8_000;
  try {
    const frames = [], observer = await newObserver(frames);
    for (const stamp of [0, 0, 256]) {
      globalThis.currentFrame = stamp;
      observer.process([[new Float32Array(128).fill(.25)]], [[new Float32Array(128)]]);
    }
    assert.equal(frames.reduce((s, f) => s + f.confirmed_clock_repeats, 0), 1);
    assert.ok(frames.every(f => !f.clock_uncertain && f.rms === .25));
  } finally {
    globalThis.sampleRate = 48_000;
  }
});

test("unresolved, absent, oversized or inconsistent render callbacks cannot establish continuity", async () => {
  const checks = [
    [[0, 128], [0, 128], [0, 128], [256, 128]], // Too short a catch-up.
    [[0, 128], [0, 128], [0, 128], [512, 128]], // A callback is missing.
    [[0, 128], [0, 128], [0, 64], [320, 128]],  // Same stamp with different length.
    [[0, 128], [0, 128], [0, null], [256, 128]],
    [[0, 128], [0, 128], [0, 0], [256, 128]],
    [[0, 128], [0, 128], [0, 128], [0, 128], [0, 128], [640, 128]],
  ];
  for (const row of checks) {
    const frames = [], observer = await newObserver(frames);
    const playout = new Playout();
    playout.start(1, 0);
    for (const [stamp, length] of row) {
      globalThis.currentFrame = stamp;
      const samples = length === null ? [] : [new Float32Array(length).fill(.5)];
      observer.process([samples], [samples]);
    }
    for (let pos = row.at(-1)[0] + 128; pos < 48_000; pos += 128) {
      globalThis.currentFrame = pos;
      observer.process([[]], [[new Float32Array(128)]]);
    }
    playout.challenge(1, token);
    assert.ok(frames.some(f => f.clock_uncertain));
    assert.equal(frames.reduce((n, f) => n + f.confirmed_clock_repeats, 0), 0);
    assert.ok(frames.every(f => !playout.observe(f, f.end_ms)));
    assert.equal(playout.metrics().render_continuous, false);
  }
  const frames = [], observer = await newObserver(frames);
  for (const stamp of [0, 0, 0]) {
    globalThis.currentFrame = stamp;
    observer.process([[new Float32Array(128).fill(.5)]], [[new Float32Array(128)]]);
  }
  assert.equal(frames.length, 0);
});
