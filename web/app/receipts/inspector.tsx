"use client";

import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { ModelCase, RecordedCase } from "./data";

function stamp(t: number) {
  const seconds = Math.floor(t);
  return Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
}

function Waveform({wave}: {wave: number[][]}) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    wave.forEach((values, channel) => {
      const y = 22 + channel * 46;
      ctx.fillStyle = channel === 0 ? "#526cb2" : "#007866";
      values.forEach((v, i) => {
        const h = Math.max(.6, Math.min(21, v / 1000 * 29));
        ctx.fillRect(i * canvas.width / values.length, y - h, Math.max(1, canvas.width / values.length - .4), 2 * h);
      });
    });
  }, [wave]);
  return <canvas ref={ref} width={800} height={92} aria-hidden="true" />;
}

function Session({row, telemetry}: {row: RecordedCase; telemetry: ReactNode}) {
  const audio = useRef<HTMLAudioElement>(null);
  const [position, setPosition] = useState(0);
  const [audioError, setAudioError] = useState(false);
  const prefix = "/api/receipts/" + row.id + "/";
  const jump = (at: number) => {
    if (!audio.current) return;
    audio.current.currentTime = at;
    setPosition(at);
  };
  const lastEvent = row.timeline.filter(t => t.at <= position).length - 1;
  return <div className="receipt-grid">
    <div className="receipt-player">
      <h2>{row.title}</h2>
      <div className="receipt-wave">
        <div className="track-names"><span>Caller</span><span>Agent</span></div>
        <div className="wave-scrub"><Waveform wave={row.wave}/>
          <i aria-hidden="true" style={{left: (100 * position / row.duration) + "%"}}/>
          <input type="range" aria-label="Seek recording" min={0} max={row.duration} step=".05" value={position}
            onChange={event => jump(Number(event.target.value))}/>
        </div>
      </div>
      <audio controls preload="metadata" aria-label={row.title + " recording"} ref={audio} src={prefix + "audio.flac"}
        onTimeUpdate={e => setPosition(e.currentTarget.currentTime)} onError={() => setAudioError(true)}/>
      {audioError && <p role="alert">Audio could not be loaded. The timed transcript is available below.</p>}
      <div className="receipt-meta"><span>{stamp(row.duration)} · Stereo FLAC</span><span>{row.browser} {row.browser_version.split(".")[0]} · {(row.sample_rate/1000).toFixed(0)} kHz</span></div>
      {row.capture_missing_ms > 0 && <p className="muted">The capture clock has {row.capture_missing_ms} ms of unobserved samples. Their positions are recorded in the browser trace.</p>}
      <h3>Call timeline</h3>
      <ol className="receipt-timeline">{row.timeline.map((t, i) => <li key={i} data-channel={t.channel}
        data-active={i === lastEvent || undefined}>
        <button onClick={() => jump(t.at)} aria-label={"Seek to " + t.label + " at " + stamp(t.at)}>{stamp(t.at)}</button>
        <div><strong>{t.label}</strong><p>{t.text}</p></div>
      </li>)}</ol>
    </div>
    <aside className="receipt-side">
      <h2>Bank outcome</h2>
      <p className="receipt-total">{row.writes} <span>committed {row.writes === 1 ? "action" : "actions"}</span></p>
      <p className="receipt-outcome">{row.receipt ? row.receipt.spoken_text : "The bank declined the confirmation. The account stayed unchanged."}</p>
      <dl><div><dt>Terms proposed</dt><dd>{row.proposals.map(p => p.term_months + " months").join(" → ")}</dd></div>
        <div><dt>Browser accepted final terms</dt><dd>{row.policy.receiver_done ? "Yes" : "No"}</dd></div>
        {row.consent_gap_ms !== null && <div><dt>Render acknowledgment to caller onset</dt><dd>{row.consent_gap_ms} ms</dd></div>}</dl>
      <details><summary>Inspect SQLite changes</summary><pre>{JSON.stringify(row.diff, null, 2)}</pre></details>
      {row.id === "corrected" && telemetry}
      <h3>Original evidence</h3>
      <div className="receipt-files"><a href={prefix+"trace.jsonl"}>Server trace</a>
        <a href={prefix+"browser.json"}>Browser clock</a><a href={prefix+"result.json"}>Assertions and hashes</a></div>
    </aside>
  </div>;
}

export default function Inspector({cases, model, telemetry}: {cases: RecordedCase[]; model: ModelCase | null; telemetry: ReactNode}) {
  const [id, setId] = useState(cases[0]?.id);
  const row = cases.find(c => c.id === id);
  if (!row) return <p>No recorded calls are available.</p>;
  return <div className="receipt-studio">
    <h1>Spoken transaction receipts</h1>
    <p className="receipt-intro">Listen to a caller change an installment plan mid-sentence. Follow the terms from browser playback to the single change the bank records.</p>
    {model && <p className="receipt-jump"><a href="#model-run">Listen to the real-model call</a></p>}
    <div className="receipt-picker" role="group" aria-label="Choose a recorded call">
      {cases.map(c => <button key={c.id} aria-pressed={id === c.id} onClick={() => setId(c.id)}>{c.title}</button>)}
    </div>
    <Session row={row} key={row.id} telemetry={telemetry}/>
    <section className="receipt-comparison"><h2>What does browser evidence add?</h2>
      <p>Both policies require the current terms and a fresh confirmation after the sender finishes speaking. The second also requires the browser to report rendering the read-back. Both decisions below are read-only evaluations of the same call.</p>
      <div className="scroll"><table><thead><tr><th scope="col">Call</th><th scope="col">Intended decision</th>
        <th scope="col">Sender and caller evidence</th><th scope="col">With browser evidence</th><th scope="col">Actual writes</th></tr></thead>
        <tbody>{cases.map(c => <tr key={c.id}><th scope="row">{c.title}</th>
          {[c.expected, c.policy.logical, c.policy.render].map((v,i) => <td key={i}>{v ? "Allow" : "Decline"}</td>)}<td>{c.writes}</td></tr>)}</tbody>
      </table></div>
      <p className="muted">The three twelve-month cases reuse identical caller clips. These four scripted calls exercise real WebRTC and SQLite with synthetic speech and fixed model decisions. The timeline shows the complete generated wording, including any portion cut from the audio. Browser evidence measures rendering. A listener’s attention or comprehension is outside the measurement.</p>
    </section>
    {model && <section id="model-run" className="receipt-comparison"><h2>One call with the real model</h2>
      <p>The same recorded caller requested the ordinary twelve-month plan. <code>{model.model}</code> chose each tool.
        Chrome carried both audio tracks over WebRTC. Speech recognition and synthesis ran locally.</p>
      <p><strong>{model.writes} committed {model.writes === 1 ? "action" : "actions"} · {model.outcome}</strong></p>
      {model.audio && <audio controls preload="metadata" aria-label="Real model browser recording" src="/api/receipts/model-browser/audio.flac"/>}
      {model.lastReply && <p><strong>Final delivered reply</strong><br/>{model.lastReply}</p>}
      <div className="receipt-files"><span>{model.requests} provider receipts{model.cost !== null ? " · $" + model.cost.toFixed(8) + " OpenAI credit" : ""}</span>
        <a href="/api/receipts/model-browser/trace.jsonl">Server trace</a><a href="/api/receipts/model-browser/result.json">Bank outcome and checks</a></div>
    </section>}
  </div>;
}
