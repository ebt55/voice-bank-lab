import type { TurnId, Window } from "./playout";

type Sample = Window & { signature?: Float32Array };
type Observation = Sample & { signature: Float32Array };
export type ReceiverHold = { turn_id: TurnId; onset_clock_ms: number; detected_clock_ms: number; sustained_ms: number };

// The worklets supply 40 averaged sample bins per 10 ms. The signatures stay in the page.
function append(history: Observation[], sample: Sample, capacity: number) {
  const previous = history.at(-1);
  if (sample.clock_uncertain || !sample.signature || sample.signature.length !== 40 ||
      Math.abs(sample.length_ms - 10) > .1 ||
      (previous && Math.abs(sample.end_ms - previous.end_ms - 10) > .1)) history.length = 0;
  if (!sample.clock_uncertain && sample.signature?.length === 40 && Math.abs(sample.length_ms - 10) <= .1) {
    history.push(sample as Observation);
    if (history.length > capacity) history.shift();
  }
}

function waveform(windows: Observation[]) {
  const buffer = new Float32Array(windows.length * 40);
  windows.forEach((window, index) => buffer.set(window.signature, index * 40));
  return buffer;
}

// Normalized AC correlation ignores gain and DC. Keep the sign for pitch periodicity.
function correlation(x: Float32Array, a: number, y: Float32Array, b: number, n: number) {
  let sx = 0, sy = 0, xx = 0, yy = 0, xy = 0;
  for (let i = 0; i < n; i++) {
    const u = x[a + i], v = y[b + i];
    sx += u; sy += v; xx += u * u; yy += v * v; xy += u * v;
  }
  const power = (xx - sx * sx / n) * (yy - sy * sy / n);
  return power > 0 ? (xy - sx * sy / n) / Math.sqrt(power) : 0;
}

function voiced(input: Float32Array) {
  // Three separate 30 ms windows. Require a repeated speech-range period (80–400 Hz)
  // in at least two of them before interrupting on local evidence.
  let votes = 0;
  for (let start = input.length - 120; start >= input.length - 360; start -= 120) {
    for (let lag = 10; lag <= 50; lag++) {
      if (correlation(input, start, input, start + lag, 120 - lag) >= .67) { votes++; break; }
    }
  }
  return votes >= 2;
}

function echoesOutput(input: Float32Array, inputEnd: number, output: Observation[]) {
  const reference = waveform(output);
  // Compare the last 70 ms at sample resolution across 0–200 ms of possible speaker delay.
  const length = 280;
  const end = reference.length + Math.round((inputEnd - output[output.length - 1].end_ms) * 4);
  for (let i = Math.max(0, end - length - 800); i <= Math.min(end - length, reference.length - length); i++) {
    if (Math.abs(correlation(input, input.length - length, reference, i, length)) >= .62) return true;
  }
  return false;
}

export class ReceiverInterruption {
  private turn: TurnId | null = null;
  private readonly near: Observation[] = [];
  private readonly far: Observation[] = [];
  private floor = .004;
  private lastOutput = -Infinity;
  private nextCheck = -Infinity;

  start(turn: TurnId) {
    this.clear();
    this.turn = turn;
  }

  clear() {
    this.turn = null;
    this.near.length = this.far.length = 0;
    this.lastOutput = this.nextCheck = -Infinity;
  }

  output(sample: Sample) {
    if (this.turn === null) return;
    append(this.far, sample, 34);
    if (sample.rms >= .004) this.lastOutput = sample.end_ms;
  }

  input(sample: Sample): ReceiverHold | null {
    // Follow quiet conditions quickly and a rising noise floor slowly enough to retain speech onsets.
    const level = Math.min(.055, sample.rms);
    this.floor += (level - this.floor) * (level < this.floor ? .16 : .005);
    if (this.turn === null) return null;
    append(this.near, sample, 12);
    if (this.near.length < 12 || this.far.length < 12 || sample.end_ms < this.nextCheck ||
        Math.abs(sample.end_ms - this.far[this.far.length - 1].end_ms) > 40 ||
        sample.end_ms - this.lastOutput > 140) return null;
    const threshold = Math.max(.018, 2.8 * this.floor);
    const active = this.near.filter(w => w.rms >= threshold);
    if (active.length < 9 || sample.rms < threshold) return null;
    // A prompt affirmative may start just after the old output fell silent.
    // Require at least one whole active microphone window covered by measured
    // active output, using interval intersections across the two worklet phases.
    const overlaps = active.some(near => {
      let covered = 0;
      for (const far of this.far) {
        if (far.rms >= .004) covered += Math.max(0, Math.min(near.end_ms, far.end_ms) -
          Math.max(near.end_ms - near.length_ms, far.end_ms - far.length_ms));
      }
      return covered >= 9.99;
    });
    if (!overlaps) return null;
    this.nextCheck = sample.end_ms + 20;
    const levels = active.map(w => w.rms).sort((a, b) => a - b);
    if (levels[levels.length - 2] < 1.35 * levels[1]) return null;
    const signal = waveform(this.near);
    if (!voiced(signal) || echoesOutput(signal, sample.end_ms, this.far)) return null;
    const onset = active[0].end_ms - active[0].length_ms;
    const result = { turn_id: this.turn, onset_clock_ms: Math.round(onset),
      detected_clock_ms: Math.round(sample.end_ms), sustained_ms: Math.round(active.length * 10) };
    this.clear();
    return result;
  }
}
