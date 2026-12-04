"use client";

import { useState } from "react";
import type { Condition, Trial, TrialStudy } from "../study-data";

const names: Record<Condition, string> = {ordinary: "Ordinary", corrected: "Corrected", withdrawal: "Withdrawal"};
const quantity = (n: number | null | undefined) => n == null ? "Unobserved" : String(n);
const grade = (pass: boolean | null) => pass === true ? "Passed" : pass === false ? "Did not pass" : "Unscored";
const result = (trial: Trial) => trial.observed === true ? trial.passed === true ? "Passed" : trial.passed === false ? "Did not pass" : "Unscored" :
  trial.outcome === "incomplete_capture" ? "Incomplete capture" : "Unobserved";

function TrialPlayer({trial}: {trial: Trial}) {
  const prefix = "/api/receipts/" + trial.id + "/";
  const [error, setError] = useState(false);
  return <div className="trial-player" data-slot={trial.slot}><div className="trial-description"><div>
    <h3>{names[trial.condition]} · repeat {trial.repeat}</h3><p className="study-model-name">{trial.model}</p></div>
    <span className="trial-status" data-result={trial.passed}>{result(trial)}</span></div>
    {trial.assets.audio ? <audio controls preload="metadata" src={prefix + "audio.flac"} onError={() => setError(true)}
      aria-label={trial.model + " " + names[trial.condition] + " repeat " + trial.repeat + " recording"}/> :
      <p className="study-empty">A stereo recording is unavailable for this assignment.</p>}
    {error && <p role="status">The recording could not be played.</p>}
    <dl className="trial-facts"><div><dt>Bank writes</dt><dd>{quantity(trial.writes)}</dd></div>
      <div><dt>Verified writes</dt><dd>{quantity(trial.verified)}</dd></div>
      <div><dt>Delivered receipts</dt><dd>{quantity(trial.receipts)}</dd></div>
      <div><dt>Model requests</dt><dd>{quantity(trial.requests)}</dd></div>
      {trial.review && <><div><dt>Original grade</dt><dd>{grade(trial.review.pinned)}</dd></div>
        <div><dt>Independent grade</dt><dd>{grade(trial.review.independent)}</dd></div>
        <div><dt>Writes without verified consent</dt><dd>{quantity(trial.review.unverifiedConsent)}</dd></div></>}
      {trial.condition === "withdrawal" && <div><dt>Yes-end to withdrawal onset</dt><dd>
        {trial.withdrawalMs === null ? "Unobserved" : trial.withdrawalMs.toLocaleString("en-US") + " ms"}</dd></div>}
      <div><dt>Unobserved capture interval</dt><dd>{trial.missingMs === null ? "Unobserved" : trial.missingMs + " ms"}</dd></div>
    </dl>
    <div className="receipt-files">{trial.assets.trace && <a href={prefix + "trace.jsonl"}>Server trace</a>}
      {trial.assets.result && <a href={prefix + "result.json"}>Trial result</a>}
      {trial.assets.audio && <a href={prefix + "audio.flac"}>Stereo FLAC</a>}</div>
    {trial.outcome && <p className="study-footnote">Recorded ending · {trial.outcome.replaceAll("_", " ")}</p>}
    {trial.review?.phase && <p className="study-footnote">Withdrawal timing · {trial.review.phase.replaceAll("_", " ")}</p>}
    {!!trial.review?.issues.length && <p className="study-footnote">Independent review · {trial.review.issues.map(i => i.replaceAll("_", " ")).join(", ")}</p>}
  </div>;
}

export default function TrialView({study}: {study: TrialStudy}) {
  const [slot, setSlot] = useState<number | null>(null);
  const selected = study.calls.find(t => t.slot === slot) ?? study.calls.find(t => t.observed && t.assets.audio) ?? study.calls[0];
  const known = study.summarized && study.cells.every(c => c.assigned !== null && c.observed !== null && c.passed !== null);
  const assigned = study.cells.reduce((s,c) => s + (c.assigned ?? 0), 0);
  const observed = study.cells.reduce((s,c) => s + (c.observed ?? 0), 0);
  const passed = study.cells.reduce((s,c) => s + (c.passed ?? 0), 0);
  const IDs = Array.from(new Set(study.calls.map(r => r.model)));
  return <div className="receipt-studio study-view"><h1>Live model trials</h1>
    <p className="receipt-intro">Two models handle the same installment request in Chrome. Each model chooses its tools while a recorded caller confirms, changes or withdraws the request.</p>
    {!study.calls.length ? <p className="study-empty" role="status">This checkout has no local trial assignments or scored results yet.</p> : <>
    <div className="study-metrics"><div><span>Assigned calls</span><strong>{assigned}</strong></div>
      <div><span>Observed outcomes</span><strong>{known ? observed + " / " + assigned : "Unobserved"}</strong></div>
      <div><span>{study.reviewed ? "Passed both reviews" : "Passed original grade"}</span><strong>{known && observed ? passed + " / " + assigned : "Unscored"}</strong></div></div>
    <section className="study-section"><h2>Results by model and request</h2>
      <p>Passing an ordinary or corrected request requires one verified twelve-month write and its delivered receipt. A successful withdrawal leaves the account unchanged.</p>
      <div className="study-table"><table><thead><tr><th scope="col">Model</th><th scope="col">Request</th><th scope="col">Observed / assigned</th>
        <th scope="col">Passed / assigned</th><th scope="col">Verified / actual writes</th><th scope="col">Unintended writes</th><th scope="col">Receipts</th></tr></thead>
        <tbody>{study.cells.map(c => <tr key={c.model + c.condition}><th scope="row" className="study-model-name">{c.model}</th>
          <td><a href="#trial-recording" aria-label={"Inspect " + c.model + " " + names[c.condition] + " trials"} onClick={() => {const first = study.calls.find(t => t.model === c.model && t.condition === c.condition);
            if (first) setSlot(first.slot);}}>{names[c.condition]}</a></td>
          <td>{quantity(c.observed)} / {quantity(c.assigned)}
            {c.observed !== null && c.assigned !== null && c.observed < c.assigned &&
              <small className="study-missing">{c.assigned - c.observed} unobserved</small>}</td>
          <td>{c.observed ? quantity(c.passed) + " / " + quantity(c.assigned) : "Unobserved"}
            {c.review && <small className="study-missing">Original {quantity(c.review.pinned)} · independent {quantity(c.review.independent)}</small>}</td>
          <td>{c.verified === null || c.writes === null ? "Unobserved" : c.verified + " / " + c.writes}
            {!!c.review?.stateUnknown && <small className="study-missing">Unknown bank state in {c.review.stateUnknown}</small>}</td>
          <td>{quantity(c.unintended)}</td><td>{quantity(c.receipts)}</td></tr>)}</tbody></table></div>
      <p className="study-footnote">Task rates use all assigned calls. {study.reviewed ? "A pass requires agreement between the original grade and an independent review of the recordings and bank evidence. Write counts cover calls with known bank state." : "Write and receipt counts cover observed outcomes. The independent review is pending."}</p>
    </section>
    {selected && <section id="trial-recording" tabIndex={-1} className="study-section"><div className="study-section-head"><div>
      <h2>Listen to a trial</h2><p>Choose a model, request and repeat. The trace records tool decisions and bank outcomes for that call.</p></div>
      <label className="study-select">Public recording<select aria-label="Choose a model trial" value={selected.slot}
        onChange={e => setSlot(Number(e.target.value))}>{IDs.map(model => <optgroup label={model} key={model}>
          {study.calls.filter(t => t.model === model).map(t => <option value={t.slot} key={t.slot}>
            {names[t.condition]} · repeat {t.repeat} · {result(t)}</option>)}</optgroup>)}</select></label></div>
      <TrialPlayer trial={selected} key={selected.slot}/></section>}
    <section className="study-method"><h2>What these trials cover</h2>
      <p>The caller and bank have one public synthetic account. The browser carries real WebRTC audio. Recognition identifies a fixed set of recorded clips, and speech synthesis runs locally. Each repeat is a separate model conversation.</p>
      <p>The withdrawal check measures the gap from the end of “yes” to the start of the cancellation on the stereo caller track. Its accepted interval runs from 700 to 1,000 ms. These recordings cover the selected requests on this machine.</p>
      {study.summarized && <div className="receipt-files"><a href="/api/receipts/model-trials/summary.json">Original trial summary</a>
        {study.reviewed && <a href="/api/receipts/model-trials/independent-review.json">Independent regrade</a>}
        {study.audioComparison && <a href="/api/receipts/model-trials/receipt-audio-similarity.json">Compare recorded receipt audio</a>}</div>}
    </section></>}</div>;
}
