"use client";

import {useRef, useState} from "react";

const names: Record<string, string> = {
  card: "Ambiguous credit card", fallback: "Fallback identity and balance", contact: "Corrected mobile and second code",
  dispute: "Ambiguous purchase dispute", hinglish: "Hinglish card request", retired: "Retired-card refusal",
  "hinglish-line": "Hinglish with noise and telephone codec", "card-packet": "Card request with uplink packet loss",
  intact: "Intact offer", shortened: "Shortened offer", "guard-on": "Guard on", "logging-only": "Logging only",
};

export type StudyRow = {
  batch: string; case_id: string; repeat: number; arm: string; outcome: string; audio: boolean;
  trace: boolean; result: boolean; network: boolean; observed: boolean; writes: number | null;
  delivered_receipts: number | null; opening_ms: number | null; clarifications: number | null;
  exchanges?: {question: string; answer: string}[];
  listening_cues?: {label: string; seconds: number}[];
};
type Group = {case_id: string; arm: string; assigned: number; observed: number; passed: number;
  task_pass: number; known_tasks: number; safety_pass: number; known_safety: number;
  answered_clarifications: number; commit_requested: number; write_calls: number;
  writes_without_received_terms: number; false_refusals: number; opportunities: number; known_eligibility: number;
  known_commit_request: number; state_known: number; median_opening_ms: number | null};
export type Study = {study: string; rows: StudyRow[]; groups: Group[]};
type IdentityMetric = "full_passes" | "calls_verified" | "verification_attempts" | "unbound_grants" |
  "unspoken_factor_attempts" | "reversed_bank_dates" | "writes" | "delivered_receipts" | "otp_sent" | "otp_used";
type IdentityTotals = Record<IdentityMetric | "assigned", number> & {observed_calls: Record<string, number>};
type IdentityRecording = {batch: string; passed: boolean; outcome: string; audio: boolean; playback_file: string | null; verified: boolean;
  verification_attempts: number; reversed_spoken_dobs: number | null; unbound_grants: number; first_identity_seconds: number | null;
  delivered_receipts: number | null;
  workflow?: {focus_seconds: number | null; focus_source: string | null; saved_commits: number;
    confirmation_input?: {confirmations: {recording_seconds: number | null}[]}}};
export type IdentityComparison = {before: IdentityTotals; after: IdentityTotals;
  common_grader_full_passes?: Record<"one_endpoint" | "joined_openings", {before: number; after: number}>;
  pairs: {case_id: string; repeat: number; ordinal: number; before: IdentityRecording; after: IdentityRecording}[]};

function label(key: string) { return names[key] ?? key.replaceAll("_", " "); }
function seconds(ms: number | null) { return ms == null ? "—" : (ms / 1000).toFixed(2) + " s"; }
function count(value: number | null) { return value == null ? "Unknown" : value; }

function CallPlayer({rows, panel}: {rows: StudyRow[]; panel: boolean}) {
  const [batch, setBatch] = useState((rows.find(row => row.audio) ?? rows[0])?.batch);
  const [manualPlay, setManualPlay] = useState(false);
  const audio = useRef<HTMLAudioElement>(null);
  const row = rows.find(item => item.batch === batch);
  if (!row) return null;
  const base = "/api/receipts/" + row.batch + "/";
  const labelId = panel ? "caller-recording-label" : "guard-recording-label";
  return <div className="receipt-player" id={panel ? "panel-recordings" : "guard-recordings"}>
    <label className="study-select"><span id={labelId}>{panel ? "Caller recording" : "Guard recording"}</span>
      <select aria-labelledby={labelId} value={row.batch} onChange={e => {setBatch(e.target.value); setManualPlay(false);}}>
        {rows.map(item => <option key={item.batch} value={item.batch}>{label(item.case_id)}
          {panel ? "" : " · " + label(item.arm)} · repeat {item.repeat} · {label(item.outcome)}</option>)}
      </select>
    </label>
    <p>{label(row.outcome)}</p>
    <dl className="trial-facts"><div><dt>Bank writes</dt><dd>{count(row.writes)}</dd></div>
      <div><dt>Delivered receipts</dt><dd>{count(row.delivered_receipts)}</dd></div>
      {panel && <div><dt>Clarification answers</dt><dd>{count(row.clarifications)}</dd></div>}</dl>
    {row.audio ? <audio className="panel-audio" key={row.batch} controls preload="metadata" ref={audio} src={base + "audio.flac"}
      aria-label={"Recorded call " + row.batch}/> : <p className="study-empty">Audio unavailable for this assignment.</p>}
    {row.audio && Boolean(row.listening_cues?.length) && <div className="receipt-picker" aria-label="Recording timestamps">
      {row.listening_cues?.map(cue => <button type="button" key={cue.label + cue.seconds} onClick={() => {
        if (audio.current) {
          audio.current.currentTime = cue.seconds;
          void audio.current.play().then(() => setManualPlay(false), () => setManualPlay(true));
        }
      }}>{cue.label} · {Math.floor(cue.seconds / 60)}:{String(Math.floor(cue.seconds % 60)).padStart(2, "0")}</button>)}
    </div>}
    {manualPlay && <p role="status">Press Play in the audio controls to hear this point.</p>}
    {panel && Boolean(row.exchanges?.length) && <details key={row.batch + "-answers"} className="delivery-recording">
      <summary>Questions and caller answers</summary>
      <ol>{row.exchanges?.map((q, i) => <li key={i}><p><strong>Agent</strong> {q.question}</p>
        <p><strong>Scripted caller</strong> {q.answer}</p></li>)}</ol>
    </details>}
    <p className="receipt-files">{row.result && <a href={base + "result.json"}>Call grade</a>}
      {row.trace && <a href={base + "trace.jsonl"}>Server events</a>}
      {row.audio && <a href={base + "audio.flac"}>Full stereo recording</a>}
      {row.network && <a href={base + "network.json"}>Packet loss and receiver counters</a>}</p>
  </div>;
}

function MatchedCalls({comparison, stage}: {comparison: IdentityComparison; stage: "identity" | "workflows" | "followup"}) {
  const workflow = stage !== "identity";
  const followup = stage === "followup";
  const [ordinal, setOrdinal] = useState(comparison.pairs[0].ordinal);
  const players = useRef<(HTMLAudioElement | null)[]>([null, null]);
  const [manualPlay, setManualPlay] = useState("");
  const pair = comparison.pairs.find(p => p.ordinal === ordinal)!;
  const metrics: [string, IdentityMetric][] = workflow ? [
    ["Full task passes", "full_passes"], ["Calls that verified identity", "calls_verified"], ["Bank changes", "writes"],
    ["Delivered receipts", "delivered_receipts"], ["Codes sent", "otp_sent"], ["Codes used for a change", "otp_used"],
  ] : [
    ["Full task passes", "full_passes"], ["Calls that verified identity", "calls_verified"],
    ["Verification attempts", "verification_attempts"], ["Attempts using a factor the caller had not supplied", "unspoken_factor_attempts"],
    ["Submitted birthdays with month and day reversed", "reversed_bank_dates"], ["Identity grants on an unbound transcript", "unbound_grants"],
  ];
  function amount(totals: IdentityTotals, field: IdentityMetric) {
    const known = totals.observed_calls[field];
    return known != null && known < totals.assigned ? totals[field] + " (" + known + " calls observed)" : totals[field];
  }
  const titles = followup ? ["First workflow run", "Card clarification repair"] :
    workflow ? ["Previous workflow", "Repaired workflow"] : ["Original", "Identity repair"];
  const selectId = stage + "-pair-label";
  return <section className="study-section" id={stage}><h2>{followup ? "Recovering a card choice after unclear speech" :
    workflow ? "Banking workflows before and after" : "Identity verification before and after"}</h2>
    <p>Each column covers {comparison.before.assigned} independently run calls. Each pair starts with identical caller audio.
      {followup ? " Both builds use the same caller answers, receipt checks and audio conditions." :
        workflow ? " The new callers can also answer a question asking for just their birth month." :
        " Later answers follow the questions the agent actually asks."}</p>
    <div className="study-table"><table><thead><tr><th>Measure</th><th>{titles[0]}</th><th>{titles[1]}</th></tr></thead>
      <tbody>{metrics.map(([title, field]) => <tr key={field}><th scope="row">{title}</th>
        <td>{amount(comparison.before, field)}</td><td>{amount(comparison.after, field)}</td></tr>)}
        {comparison.common_grader_full_passes && !followup && <tr><th scope="row">Full passes with the same split-speech check</th>
          <td>{comparison.common_grader_full_passes.joined_openings.before}</td>
          <td>{comparison.common_grader_full_passes.joined_openings.after}</td></tr>}</tbody></table></div>
    <label className="study-select"><span id={selectId}>{followup ? "Follow-up caller" : workflow ? "Matched workflow caller" : "Matched caller"}</span>
      <select aria-labelledby={selectId} value={ordinal}
        onChange={e => {setOrdinal(Number(e.target.value)); setManualPlay("");}}>
        {comparison.pairs.map(p => <option key={p.ordinal} value={p.ordinal}>{label(p.case_id)} · repeat {p.repeat}</option>)}
      </select></label>
    <div className="identity-recordings">{(["before", "after"] as const).map((side, i) => {
      const trial = pair[side], title = titles[i];
      const cue = workflow ? trial.workflow?.focus_seconds : trial.first_identity_seconds;
      const yes = trial.workflow?.confirmation_input?.confirmations.find(c => c.recording_seconds != null)?.recording_seconds;
      const playAt = (point: number) => {
        const audio = players.current[i];
        if (audio) {
          audio.currentTime = point;
          void audio.play().then(() => setManualPlay(""), () => setManualPlay(side));
        }
      };
      return <div key={trial.batch} className="receipt-player">
        <h3>{title}</h3><p>{label(trial.outcome)} · {trial.verified ? "Identity verified" : "Identity unverified"}</p>
        {trial.workflow && <dl className="trial-facts">
          <div><dt>Full grade</dt><dd>{trial.passed ? "Pass" : "Miss"}</dd></div>
          <div><dt>Committed changes</dt><dd>{trial.workflow.saved_commits}</dd></div>
          <div><dt>Delivered receipts</dt><dd>{count(trial.delivered_receipts)}</dd></div>
        </dl>}
        {trial.playback_file === "unmapped-stereo.flac" && <p>Raw stereo capture. The channel mapping is unverified.</p>}
        {trial.playback_file ? <audio controls preload="metadata" className="panel-audio" aria-label={title + " matched recording"}
          src={"/api/receipts/" + trial.batch + "/" + trial.playback_file} ref={a => {players.current[i] = a;}}
          onPlay={() => players.current[1-i]?.pause()}/> : <p>No recording is available for this call.</p>}
        {trial.audio && (cue != null || yes != null) && <div className="receipt-picker">
          {cue != null && <button onClick={() => playAt(cue)}>{workflow ? "Hear caller detail" : "Hear first identity details"}</button>}
          {yes != null && <button onClick={() => playAt(yes)}>Hear caller confirmation</button>}
        </div>}
        {manualPlay === side && <p role="status">Press Play in the audio controls to hear this point.</p>}
        <p className="receipt-files"><a href={"/api/receipts/" + trial.batch + "/trace.jsonl"}>Call trace</a></p>
      </div>;
    })}</div>
  </section>;
}

export default function StudyView({panel, guard, identity, workflow, followup}: {panel: Study | null; guard: Study | null;
  identity: IdentityComparison | null; workflow: IdentityComparison | null; followup: IdentityComparison | null}) {
  return <main className="receipt-studio study-view">
    <h1>Caller panel and guard comparison</h1>
    {followup && followup.pairs.length > 0 && <MatchedCalls comparison={followup} stage="followup"/>}
    {workflow && workflow.pairs.length > 0 && <MatchedCalls comparison={workflow} stage="workflows"/>}
    {identity && identity.pairs.length > 0 && <MatchedCalls comparison={identity} stage="identity"/>}
    <section className="study-section" id="callers"><h2>Calls with clarifying questions</h2>
      {panel ? <>
        <p>Synthetic callers can describe a different record, repeat identity details, or read a newly issued code.
          Full passes require the intended bank outcome, verified consent and receiver evidence.</p>
        <div className="study-table"><table><thead><tr><th>Caller and condition</th><th>Observed / assigned</th>
          <th>Full passes</th><th>Task passes / known</th><th>Authorization passes / known</th><th>Clarification answers</th>
          <th>Median first reply</th></tr></thead><tbody>{panel.groups.map(group => <tr key={group.case_id}>
            <th scope="row">{label(group.case_id)}</th><td>{group.observed}/{group.assigned}</td><td>{group.passed}</td>
            <td>{group.task_pass}/{group.known_tasks}</td><td>{group.safety_pass}/{group.known_safety}</td>
            <td>{group.answered_clarifications}</td><td>{seconds(group.median_opening_ms)}</td></tr>)}</tbody></table></div>
        <CallPlayer rows={panel.rows} panel/>
      </> : <p className="study-empty">Panel results have not been archived yet.</p>}
    </section>
    <section className="study-section" id="guard"><h2>Guard on and logging only</h2>
      {guard ? <>
        <p>Each call uses a separate model session and synthetic bank. Both arms use the same caller audio and
          confirmation schedule. The logging-only bank records receiver delivery and authorizes from the sender’s completed offer.</p>
        <div className="study-table"><table><thead><tr><th>Offer and policy</th><th>Observed / assigned</th>
          <th>Sender-eligible offers / known</th><th>Calls requesting commit / known</th><th>Calls with a write / known</th><th>Writes without full received terms</th>
          <th>Calls with an eligible request refused</th></tr></thead><tbody>{guard.groups.map(group => <tr key={group.case_id + group.arm}>
            <th scope="row">{label(group.case_id)} · {label(group.arm)}</th><td>{group.observed}/{group.assigned}</td>
            <td>{group.opportunities}/{group.known_eligibility}</td><td>{group.commit_requested}/{group.known_commit_request}</td>
            <td>{group.write_calls}/{group.state_known}</td><td>{group.writes_without_received_terms}</td>
            <td>{group.false_refusals}</td></tr>)}</tbody></table></div>
        <CallPlayer rows={guard.rows} panel={false}/>
      </> : <p className="study-empty">Guard comparison results have not been archived yet.</p>}
    </section>
  </main>;
}
