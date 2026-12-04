"use client";

import { useEffect, useState } from "react";
import { fetchJson, Transcript, type Turn } from "../shared";

type Row = {
  call_id: string; scenario_id: string; agent_version: string; split: string; condition: string;
  origin: string; purpose: string; repeat: number; group: string; type: string; transport: string;
  passed: boolean | null; status: string; cap_reason: string | null; desync: boolean; failures: string[];
};
type Detail = Row & { turns: Turn[]; tool_calls: unknown[]; db_diff: unknown; reason: string;
  latencies: unknown[]; model_id: string; source: string; audio: boolean };
const fields = ["agent_version", "split", "condition", "status", "failure", "origin", "purpose"] as const;
type Field = typeof fields[number];
const names: Record<Field, string> = { agent_version: "Version", split: "Split", condition: "Condition",
  failure: "Failed check", status: "Result", origin: "Origin", purpose: "Purpose" };

export default function ReportPage() {
  const [rows, setRows] = useState<Row[] | null>(null);
  const [selected, select] = useState<string | null>(null);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [error, setError] = useState("");
  const [filters, setFilters] = useState<Partial<Record<Field, string>>>({});
  const [page, setPage] = useState(0);
  useEffect(() => {
    fetchJson<Row[]>("/api/workbench?view=list").then(setRows).catch(e => setError(e.message));
  }, []);
  useEffect(() => {
    let active = true;
    if (selected) {
      setDetail(null);
      fetchJson<Detail>("/api/workbench?view=call&id=" + encodeURIComponent(selected))
        .then(d => { if (active) setDetail(d); }).catch(e => { if (active) setError(e.message); });
    }
    return () => { active = false; };
  }, [selected]);
  const filtered = (rows ?? []).filter(r => fields.every(f => !filters[f] ||
    (f === "failure" ? r.failures.includes(filters[f]!) : r[f] === filters[f])));
  const pages = Math.max(1, Math.ceil(filtered.length / 25));
  return <>
    <h1>Call records</h1>
    {error && <p role="alert">{error}</p>}
    {!rows && !error && <p role="status">Loading records…</p>}
    {rows && <>
      <div className="filters">{fields.map(f => <label key={f}>{names[f]}
        <select aria-label={names[f]} value={filters[f] ?? ""} onChange={e => {
          setFilters({ ...filters, [f]: e.target.value }); setPage(0); select(null); setDetail(null);
        }}><option value="">All</option>
          {Array.from(new Set(rows.flatMap(r => f === "failure" ? r.failures : [r[f]])))
            .filter(Boolean).sort().map(v => <option key={v}>{v}</option>)}
        </select></label>)}</div>
      <p className="muted">{filtered.length} matching records</p>
      {rows.length === 0 && <p>No call records yet. Run the offline controls or select a completed run directory.</p>}
      {filtered.length > 0 && <div className="columns"><div className="scroll">
        <table><thead><tr><th>Scenario / call</th><th>Version</th><th>Condition</th><th>Repeat</th><th>Result</th></tr></thead>
          <tbody>{filtered.slice(page * 25, (page + 1) * 25).map(r => <tr key={r.call_id}>
            <td><button onClick={() => select(r.call_id)} aria-pressed={r.call_id === selected}>
              {r.scenario_id}</button><br/><small>{r.call_id}</small></td>
            <td>{r.agent_version}<br/><small>{r.split}</small></td><td>{r.condition}<br/><small>{r.origin} / {r.purpose}</small></td>
            <td>{r.repeat}</td><td>{r.status}{r.desync && <small> · Caller desync</small>}</td>
          </tr>)}</tbody></table>
        {pages > 1 && <p className="actions"><button disabled={page === 0} onClick={() => setPage(page - 1)}>Previous</button>
          <span>Page {page + 1} of {pages}</span><button disabled={page + 1 >= pages} onClick={() => setPage(page + 1)}>Next</button></p>}
      </div><aside aria-live="polite">{detail ? <>
        <h2>{detail.scenario_id}</h2><p>{detail.status} · {detail.cap_reason || detail.reason}{detail.desync && " · Caller desync"}</p>
        <p className="muted">{detail.call_id}<br/>{detail.source}<br/>{detail.model_id} · {detail.transport}</p>
        {detail.audio && <audio controls preload="none" src={"/api/workbench?view=audio&id=" + encodeURIComponent(detail.call_id)} />}
        <h3>{detail.condition === "text" ? "Delivered text" : "Played transcript"}</h3><Transcript turns={detail.turns}/>
        <h3>Tool calls</h3><pre>{JSON.stringify(detail.tool_calls, null, 2)}</pre>
        <h3>Database changes</h3><pre>{JSON.stringify(detail.db_diff, null, 2)}</pre>
        {detail.latencies.length > 0 && <details><summary>Timing evidence</summary><pre>{JSON.stringify(detail.latencies, null, 2)}</pre></details>}
      </> : <p>{selected ? "Loading call…" : "Select a call to inspect its transcript, tool calls and state changes."}</p>}</aside></div>}
    </>}
  </>;
}
