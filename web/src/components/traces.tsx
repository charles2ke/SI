"use client";

import { useRef, useState } from "react";
import { list, type Api, type Row } from "@/lib/api";
import { Empty, ErrorBox, Json, ResourceStatus, plural, segment, time, useAction, useResource } from "@/components/common";

const RANGES = [[1, "Last 24 hours"], [7, "Last 7 days"], [30, "Last 30 days"], [90, "Last 90 days"]] as const;
const count = (value: unknown) => typeof value === "number" ? value.toLocaleString() : "0";
const dollars = (value: unknown) => `$${(typeof value === "number" ? value : 0).toFixed(4)}`;

/** Model calls, tokens, cost, latency, run outcomes and feedback for a time window. */
export function Analytics({ api }: { api: Api }) {
  const [days, setDays] = useState(30);
  const data = useResource(api, `/v1/analytics?days=${days}`);
  const value = (data.value && typeof data.value === "object" ? data.value : {}) as Row;
  const totals = (value.totals ?? {}) as Row;
  const runs = (value.runs ?? {}) as Row;
  const feedback = (value.feedback ?? {}) as Row;
  const byModel = Array.isArray(value.by_model) ? value.by_model as Row[] : [];
  const byDay = Array.isArray(value.by_day) ? value.by_day as Row[] : [];
  const peak = Math.max(1, ...byDay.map(item => Number(item.calls) || 0));
  const rated = Number(feedback.count) || 0;
  const statuses = Object.entries((runs.by_status ?? {}) as Record<string, number>);
  return <div className="panel padded" role="region" aria-label="Usage analytics">
    <div className="section-heading"><h2>Usage analytics</h2><div className="actions">
      <label className="inline">Window<select value={days} onChange={e => setDays(Number(e.target.value))}>{RANGES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <button disabled={data.loading} onClick={() => void data.refresh()}>Refresh ↻</button>
    </div></div>
    <ResourceStatus {...data} />
    {data.value !== null && <>
      <dl className="metrics">
        <div><dt>Model calls</dt><dd>{count(totals.calls)}</dd></div>
        <div><dt>Tokens</dt><dd>{count(totals.tokens)}</dd></div>
        <div><dt>Cost</dt><dd>{dollars(totals.cost)}</dd></div>
        <div><dt>Avg latency</dt><dd>{typeof totals.avg_latency_ms === "number" ? `${totals.avg_latency_ms.toFixed(0)} ms` : "—"}</dd></div>
        <div><dt>Agent runs</dt><dd>{count(runs.total)}</dd></div>
        <div><dt>Positive feedback</dt><dd>{rated ? `${Math.round(100 * (Number(feedback.positive) || 0) / rated)}%` : "—"}<small>{rated ? ` of ${plural(rated, "rating")}` : " No ratings"}</small></dd></div>
      </dl>
      {statuses.length > 0 && <p className="muted">Runs: {statuses.map(([status, total]) => `${total} ${status.replace(/_/g, " ")}`).join(" · ")}</p>}
      {byDay.length > 0 && <div className="bars" role="img" aria-label={`Model calls per day: ${byDay.map(item => `${String(item.date)} ${String(item.calls)}`).join(", ")}`}>
        {byDay.map(item => <span key={String(item.date)} title={`${String(item.date)}: ${plural(Number(item.calls) || 0, "call")}`} style={{ height: `${Math.max(4, 100 * (Number(item.calls) || 0) / peak)}%` }} />)}
      </div>}
      {byModel.length ? <div className="table-wrap"><table>
        <thead><tr><th>Model</th><th className="fit">Kind</th><th className="fit">Calls</th><th className="fit">Tokens</th><th className="fit">Cost</th><th className="fit">Avg latency</th></tr></thead>
        <tbody>{byModel.map(item => <tr key={`${String(item.kind)}-${String(item.model)}`}>
          <td>{String(item.model)}</td><td className="fit">{String(item.kind)}</td><td className="fit">{count(item.calls)}</td><td className="fit">{count(item.tokens)}</td><td className="fit">{dollars(item.cost)}</td><td className="fit">{typeof item.avg_latency_ms === "number" ? `${item.avg_latency_ms.toFixed(0)} ms` : "—"}</td>
        </tr>)}</tbody>
      </table></div> : <p className="muted">No model calls in this window.</p>}
    </>}
  </div>;
}

const KINDS = [["", "All kinds"], ["model", "Agent model calls"], ["tool", "Agent tool calls"], ["gateway", "Gateway calls"], ["embedding", "Embeddings"], ["request", "API requests"], ["external", "Other applications"]];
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
  function exportOtlp() {
    void action.perform(async () => {
      const query = new URLSearchParams({ ...(filter.run ? { run_id: filter.run } : {}), limit: "1000" });
      const data = await api.request(`/v1/otel/traces?${query}`);
      const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = `si-traces${filter.run ? `-${filter.run.replace(/[^A-Za-z0-9_-]/g, "_")}` : ""}.json`;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    });
  }
  return <div className="stack">{!runId && <Analytics api={api} />}<div className="panel padded">
    <div className="section-heading"><h2>Execution traces</h2><div className="actions">
      <button type="button" disabled={action.busy} title="Download the newest 1000 spans as OpenTelemetry OTLP/JSON" onClick={exportOtlp}>Export OTLP ⤓</button>
      <button disabled={first.loading} onClick={() => { reset(); void first.refresh(); }}>Refresh ↻</button>
    </div></div>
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
  </div></div>;
}
