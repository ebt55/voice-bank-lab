// Replay two PCM channels through the released worklets and receiver detector on a 48 kHz sample clock.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { ReceiverInterruption } from "../web/app/call/interruption.ts";

globalThis.sampleRate = 48000;
globalThis.AudioWorkletProcessor = class { port = {}; };
let Worklet;
globalThis.registerProcessor = (_name, processor) => { Worklet = processor; };
await import("../web/public/playout-observer.js");

const root = process.argv[2];
const farBytes = readFileSync(join(root, "far.pcm"));
function readQuantum(bytes, frame, samples) {
  for (let i = 0; i < samples.length; i++) {
    const at = (frame + i) * 2;
    samples[i] = at + 1 < bytes.length ? bytes.readInt16LE(at) / 32768 : 0;
  }
}

for await (const line of createInterface({ input: process.stdin })) {
  const { trial, samples } = JSON.parse(line);
  const detector = new ReceiverInterruption();
  const far = new Worklet({ processorOptions: { duplex: true } });
  const near = new Worklet({ processorOptions: { duplex: true } });
  const farInput = new Float32Array(128), nearInput = new Float32Array(128);
  const farOutput = new Float32Array(128), nearOutput = new Float32Array(128);
  const nearBytes = readFileSync(join(root, "near.pcm"));
  let hold = null;
  detector.start(1);
  far.port.postMessage = window => detector.output(window);
  near.port.postMessage = window => { const decision = detector.input(window); if (decision) hold = decision; };
  for (let frame = 0; frame < samples; frame += 128) {
    globalThis.currentFrame = frame;
    readQuantum(farBytes, frame, farInput);
    readQuantum(nearBytes, frame, nearInput);
    far.process([[farInput]], [[farOutput]]);
    near.process([[nearInput]], [[nearOutput]]);
  }
  process.stdout.write(JSON.stringify({ trial, hold }) + "\n");
}
