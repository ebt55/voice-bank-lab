"use client";

import { useEffect, useRef, useState } from "react";

type Arm = "before" | "after";
const studies = {
  latency: {section: "latency-comparison", title: "Compare the wait for a reply", before: "workflow", after: "latency"},
  "luna-responses": {section: "luna-responses", title: "First GPT-6 Luna Responses calls", before: "latency", after: "luna-responses"},
  "luna-repair": {section: "luna-repair", title: "GPT-6 Luna after the workflow repair", before: "latency", after: "luna-repair"},
} as const;
type Study = keyof typeof studies;
type Turn = {source: string; reply?: string; listen_from_s?: number; listen_to_s?: number;
  caller_stop_to_first_reply_ms?: number; transcript_to_decision_ms?: number; consent_wait_ms?: number;
  model_requests?: number | null; provider_elapsed_ms?: number | null; issue?: string};
type Target = {action: string; args: Record<string, string | number>; requested_args: Record<string, string | number> | null;
  attribution: "model_record_id" | "model_unique_card_ending" | "runtime_resolved" | "original_arguments_unavailable"};
type Recording = {status: "passed" | "failed" | "incomplete" | "missing"; sha256: Record<string, string>;
  acquisition_passed: boolean | null; acquisition_failed_check?: string; writes: number | null; delivered_receipts: number | null;
  model_requests: number | null; model_id?: string; reasoning_effort?: string; provider_api?: string; turns: Turn[]; issues: string[];
  model_targets: Target[]; target_issues: string[]; outcome?: string; recognized_opening?: string;
  block_readback?: {independent_pcm_matches: boolean; right_pcm: {span_ms: number}; ack_span_ms: number}};
type Pair = {case: string; eligible: boolean; match_issues: string[]; before: Recording; after: Recording};
type Counts = {recorded: number; assigned: number; passed: number};
type Medians = {before: number | null; after: number | null; after_minus_before_ms: number | null};
export type LatencySummary = {schema: number; arms: {before: Counts; after: Counts}; pairs: Pair[];
  listening_example?: {available: boolean} | null;
  emi_medians: {assigned_pairs: number; matched_pairs: number; caller_stop_to_first_reply_ms: Medians; transcript_to_decision_ms: Medians}};

const arms: Arm[] = ["before", "after"];
const armNames = {before: "Earlier call", after: "New call"};
const statusNames = {passed: "Passed", failed: "Did not pass", incomplete: "Incomplete evidence", missing: "No recording archived"};
const cardTurns: [string, string][] = [["choose_card", "Request a card block"], ["suffix", "Choose the card ending in 9032"],
  ["yes", "Confirm the block"], ["found", "Request an unblock"], ["otp", "Speak the phone code"], ["unblock_yes", "Confirm the unblock"]];
const emiTurns: [string, string][] = [["twelve", "Request the installment plan"], ["yes", "Confirm the plan"]];
const title = (key: string) => key === "cards-otp" ? "C032 · Block and unblock a card" : "C018 · Installment call " + key.slice(-1);
const seconds = (ms?: number | null) => ms == null ? "Unmeasured" : (ms / 1000).toFixed(2) + " s";
const files = [["review-v2.json", "Updated failure review"], ["review.json", "Independent regrade"], ["result.json", "Acquisition grade"],
  ["trace.jsonl", "Server trace"], ["settlement.json", "Provider settlement"]];
const targetNames = {model_record_id: "Model supplied the record ID", model_unique_card_ending: "Model supplied the unique card ending",
  runtime_resolved: "Runtime resolved different model arguments", original_arguments_unavailable: "Original model target unavailable"};
const argumentText = (args: Target["requested_args"]) => args && Object.keys(args).length
  ? Object.entries(args).map(([k, v]) => k + " = " + v).join(", ") : "Unobserved";

function Playback({pair, stimulus, study}: {pair: Pair; stimulus: string; study: Study}) {
  const before = useRef<HTMLAudioElement>(null), after = useRef<HTMLAudioElement>(null);
  const limit = useRef<{arm: Arm; end: number; playNext: boolean} | null>(null);
  const frame = useRef(0);
  const [error, setError] = useState("");
  const refs = {before, after};
  const turns = {before: pair.before.turns.find(t => t.source === stimulus), after: pair.after.turns.find(t => t.source === stimulus)};
  useEffect(() => {
    const players = [before.current, after.current];
    return () => {
      cancelAnimationFrame(frame.current);
      limit.current = null;
      players.forEach(player => player?.pause());
    };
  }, []);

  function observe(arm: Arm) {
    const player = refs[arm].current, active = limit.current;
    if (!player || !active || active.arm !== arm) return;
    cancelAnimationFrame(frame.current);
    if (player.ended || player.currentTime >= active.end) {
      limit.current = null;
      player.pause();
      if (active.playNext) void playWindow("after");
    } else if (!player.paused) {
      frame.current = requestAnimationFrame(() => observe(arm));
    }
  }

  async function playWindow(arm: Arm, playNext = false) {
    const player = refs[arm].current, turn = turns[arm];
    if (!player || turn?.listen_from_s == null || turn.listen_to_s == null) return;
    refs[arm === "before" ? "after" : "before"].current?.pause();
    const selected = {arm, end: turn.listen_to_s, playNext};
    limit.current = selected;
    try {
      player.currentTime = turn.listen_from_s;
      await player.play();
      if (limit.current !== selected) return;
      setError("");
      observe(arm);
    } catch {
      if (limit.current !== selected) return;
      limit.current = null;
      setError("Playback could not start. Use the recording controls to listen.");
    }
  }

  const clarification = stimulus === "twelve" && ["purchase_clarification", "identity_clarification"].includes(pair.after.outcome ?? "");
  const partialBlock = pair.after.outcome === "blocked_without_unblock";
  return <>{(pair.eligible || clarification || partialBlock) && arms.every(arm => turns[arm]?.listen_from_s != null) &&
    <button type="button" className="latency-compare" onClick={() => playWindow("before", true)}>
      {clarification ? "Play offer, then clarification" : partialBlock ? "Play both recorded replies" : "Play earlier, then new"}</button>}
    {error && <p role="status">{error}</p>}
    <div className="study-split latency-pair">{arms.map(arm => {
      const call = pair[arm], turn = turns[arm];
      const prefix = "/api/receipts/" + studies[study][arm] + "-" + pair.case + "/";
      return <article className="study-replay" key={arm} data-arm={arm}>
        <h3>{armNames[arm]}</h3>
        <p className="study-value">{seconds(turn?.caller_stop_to_first_reply_ms)}</p>
        <p className="study-value-label">{clarification && arm === "after" ? "Caller stop to clarification" : "Caller stop to first audible reply"}</p>
        {call.sha256["audio.flac"] && <><audio controls preload="metadata" ref={refs[arm]} src={prefix + "audio.flac"}
          aria-label={armNames[arm] + " full recording"}
          onPlay={event => {
            for (const other of document.querySelectorAll<HTMLAudioElement>(".latency-study audio")) {
              if (other !== event.currentTarget) other.pause();
            }
            if (limit.current?.arm !== arm) limit.current = null;
          }} onPlaying={() => observe(arm)} onEnded={() => observe(arm)}/>
          <div className="receipt-files">{turn?.listen_from_s != null &&
            <button type="button" onClick={() => playWindow(arm)}>Play this wait</button>}
            <a href={prefix + "audio.flac"}>Full recording (FLAC)</a></div></>}
        {turn?.reply && <p className="latency-reply">“{turn.reply}”</p>}
        {stimulus === "twelve" && call.recognized_opening && <details><summary>What speech recognition heard</summary>
          <p>{call.recognized_opening}</p></details>}
        {turn?.issue && <p>Timing unavailable. {turn.issue}</p>}
        <dl className="trial-facts">
          <div><dt>Final transcript to decision</dt><dd>{seconds(turn?.transcript_to_decision_ms)}</dd></div>
          <div><dt>Model requests, full call</dt><dd>{call.model_requests ?? "Unobserved"}</dd></div>
          {turn?.model_requests != null && <div><dt>Model requests, this turn</dt><dd>{turn.model_requests}</dd></div>}
          {turn?.provider_elapsed_ms != null && <div><dt>Time in model requests</dt><dd>{seconds(turn.provider_elapsed_ms)}</dd></div>}
          {Boolean(turn?.consent_wait_ms) && <div><dt>Included consent wait</dt><dd>{seconds(turn?.consent_wait_ms)}</dd></div>}
          <div><dt>Bank writes</dt><dd>{call.writes ?? "Unobserved"}</dd></div>
          <div><dt>Delivered receipts</dt><dd>{call.delivered_receipts ?? "Unobserved"}</dd></div>
        </dl>
        <p className="trial-status" data-result={call.status === "passed"}>{statusNames[call.status]}</p>
        {call.model_id && <p className="study-footnote">{call.model_id} · {call.reasoning_effort} effort{call.provider_api === "responses" && " · Responses API"}</p>}
        {(call.model_targets.length > 0 || call.target_issues.length > 0) &&
          <details className="delivery-recording"><summary>Model and bank targets</summary>
            {call.model_targets.map(target => <p key={target.action}><strong>{target.action}</strong> · {targetNames[target.attribution]}.<br/>
              Model arguments · {argumentText(target.requested_args)}<br/>Bank arguments · {argumentText(target.args)}</p>)}
            {call.target_issues.map(issue => <p key={issue}>{issue}</p>)}
          </details>}
        {call.acquisition_passed === false && !call.sha256["review-v2.json"] && !call.issues.includes(call.acquisition_failed_check ?? "") &&
          <p>Acquisition grade did not pass. {call.acquisition_failed_check}</p>}
        {call.issues.map(issue => <p key={issue}>{issue}</p>)}
        {call.block_readback?.independent_pcm_matches === false && <p>The browser acknowledged {seconds(call.block_readback.ack_span_ms)} of block terms.
          {" "}The independent recording measured {seconds(call.block_readback.right_pcm.span_ms)}, outside the agreement threshold.</p>}
        {files.some(([name]) => call.sha256[name]) && <p className="receipt-files">{files.filter(([name]) => call.sha256[name]).map(([name, label]) =>
          <a key={name} href={prefix + name}>{name === "review.json" && call.sha256["review-v2.json"] ? "Previous review" : label}</a>)}</p>}
      </article>;
    })}</div></>;
}

function CallPair({pair, study}: {pair: Pair; study: Study}) {
  const choices = pair.case === "cards-otp" ? cardTurns : emiTurns;
  const [stimulus, setStimulus] = useState(choices[0][0]);
  return <div data-pair={pair.case}>
    <label className="study-select">Caller turn<select value={stimulus} onChange={event => setStimulus(event.target.value)}>
      {choices.map(([key, label]) => <option value={key} key={key}>{label}</option>)}</select></label>
    {!pair.eligible && <p className="study-footnote">This pair is outside the matched timing comparison.
      {pair.before.status !== "missing" && pair.after.status !== "missing" && " " + pair.match_issues.join(". ")}</p>}
    <Playback pair={pair} stimulus={stimulus} study={study} key={stimulus}/>
    {pair.case === "cards-otp" && pair.before.status === "passed" && pair.after.status === "passed" &&
      <p>Both calls verified the block in an intermediate SQLite snapshot. Each unblock used the issued phone code and a fresh confirmation before the second write.</p>}
  </div>;
}

export default function LatencyComparison({report, study = "latency"}: {report: LatencySummary; study?: Study}) {
  const [key, setKey] = useState("emi-1");
  const pair = report.pairs.find(p => p.case === key);
  const {emi_medians: emi, arms: counts} = report;
  const section = studies[study].section, source = "/api/receipts/" + study + "-study/";
  return <section className="study-section latency-study" id={section} aria-labelledby={section + "-heading"}>
    <h2 id={section + "-heading"}>{studies[study].title}</h2>
    {study !== "latency" && <p>Compare each Luna call with the GPT-5.4 nano recording of the same caller and bank task.
      {study === "luna-repair" && <> <a href="#luna-responses">Hear the initial Luna attempts</a>.</>}</p>}
    <p>Hear the last second of the caller’s speech, the full pause and the first two seconds of the reply on the original stereo recording.</p>
    <div className="study-metrics">
      <div><span>Earlier installment median</span><strong>{seconds(emi.caller_stop_to_first_reply_ms.before)}</strong></div>
      <div><span>New installment median</span><strong>{seconds(emi.caller_stop_to_first_reply_ms.after)}</strong></div>
      <div><span>Matched installment pairs</span><strong>{emi.matched_pairs} / {emi.assigned_pairs}</strong></div>
    </div>
    <p>Earlier calls recorded {counts.before.recorded}/{counts.before.assigned}, passed {counts.before.passed}/{counts.before.assigned}.
      {" "}New calls recorded {counts.after.recorded}/{counts.after.assigned}, passed {counts.after.passed}/{counts.after.assigned}.</p>
    {emi.matched_pairs === 0 && report.pairs.filter(p => p.case.startsWith("emi-") && p.after.outcome?.endsWith("clarification")).length === emi.assigned_pairs &&
      <p>All three installment calls ended with a clarification. Select a repeat to hear the earlier offer and what the caller heard on Luna.</p>}
    <label className="study-select">Choose a matched call<select value={key} onChange={event => setKey(event.target.value)}>
      {report.pairs.map(p => <option key={p.case} value={p.case}>{title(p.case)}</option>)}</select></label>
    {pair && <CallPair pair={pair} study={study} key={key}/>}
    <p className="study-footnote">The browser measures both audio channels in 10 ms windows. The server measures its own interval from the final transcript to the completed decision, including tool work and any consent wait. These recordings use synthetic callers on one PC.</p>
    <p className="receipt-files"><a href={source + "summary.json"}>Download paired measurements and source hashes</a></p>
    {report.listening_example?.available && <p className="receipt-files"><a href={source + "listen-emi-2.wav"}>
      Paired installment opening (WAV)</a> · Repeat 2, earlier then new, with one second of silence between the excerpts.</p>}
  </section>;
}
