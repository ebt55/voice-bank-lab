import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { ReceiverInterruption } from "./app/call/interruption.ts";
import { Playout } from "./app/call/playout.ts";
import ts from "typescript";

globalThis.sampleRate = 48000;
globalThis.AudioWorkletProcessor = class { port = {}; };
let Worklet;
globalThis.registerProcessor = (_name, processor) => { Worklet = processor; };
await import("./public/playout-observer.js");

function recording(name) {
  const wav = readFileSync(new URL("../docs/evidence/sitting1/" + name, import.meta.url));
  const fmt = wav.indexOf("fmt ") + 8, data = wav.indexOf("data");
  assert.equal(wav.readUInt16LE(fmt), 1);
  assert.equal(wav.readUInt16LE(fmt + 2), 1);
  const ratio = wav.readUInt32LE(fmt + 4) / sampleRate;
  const samples = wav.readUInt32LE(data + 4) / 2;
  return t => {
    const pos = t * sampleRate * ratio, i = Math.floor(pos);
    if (i < 0 || i + 1 >= samples) return 0;
    const a = wav.readInt16LE(data + 8 + 2 * i), b = wav.readInt16LE(data + 10 + 2 * i);
    return (a + (pos - i) * (b - a)) / 32768;
  };
}
const agent = recording("agent-card.wav"), affirmative = recording("affirmative-14-clean.wav");

function feed(near, far = agent, { replaceTurnAt = Infinity } = {}) {
  const detector = new ReceiverInterruption();
  const input = new Worklet({ processorOptions: { duplex: true } });
  const output = new Worklet({ processorOptions: { duplex: true } });
  const holds = [];
  detector.start(1);
  output.port.postMessage = w => detector.output(w);
  input.port.postMessage = w => {
    const h = detector.input(w);
    if (h) holds.push(h);
  };
  for (let frame = 0; frame < 2.7 * sampleRate; frame += 128) {
    if (frame === replaceTurnAt) detector.start(2);
    globalThis.currentFrame = frame;
    for (const [node, signal] of [[output, far], [input, near]]) {
      const samples = Float32Array.from({ length: 128 }, (_, i) => signal((frame + i) / sampleRate));
      node.process([[samples]], [[new Float32Array(128)]]);
    }
  }
  return holds;
}

test("sustained recorded near-end speech holds only its current rendered turn", () => {
  const [hold] = feed(t => affirmative(t - 1.1), agent, { replaceTurnAt: 128 * 300 });
  assert.equal(hold.turn_id, 2);
  assert.ok(hold.detected_clock_ms >= 1200 && hold.detected_clock_ms <= 1370);
  assert.ok(hold.sustained_ms >= 90);
  assert.deepEqual(feed(t => affirmative(t - 1.1), () => 0), []);
});

test("a prompt affirmative immediately after the last agent audio is not an interruption", () => {
  const lastOutput = 1.1;
  const stopped = t => t < lastOutput ? agent(t) : 0;
  for (const delay of [0, .025, .05])
    assert.deepEqual(feed(t => affirmative(t - lastOutput - delay), stopped), [], String(delay));
});

test("short taps, fan noise, a stationary tone and delayed output leakage keep playing", () => {
  let noise = 0, seed = 34581;
  const fan = () => {
    seed = (1664525 * seed + 1013904223) >>> 0;
    noise = .88 * noise + .04 * (2 * seed / 2 ** 32 - 1);
    return noise;
  };
  for (const [name, signal] of [
    ["tap", t => t >= 1.11 && t < 1.15 ? .35 * Math.exp(-65 * (t - 1.11)) * Math.cos(880 * 2 * Math.PI * t) : 0],
    ["fan", t => t >= 1.11 && t < 1.66 ? fan() : 0],
    ["stationary tone", t => t >= 1.114 && t < 1.8 ? .08 * Math.sin(210 * 2 * Math.PI * t) : 0],
    ["echo", t => -.53 * agent(t - .057)],
  ]) assert.deepEqual(feed(signal), [], name);
});

test("a local audio cut retires playback proof, abandons once if unconfirmed and can start a fresh turn", t => {
  // Exercise the production session event handlers with a local data-channel sink and a manual clock.
  const source = readFileSync(new URL("./app/call/session.ts", import.meta.url), "utf8");
  const built = ts.transpile(source, { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS });
  const exported = {};
  const modules = { "./playout": { Playout }, "./interruption": { ReceiverInterruption }, "./relay": {}, "./startup": {} };
  const wire = [], notices = [];
  const peer = class { createDataChannel() {
    return { readyState: "open", send: data => wire.push(JSON.parse(data)) };
  } };
  const context = class { currentTime = 1; };
  new Function("exports", "require", "RTCPeerConnection", "AudioContext", "Audio", built)(
    exported, name => modules[name], peer, context, class {});
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const call = new exported.VoiceCall(null, { status() {}, mode() {}, turn: entry => notices.push(entry) });
  call.speaker = { gain: { value: 1 } };
  call.event({ type: "ready", receiver_interruption: true });
  call.event({ type: "assistant_start", turn_id: 1 });
  const onset = { turn_id: 1, onset_clock_ms: 910, detected_clock_ms: 1000, sustained_ms: 90 };
  call.holdOutput(onset);
  call.holdOutput(onset);
  assert.equal(call.speaker.gain.value, 0);
  assert.deepEqual(call.playout.metrics(), {});
  assert.equal(wire.length, 1);
  assert.equal(wire[0].reason, "receiver_hold");
  call.event({ type: "playout_challenge", turn_id: 1, proof_id: "ab".repeat(16) });
  assert.deepEqual(call.playout.metrics(), {});
  t.mock.timers.tick(1799);
  assert.equal(wire.length, 1);
  t.mock.timers.tick(1);
  assert.deepEqual(wire[1], { type: "receiver_playout_abandoned", turn_id: 1 });
  call.event({ type: "interrupted", turn_id: 1 });
  assert.match(notices.at(-1).text, /repeat your request/);
  call.event({ type: "assistant_start", turn_id: 2 });
  assert.equal(call.speaker.gain.value, 1);
  call.holdOutput(onset); // The old turn cannot cut its replacement.
  assert.equal(call.speaker.gain.value, 1);
  call.holdOutput({ ...onset, turn_id: 2 });
  call.event({ type: "interrupted", turn_id: 2 }); // Independent server VAD wins inside the window.
  t.mock.timers.tick(2500);
  assert.deepEqual(wire.filter(m => m.type === "receiver_playout_abandoned").map(m => m.turn_id), [1]);
  call.event({ type: "assistant_start", turn_id: 3 });
  call.playout.challenge(3, "ab".repeat(16));
  let validatedObservation;
  for (let end = 1010; end <= 1350; end += 10) {
    const report = call.playout.observe({ end_ms: end, length_ms: 10, rms: end <= 1100 ? .1 : 0 }, end);
    if (report) validatedObservation = report;
  }
  call.reportPlayout(validatedObservation);
  assert.equal(wire.at(-1).type, "playout_ack");
  call.holdOutput({ ...onset, turn_id: 3 });
  assert.equal(call.speaker.gain.value, 1);
  assert.equal(wire.filter(m => m.reason === "receiver_hold" && m.turn_id === 3).length, 0);
  for (const challenged of [false, true]) {
    const id = challenged ? 5 : 4, renderId = "cd".repeat(16), proof = "ef".repeat(16);
    call.event({ type: "assistant_start", turn_id: id });
    call.event({ type: "receipt_replay_start", turn_id: id, render_attempt_id: renderId });
    if (challenged) call.event({ type: "playout_challenge", turn_id: id, render_attempt_id: renderId,
      proof_id: proof, committed_receipt: true });
    call.holdOutput({ ...onset, turn_id: id });
    const hold = wire.at(-1);
    assert.equal(hold.reason, "receiver_hold");
    assert.equal(hold.render_attempt_id, renderId);
    assert.equal(hold.proof_id, challenged ? proof : undefined);
    t.mock.timers.tick(1800);
    assert.deepEqual(wire.at(-1), { type: "receiver_playout_abandoned", turn_id: id,
      render_attempt_id: renderId, ...(challenged ? { proof_id: proof } : {}) });
  }
});
