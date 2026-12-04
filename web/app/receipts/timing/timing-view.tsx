"use client";

import { useRef, useState } from "react";
import type { Phase, TimingPair, TimingRun, TimingStudy } from "../study-data";

const browserName = (name: string) => name === "chrome" ? "Chrome" : "Edge";
const phaseName = (phase: Phase) => phase === "before" ? "Before" : "After";
const ms = (value: number | null | undefined) => value == null ? "Unobserved" : value.toLocaleString("en-US") + " ms";
const pairKey = (p: TimingPair) => p.browser + "-" + p.repeat;

function comparisonStatus(p: TimingPair) {
  if (p.eligible === true) return "Matched overlap";
  if (p.matched === false) return "Inputs or schedule differ";
  if (!p.before || !p.after) return p.before ? "After measurement unavailable" : p.after ? "Before measurement unavailable" : "Awaiting measurements";
  const excluded = [p.before, p.after].find(r => r.classification && r.classification !== "genuine_overlap");
  if (excluded) return phaseName(excluded.phase) + " · " + excluded.classification!.replaceAll("_", " ");
  return p.eligible === null ? "Pair review pending" : "Timing excluded";
}

function Replay({run, onStart}: {run: TimingRun; onStart: (audio: HTMLAudioElement) => void}) {
  const player = useRef<HTMLAudioElement>(null);
  const [failed, setFailed] = useState(false);
  const prefix = "/api/receipts/" + run.id + "/";
  function playCorrection() {
    const audio = player.current;
    if (!audio || run.onsetMs === null) return;
    audio.currentTime = Math.max(0, run.onsetMs / 1000 - 0.75);
    void audio.play().catch(() => setFailed(true));
  }
  return <div className="study-replay">
    <h3>{phaseName(run.phase)}</h3>
    <p className="study-value">{ms(run.stopMs)}</p><p className="study-value-label">Caller onset to end of old reply</p>
    {run.audio ? <><audio ref={player} controls preload="metadata"
      aria-label={phaseName(run.phase) + " interruption recording"} src={prefix + "audio.flac"}
      onPlay={e => onStart(e.currentTarget)} onError={() => setFailed(true)}/>
      {run.onsetMs !== null && <button className="study-cue" onClick={playCorrection}>Play from the correction</button>}</>
      : <p className="muted">Stereo recording unavailable.</p>}
    {failed && <p role="status">Audio playback is unavailable.</p>}
    {run.missingFrames !== null && run.missingFrames > 0 && <p className="study-footnote">{run.missingFrames.toLocaleString("en-US")} frames of the timing interval were unobserved.</p>}
    <div className="receipt-files">{run.trace && <a href={prefix + "trace.jsonl"}>Server trace</a>}
      {run.measurementFile && <a href={prefix + "measurement.json"}>PCM measurement</a>}</div>
  </div>;
}

function MatchedReplay({pairs}: {pairs: TimingPair[]}) {
  const choices = pairs.filter(p => p.matched === true && p.before?.audio && p.after?.audio);
  const [id, setId] = useState("");
  const playing = useRef<HTMLAudioElement | null>(null);
  const selected = choices.find(p => pairKey(p) === id) ?? choices.find(p => p.eligible) ?? choices[0];
  const exclusive = (next: HTMLAudioElement) => {
    if (playing.current && playing.current !== next) playing.current.pause();
    playing.current = next;
  };
  return <section className="study-section" aria-labelledby="match-title"><div className="study-section-head">
    <div><h2 id="match-title">Listen to a matched correction</h2>
      <p>The same caller clip interrupts the same six-month read-back. The requested replacement is twelve months.</p></div>
    {selected && <label className="study-select">Sample<select aria-label="Matched correction sample" value={pairKey(selected)}
      onChange={e => {playing.current?.pause(); setId(e.target.value);}}>{choices.map(p =>
        <option value={pairKey(p)} key={pairKey(p)}>{browserName(p.browser)} · repeat {p.repeat}</option>)}</select></label>}
  </div>
  {selected?.before && selected.after ? <><div className="study-split" key={pairKey(selected)}>
      <Replay run={selected.before} onStart={exclusive}/><Replay run={selected.after} onStart={exclusive}/></div>
      <p className="study-footnote">Caller on the left channel, rendered bank audio on the right. {comparisonStatus(selected)}.</p></>
    : <p className="study-empty">A matched pair will be playable when both recordings and their source checks are available.</p>}
  </section>;
}

function Controls({study}: {study: TimingStudy}) {
  return <section className="study-section"><h2>Transaction and control outcomes</h2>
    <p>Each control requires a completed read-back, a fresh confirmation and a verified receipt. The nuisance call adds a tap and fan noise during the read-back.</p>
    {study.summarized && <div className="study-arm-summary">{study.arms.map(arm => <p key={arm.phase}>
      <strong>{phaseName(arm.phase)}</strong> · {arm.recorded ?? "Unobserved"} / {arm.assigned ?? "unknown"} recorded
      {arm.verified !== null && <>, {arm.verified} verified transactions</>}
      {arm.controls !== null && arm.passedControls !== null && <>, {arm.passedControls} / {arm.controls} controls passed</>}
      {arm.falseHolds !== null && <>, {arm.falseHolds} false receiver holds</>}.
    </p>)}</div>}
    <div className="study-table"><table><thead><tr><th scope="col">Arm</th><th scope="col">Condition</th><th scope="col">Recorded / assigned</th>
      <th scope="col">Passed / recorded</th><th scope="col">False receiver holds</th></tr></thead>
      <tbody>{study.arms.flatMap(arm => (["corrected", "ordinary", "nuisance"] as const).map(condition => {
        const observed = study.runs.filter(r => r.phase === arm.phase && r.condition === condition);
        const perBrowser = study.slotsPerBrowser[condition];
        const passed = observed.filter(r => condition === "corrected" ? r.valid === true : r.control === true).length;
        const knownPass = observed.every(r => condition === "corrected" ? r.valid !== null : r.control !== null);
        const holds = observed.length && observed.every(r => r.holds !== null) ? observed.reduce((s,r) => s + r.holds!, 0) : null;
        const stimulusChecks = observed.filter(r => r.stimulus !== null);
        return <tr key={arm.phase + condition}><th scope="row">{phaseName(arm.phase)}</th>
          <td>{{corrected: "Spoken correction", ordinary: "Ordinary confirmation", nuisance: "Tap and fan"}[condition]}
            {condition === "nuisance" && observed.length > 0 && <small className="study-missing">
              {stimulusChecks.length ? "Both sounds measured in " + stimulusChecks.filter(r => r.stimulus).length + " / " + stimulusChecks.length + " checked" : "Stimulus measurement unobserved"}
            </small>}</td>
          <td>{observed.length || !study.summarized ? observed.length : (condition === "corrected" ? arm.corrected : arm.controls === 0 ? 0 : null) ?? "Unobserved"} / {perBrowser == null ? "unknown" : perBrowser * 2}</td>
          <td>{observed.length && knownPass ? passed + " / " + observed.length : "Unobserved"}</td>
          <td>{condition === "corrected" ? "Not applicable" : holds ?? "Unobserved"}</td></tr>;
      }))}</tbody></table></div>
  </section>;
}

export default function TimingView({study}: {study: TimingStudy}) {
  const pairs = study.pairs.filter(p => study.protocol || p.before || p.after || p.matched !== null);
  const eligible = pairs.filter(p => p.eligible === true && p.changeMs !== null);
  const changes = eligible.map(p => p.changeMs!).sort((a,b) => a-b);
  const middle = Math.floor(changes.length / 2);
  const median = !changes.length ? null : changes.length % 2 ? changes[middle] : (changes[middle - 1] + changes[middle])/2;
  const evidence = study.protocol || study.runs.length > 0 || study.summarized;
  return <div className="receipt-studio study-view"><h1>Interruption timing</h1>
    <p className="receipt-intro">How long does the old reply keep playing after the caller starts correcting it? These before-and-after calls measure both voices on one browser audio clock.</p>
    {!evidence ? <p className="study-empty" role="status">This checkout has no local interruption timing evidence yet.</p> : <>
    <div className="study-metrics"><div><span>Timing-eligible pairs</span><strong>{study.summarized ? eligible.length + " / " + pairs.length : "Pending review"}</strong></div>
      <div><span>Median paired reduction</span><strong>{ms(median)}</strong></div>
      <div><span>Range of paired reductions</span><strong>{changes.length ? changes[0] + " to " + changes.at(-1) + " ms" : "Unobserved"}</strong></div></div>
    <MatchedReplay pairs={pairs}/>
    <section className="study-section"><h2>Timing by browser and repeat</h2>
      <p>A positive reduction means the old reply stopped sooner in the after recording. Only matched recordings with genuine simultaneous speech enter the median.</p>
      <div className="study-table"><table><thead><tr><th scope="col">Browser</th><th scope="col">Repeat</th><th scope="col">Before</th>
        <th scope="col">After</th><th scope="col">Reduction</th><th scope="col">Timing evidence</th><th scope="col">Receipt before / after</th></tr></thead>
        <tbody>{pairs.map(p => <tr key={pairKey(p)}><th scope="row">{browserName(p.browser)}</th><td>{p.repeat}</td>
          <td>{ms(p.beforeMs)}</td><td>{ms(p.afterMs)}</td><td>{p.eligible === false ? "Excluded" : ms(p.eligible ? p.changeMs : null)}</td>
          <td>{comparisonStatus(p)}</td><td>{[p.beforeReceipt, p.afterReceipt].map(v => v === null ? "Unknown" : v ? "Verified" : "Unverified").join(" / ")}</td></tr>)}</tbody></table></div>
    </section>
    <Controls study={study}/>
    <section className="study-method"><h2>What the timing measures</h2>
      <p>The measurement uses 10 ms stereo windows. The first three consecutive caller windows above the onset threshold establish the start. The final active window of the old reply before the replacement establishes the end.</p>
      <p>Caller onsets during a natural pause and gaps in the capture interval are excluded from paired timing. These headless Chrome and Edge calls use a recorded caller, local synthesis and scripted tool decisions on one Windows machine. They measure browser rendering. Physical audibility and listener comprehension were unobserved.</p>
      <div className="receipt-files">{study.protocol && <a href="/api/receipts/timing-study/protocol.json">Timing protocol</a>}
        {study.summarized && <a href="/api/receipts/timing-study/summary.json">Paired timing summary</a>}</div></section>
    </>}</div>;
}
