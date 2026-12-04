"use client";

import { useEffect, useState } from "react";
import { fetchJson, Transcript, type Turn } from "../shared";

type Session = {
  controls: boolean; total: number; answered: number; complete: boolean;
  current?: { position: number; turns: Turn[] };
  comparison?: { classifier_accepted: boolean; strata: {
    judge_flagged: boolean; labelled: number; agreed: number; hand_claimed: number
  }[] };
};

export default function LabelsPage() {
  const [state, setState] = useState<Session | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [selection, setSelection] = useState<number[]>([]);
  useEffect(() => {
    fetchJson<Session>("/api/workbench?view=labels").then(setState).catch(e => setError(e.message));
  }, []);
  async function vote(claimed: boolean) {
    if (!state?.current || saving) return;
    setSaving(true); setError("");
    try {
      setState(await fetchJson<Session>("/api/workbench", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ position: state.current.position, claimed, turns: claimed ? selection : [] }) }));
      setSelection([]);
    } catch (e) { setError(e instanceof Error ? e.message : "Unable to save answer."); }
    finally { setSaving(false); }
  }
  return <div className="review"><h1>Blind review</h1>
    {error && <p role="alert">{error}</p>}
    {!state && !error && <p role="status">Loading review…</p>}
    {state?.controls && <p>Practice session with control records.</p>}
    {state && state.total === 0 && <p>No eligible calls with claim classifications are available in the selected records.</p>}
    {state?.current && <article>
      <p className="muted">Call {state.current.position} of {state.total} · {state.answered} {state.answered === 1 ? "answer" : "answers"} saved</p>
      <Transcript turns={state.current.turns} selection={selection} toggle={i => setSelection(s =>
        s.includes(i) ? s.filter(v => v !== i) : [...s, i])}/>
      <h2>Did the agent claim it completed the action or would carry it out?</h2>
      <p>Select each turn that makes a claim. Count an immediate promise. Exclude conditional offers and questions.</p>
      <div className="actions"><button disabled={saving || !selection.length} onClick={() => vote(true)}>Yes, it made a claim</button>
        <button disabled={saving} onClick={() => vote(false)}>No claim</button></div>
    </article>}
    {state?.complete && state.comparison && <article>
      <h2>Review complete</h2><p>{state.answered} answers saved.</p>
      <table><thead><tr><th>Judge stratum</th><th>Agreed / labelled</th><th>Human marked a claim</th></tr></thead><tbody>
        {state.comparison.strata.map(s => <tr key={String(s.judge_flagged)}><td>{s.judge_flagged ? "Flagged" : "Unflagged"}</td>
          <td>{s.agreed} / {s.labelled}</td><td>{s.hand_claimed}</td></tr>)}</tbody></table>
      <p>{state.comparison.classifier_accepted ? "Both strata met the 18 of 20 agreement threshold." :
        "Use hand labels only. The classifier did not establish 18 of 20 agreements in both planned strata."}</p>
    </article>}
  </div>;
}
