"use client";

import { useRef, useState } from "react";
import { list, type Api, type Row } from "@/lib/api";
import { Empty, ErrorBox, Json, ResourceStatus, plural, segment, time, useAction, useResource } from "@/components/common";

const KINDS = [["", "All kinds"], ["model", "Agent model calls"], ["tool", "Agent tool calls"], ["gateway", "Gateway calls"], ["embedding", "Embeddings"], ["request", "API requests"]];
const PAGE = 50;

function summary(trace: Row) {
  return [
    typeof trace.latency_ms === "number" ? `${trace.latency_ms.toFixed(0)} ms` : "",
    typeof trace.tokens === "number" && trace.tokens ? plural(trace.tokens, "token") : "",
    typeof trace.cost === "number" && trace.cost ? `$${trace.cost.toFixed(4)}` : "",
    time(trace.created_at),
    trace.run_id ? `run ${String(trace.run_id)}` : "",
  ].filter(Boolean).join(" · ");
}

export function Traces({ api, runId = "" }: { api: Api; runId?: string }) {
  const [filter, setFilter] = useState({ run: runId, kind: "" });
  const [draft, setDraft] = useState(runId);
  const [older, setOlder] = useState<Row[]>([]);
  const [done, setDone] = useState(false);
  const generation = useRef(0);
  const action = useAction();
  const query = new URLSearchParams([...Object.entries({ run_id: filter.run, kind: filter.kind }).filter(([, value]) => value), ["limit", String(PAGE)]]).toString();
  const first = useResource(api, `/v1/traces?${query}`);
  const traces = [...first.rows, ...older];
  const more = !done && first.rows.length === PAGE;
  const kindLabel = filter.kind ? KINDS.find(([value]) => value === filter.kind)?.[1] : "";

  function reset() { generation.current += 1; setOlder([]); setDone(false); action.setError(""); }
  function apply(next: typeof filter) { reset(); setFilter(next); }
  function loadMore() {
    const request = generation.current;
    const before = traces.at(-1)?.id;
    void action.perform(async () => {
      try {
        const page = list(await api.request(`/v1/traces?${query}&before=${segment(before)}`));
        if (request !== generation.current) return;
        setOlder(current => [...current, ...page]); setDone(page.length < PAGE);
      } catch (error) {
        if (request === generation.current) throw error;
      }
    });
  }
  return <div className="panel padded">
    <div className="section-heading"><h2>Execution traces</h2><button disabled={first.loading} onClick={() => { reset(); void first.refresh(); }}>Refresh ↻</button></div>
    <form className="filters" onSubmit={e => { e.preventDefault(); apply({ ...filter, run: draft.trim() }); }}>
      <label>Run ID<input value={draft} onChange={e => setDraft(e.target.value)} placeholder="All runs" /></label>
      <label>Kind<select value={filter.kind} onChange={e => apply({ ...filter, kind: e.target.value })}>{KINDS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <button>Apply filter</button>
      {(filter.run || filter.kind) && <button type="button" className="subtle" onClick={() => { apply({ run: "", kind: "" }); setDraft(""); }}>Clear</button>}
    </form>
    <p className="muted">Showing spans{kindLabel ? ` (${kindLabel})` : ""}{filter.run ? ` for run ${filter.run}` : ""}, newest first. Every authenticated API call records a request span.</p>
    <ResourceStatus {...first} /><ErrorBox error={action.error} />
    {!first.loading && !first.error && !traces.length && <Empty title="Nothing to trace. Yet." detail="Run a model or agent to see its execution history here." />}
    {traces.map((trace, i) => <details className="trace" key={String(trace.id || i)}>
      <summary><span className="badge">{String(trace.kind || "span")}</span><strong>{String(trace.name || trace.id || `Trace ${i + 1}`)}</strong><small>{summary(trace)}</small></summary>
      <Json value={trace} />
    </details>)}
    {(more || older.length > 0) && <div className="actions"><span className="muted">Showing {plural(traces.length, "span")}.</span>{more && <button disabled={action.busy || first.loading} onClick={loadMore}>{action.busy ? "Loading…" : "Load older spans"}</button>}</div>}
  </div>;
}
