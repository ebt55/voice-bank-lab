// Measure the decoded output on the receiver's clock. Only the server has the Opus reference.
export type TurnId = string | number;
export type Window = { end_ms: number; length_ms: number; rms: number;
  clock_uncertain?: boolean; confirmed_clock_repeats?: number };
export type Ack = { type: "playout_ack"; turn_id: TurnId; proof_id: string; complete: true;
  observed_audio_ms: number; observed_signal_span_ms: number; active_audio_ms: number;
  observed_tail_ms: number; observed_activity_regions_ms: number[]; observed_render_gaps_ms: number[][];
  first_signal_ms: number; confirmed_clock_repeats: number };

export const signalRms = .004;
const regionMs = 100;
const minimumQuietMs = 100;
const reportIntervalMs = 300;
const maximumTurnMs = 60_000;

type RenderWindow = { start: number; end: number; active: boolean; uncertain: boolean; confirmedRepeats: number };
type Turn = {
  id: TurnId; floor: number; receivedEnd: number; renderedEnd: number; queue: RenderWindow[];
  first: number | null; last: number | null; active: number; regions: number[];
  gaps: number[][]; missingOutput: boolean; confirmedRepeats: number; proofId: string | null; nextReport: number;
};

function render(p: Turn, window: RenderWindow) {
  const gap = window.start - p.renderedEnd;
  const first = p.first;
  if (first !== null && gap > .5) {
    p.missingOutput = true;
    if (p.gaps.length < 16) p.gaps.push([p.renderedEnd, window.start].map(ms => Math.round((ms - first) * 1000) / 1000));
  }
  p.renderedEnd = window.end;
  if (window.uncertain) p.missingOutput = true;
  p.confirmedRepeats += window.confirmedRepeats;
  if (!window.active) return;
  p.first ??= window.start;
  p.last = window.end;
  p.active += window.end - window.start;
  // A worklet window may straddle a 100 ms boundary anchored at local speech onset.
  const start = window.start - p.first;
  const end = window.end - p.first;
  for (let bin = Math.floor(start / regionMs); bin * regionMs < end; bin++) {
    const length = Math.min(end, (bin + 1) * regionMs) - Math.max(start, bin * regionMs);
    p.regions[bin] = (p.regions[bin] ?? 0) + length;
  }
}

function regions(p: Turn, span: number) {
  return Array.from({ length: Math.ceil(span / regionMs) }, (_, i) => Math.round(p.regions[i] ?? 0));
}

export class Playout {
  private pending: Turn | null = null;

  start(id: TurnId, renderClockMs: number) {
    this.pending = { id, floor: renderClockMs, receivedEnd: renderClockMs, renderedEnd: renderClockMs,
      queue: [], first: null, last: null, active: 0, regions: [],
      gaps: [], missingOutput: false, confirmedRepeats: 0, proofId: null, nextReport: Infinity };
  }

  challenge(id: TurnId, proofId: unknown) {
    const p = this.pending;
    if (!p || p.id !== id || p.proofId !== null || typeof proofId !== "string" ||
        !/^[a-f0-9]{32}$/.test(proofId)) return;
    p.proofId = proofId;
    // RTP and the ordered data channel have different delivery clocks.
    p.nextReport = p.receivedEnd + minimumQuietMs;
  }

  metrics() {
    const p = this.pending;
    if (!p) return {};
    const span = p.first === null || p.last === null ? 0 : Math.round(p.last - p.first);
    const tail = p.last === null ? 0 : Math.round(p.renderedEnd - p.last);
    return { span_ms: span, active_ms: Math.round(p.active), tail_ms: tail,
      output_clock_ms: Math.round(p.renderedEnd), observed_activity_regions_ms: regions(p, span),
      observed_render_gaps_ms: p.gaps, render_continuous: !p.missingOutput, confirmed_clock_repeats: p.confirmedRepeats,
      missing_output: p.missingOutput, challenge_received: p.proofId !== null };
  }

  interrupt(id?: TurnId) {
    if (id === undefined || this.pending?.id === id) this.pending = null;
  }

  observe(frame: Window, outputClockMs: number): Ack | null {
    const p = this.pending;
    if (!p || ![frame.end_ms, frame.length_ms, frame.rms, outputClockMs].every(Number.isFinite) ||
        frame.end_ms <= p.receivedEnd || frame.end_ms - p.floor > maximumTurnMs ||
        frame.length_ms <= 0 || frame.length_ms > 11 || frame.rms < 0) return null;
    const start = Math.max(p.receivedEnd, frame.end_ms - frame.length_ms);
    p.receivedEnd = frame.end_ms;
    p.queue.push({ start, end: frame.end_ms, active: frame.rms >= signalRms,
      uncertain: frame.clock_uncertain === true, confirmedRepeats: frame.confirmed_clock_repeats ?? 0 });
    // A callback can run ahead of output. Count only whole windows the output clock has crossed,
    // including for the partial observation returned on interruption.
    while (p.queue.length && p.queue[0].end <= outputClockMs) render(p, p.queue.shift()!);

    if (!p.proofId || p.missingOutput || p.first === null || p.last === null ||
        p.renderedEnd < p.nextReport || p.renderedEnd - p.last < minimumQuietMs) return null;
    const span = Math.round(p.last - p.first);
    // If queued RTP arrives after this snapshot, the receiver can report the new observation.
    // The server accepts once and only for the still-pending turn. It sends no comparison hints.
    p.nextReport = p.renderedEnd + reportIntervalMs;
    return { type: "playout_ack", turn_id: p.id, proof_id: p.proofId, complete: true,
      observed_audio_ms: Math.round(p.renderedEnd - p.first), observed_signal_span_ms: span,
      active_audio_ms: Math.round(p.active), observed_tail_ms: Math.round(p.renderedEnd - p.last),
      observed_activity_regions_ms: regions(p, span), observed_render_gaps_ms: p.gaps.slice(),
      confirmed_clock_repeats: p.confirmedRepeats, first_signal_ms: p.first };
  }
}
