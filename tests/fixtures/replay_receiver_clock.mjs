// Replay captured right-channel output and hardware callback stamps through the actual observer and Playout.
import fs from "node:fs";
import vm from "node:vm";
import { Playout } from "../../web/app/call/playout.ts";

const bytes = fs.readFileSync(0), end = bytes.indexOf(10);
const cfg = JSON.parse(bytes.subarray(0, end));
const pcm = bytes.subarray(end + 1);
const steps = new Map(cfg.steps.map(s => [s.observed_frame, s.reported_frame]));
const candidate = fs.readFileSync(new URL("../../web/public/playout-observer.js", import.meta.url), "utf8");
const quantum = 128, rate = 48_000;
const toMs = frame => 1000 * frame / rate;

function replay(code, turn, fault = null) {
  const result = {reports: [], first_active_frame: null};
  const evidence = cfg.turns[turn];
  const playout = new Playout();
  let Observer, started = false, challenged = false;
  const runtime = {
    sampleRate: rate, currentFrame: 0, AudioWorkletProcessor: class { port = {}; },
    registerProcessor: (_id, C) => { Observer = C; },
  };
  vm.runInNewContext(code, runtime);
  const observer = new Observer();
  observer.port.postMessage = w => {
    if (!started) return;
    if (w.rms >= .004) result.first_active_frame ??= Math.round((w.end_ms - w.length_ms) * rate / 1000);
    // Device presentation time per callback is not retained. A 20 ms output lag
    // releases measured windows well inside the original ten-second deadline.
    const ack = playout.observe(w, w.end_ms - 20);
    if (ack && result.reports.length < 3) result.reports.push(ack);
  };
  // Recover the window grid from the earlier positively acknowledged DOB prompt.
  let start = 0;
  while ((cfg.first + start - cfg.phase_anchor) % (rate / 100)) start += quantum;
  const samples = new Float32Array(quantum), output = new Float32Array(quantum);
  for (let pos = start; pos + quantum <= pcm.length / 2; pos += quantum) {
    let stamp = steps.get(pos) ?? (cfg.first + pos);
    if (!started && stamp >= evidence.start) {
      playout.start(turn, toMs(evidence.start));
      started = true;
    }
    if (!challenged && stamp >= evidence.challenge) {
      // The archive proves challenge receipt. The nonce itself is intentionally absent.
      playout.challenge(turn, "ab".repeat(16));
      challenged = true;
    }
    if (fault === "drop_repeat" && pos === cfg.repeated_second) continue;
    if (fault === "wrong_catchup" && pos === cfg.repeated_second + quantum) stamp += quantum;
    for (let i = 0; i < quantum; i++) samples[i] = fault === "mute" ? 0 : pcm.readInt16LE((pos + i) * 2) / 32768;
    runtime.currentFrame = stamp;
    observer.process([[samples]], [fault === "missing_output" && pos === cfg.repeated_second ? [] : [output]]);
    if (stamp >= evidence.stop) break;
  }
  result.metrics = playout.metrics();
  return result;
}

console.log(JSON.stringify({control: replay(cfg.original, 2), historical: replay(cfg.original, 3), candidate: replay(candidate, 3),
  absent: replay(candidate, 3, "missing_output"), dropped: replay(candidate, 3, "drop_repeat"),
  incorrect: replay(candidate, 3, "wrong_catchup"), muted: replay(candidate, 3, "mute")}));
