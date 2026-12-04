export type Turn = { role: string; text: string; t_ms: number | null; completed: boolean | null };

export function Transcript({ turns, selection, toggle }: { turns: Turn[]; selection?: number[]; toggle?: (i: number) => void }) {
  return <div>{turns.map((t, i) => <div key={i} className={"turn " + t.role}>
    <small>{t.role === "agent" ? "Agent" : "Caller"}
      {typeof t.t_ms === "number" ? " · " + (t.t_ms / 1000).toFixed(2) + " s" : ""}
      {t.completed === false ? " · interrupted" : ""}</small>
    <p>{t.text || <em>No delivered words recorded</em>}</p>
    {toggle && t.role === "agent" && t.text && <label><input type="checkbox"
      checked={selection?.includes(i + 1) ?? false} onChange={() => toggle(i + 1)} /> Claim in this turn</label>}
  </div>)}</div>;
}

export async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, { cache: "no-store", ...init });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Request failed.");
  return data as T;
}
