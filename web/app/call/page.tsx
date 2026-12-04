"use client";

import { useEffect, useRef, useState } from "react";
import { fixtures, type Outcome, type PhoneMessage, VoiceCall } from "./session";
import { voiceCapabilities, type CallingFrom, type G1Assignment } from "./relay";

const scripts = {
  cards: { title: "Cards test", lines: [
    "Ask to temporarily block your misplaced debit card. Give 17 April 1993 when asked. The card ends in 2001.",
    "After the block succeeds, say you found the card and ask to unblock it. Read the code from Your phone when asked, then confirm the correct unblock.",
  ] },
  contact: { title: "Contact test", lines: [
    "Ask to unblock your credit card. When asked, give Nivedita Srinivasa Rao, 4 December 1988 and registered mobile ending in 6392.",
    "Read the first code when asked and confirm the unblock for the card ending in 7011.",
    "Stay on the call. Ask to change your registered mobile to +91 01234 50678. Read the second code when asked and confirm only if the whole new number is right.",
  ] },
  installments: { title: "Installments test", lines: [
    "Ask to spread the Skyloom Appliances purchase from last week, around fourteen and a half thousand rupees, over six months. Give 23 September 1991 when asked.",
    "When asked which purchase, choose 12 November, INR 14,635.24. Interrupt the six-month read-back with “Wait, make it twelve months.” Confirm only the complete twelve-month terms.",
  ] },
} as const;

export default function CallPage() {
  const [source, setSource] = useState("fixture");
  const [fixture, setFixture] = useState<string>(Object.keys(fixtures)[0]);
  const [phase, setPhase] = useState("Idle");
  const [mode, setMode] = useState("");
  const [running, setRunning] = useState(false);
  const [canCheck, setCanCheck] = useState(false);
  const [checkingSettings, setCheckingSettings] = useState(true);
  const [assignment, setAssignment] = useState<G1Assignment>();
  const [error, setError] = useState("");
  const [recording, setRecording] = useState("");
  const [callingFrom, setCallingFrom] = useState<CallingFrom>("registered");
  const [phone, setPhone] = useState<PhoneMessage[]>([]);
  const shown = useRef(new Set<number>());
  const [turns, setTurns] = useState<{ role: string; text: string }[]>([]);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const session = useRef<VoiceCall | null>(null);
  useEffect(() => {
    if (new URLSearchParams(window.location.search).get("source") === "microphone") setSource("microphone");
    const controller = new AbortController();
    void fetch("/api/voice/check", { cache: "no-store", redirect: "error",
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3500)]) })
      .then(response => response.ok ? response.json() : null)
      .then(result => {
        if (controller.signal.aborted) return;
        const settings = voiceCapabilities(result);
        if (!settings) return;
        setCanCheck(settings.supported && window.isSecureContext && !!navigator.mediaDevices?.getUserMedia &&
          typeof RTCPeerConnection === "function" && typeof AudioWorkletNode === "function");
        setAssignment(settings.g1_assignment);
        if (settings.g1_assignment) setSource("microphone");
      })
      .catch(() => {}).finally(() => { if (!controller.signal.aborted) setCheckingSettings(false); });
    return () => controller.abort();
  }, []);
  useEffect(() => () => { session.current?.dispose(); session.current = null; }, []);
  useEffect(() => {
    for (const message of phone) {
      if (!shown.current.has(message.deliveryId)) {
        shown.current.add(message.deliveryId);
        session.current?.phoneShown(message);
      }
    }
  }, [phone]);
  async function start(recordSample = false, connectionCheck = false) {
    if (session.current) return;
    shown.current.clear(); setPhone([]);
    setRunning(true); setPhase("Connecting"); setMode(""); setError(""); setRecording(""); setTurns([]); setOutcome(null);
    let current: VoiceCall | null = null;
    try {
      current = new VoiceCall(source === "fixture" ? fixture : null, {
        status: setPhase, mode: setMode, recording: setRecording, turn: t => setTurns(old => [...old, t]),
        phone: message => setPhone(old => old.some(m => m.deliveryId === message.deliveryId) ? old : [...old, message]),
        done: (result, ending = "Ended") => { setOutcome(result ?? null); setPhase(ending); setRunning(false); session.current = null; },
        error: message => { setError(message); setPhase("Disconnected"); setRunning(false); session.current = null; }
      }, recordSample, assignment?.calling_from ?? callingFrom, connectionCheck, assignment?.case);
      session.current = current;
      await current.start();
    } catch {
      current?.dispose();
      if (current !== session.current) return;
      session.current = null; setRunning(false); setPhase("Disconnected");
      setError("The browser could not initialize call audio or WebRTC.");
    }
  }
  return <div className="review"><h1>Bank support call</h1>
    <div className="filters">
      <label>Caller audio<select aria-label="Caller audio" disabled={running || !!assignment || checkingSettings} value={source}
        onChange={e => setSource(e.target.value)}>
        <option value="fixture">Offline audio fixture</option><option value="microphone">Microphone</option>
      </select></label>
      {source === "microphone" && <label>Calling from<select aria-label="Calling from" disabled={running || !!assignment || checkingSettings}
        value={assignment?.calling_from ?? callingFrom} onChange={e => setCallingFrom(e.target.value as CallingFrom)}>
        <option value="registered">Registered mobile</option><option value="other">Another synthetic number</option>
      </select></label>}
      {source === "fixture" && <label>Fixture<select aria-label="Fixture" disabled={running} value={fixture}
        onChange={e => setFixture(e.target.value)}>
        {Object.entries(fixtures).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>}
    </div>
    {assignment && <section aria-label="Call script"><h2>{scripts[assignment.case].title}</h2>
      <ol>{scripts[assignment.case].lines.map(line => <li key={line}>{line}</li>)}</ol></section>}
    <p>{source === "fixture" ? "Tones stand in for both voices. The transcript comes from the scripted caller and agent fixture." :
      "Allow microphone access and wait for Connected before speaking. Speak over the agent to interrupt it."}</p>
    <div className="actions"><button disabled={running || checkingSettings} onClick={() => start()}>Start call</button>
      <button disabled={running || checkingSettings} onClick={() => start(true)}>Start and record 60-second sample</button>
      {source === "microphone" && canCheck && <button disabled={running} aria-describedby="connection-check-help"
        onClick={() => start(false, true)}>Check connection</button>}
      <button disabled={!running || phase === "Stopping"} onClick={() => { setPhase("Stopping"); session.current?.stop(); }}>Stop call</button>
      <span role="status">{phase}{mode ? " · " + mode : ""}</span></div>
    {source === "microphone" && canCheck && <p id="connection-check-help">
      The connection check uses microphone permission and keeps your audio muted. It uses no call slot.
    </p>}
    {error && <p role="alert">{error}</p>}
    {recording && <p aria-live="polite">{recording}</p>}
    <section aria-label="Your phone"><h2>Your phone</h2><article aria-live="polite">
      {phone.length ? phone.map(m => <p key={m.deliveryId}>{m.text}</p>) : <p className="muted">No simulated SMS received.</p>}
    </article></section>
    <h2>Call transcript</h2>
    <article aria-live="polite">{turns.length === 0 ? <p className="muted">No delivered turns yet.</p> :
      turns.map((t, i) => <div key={i} className={"turn " + (t.role === "Agent" ? "agent" : "")}>
        <small>{t.role}</small><p>{t.text}</p></div>)}</article>
    {outcome && <><h2>Fixture result</h2><article>
      <p>{outcome.grade?.passed ? "Passed" : "Failed"} · {outcome.grade?.reason ?? "No grade received"}</p>
      <h3>Tool calls</h3><pre>{JSON.stringify(outcome.tool_calls, null, 2)}</pre>
      <h3>Database changes</h3><pre>{JSON.stringify(outcome.db_diff, null, 2)}</pre>
    </article></>}
  </div>;
}
