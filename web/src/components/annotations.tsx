"use client";

import { useState } from "react";
import { ApiError, type Api, type Row } from "@/lib/api";
import { ConfirmButton, ErrorBox, Notice, ResourceStatus, StatusBadge, clip, plural, score as formatScore, segment, time, useAction, useResource } from "@/components/common";

const STATUSES = [["", "All items"], ["pending", "Pending"], ["done", "Reviewed"], ["skipped", "Skipped"]] as const;
const counts = (queue: Row | undefined) => (queue?.counts && typeof queue.counts === "object" ? queue.counts : {}) as { pending?: number; done?: number; skipped?: number };
const ids = (value: string) => [...new Set(value.split(/[\s,]+/).map(item => item.trim()).filter(Boolean))];

/** One-line queue progress, such as "3 pending · 5 reviewed · 1 skipped". */
export function progress(queue: Row | undefined) {
  const { pending = 0, done = 0, skipped = 0 } = counts(queue);
  return `${pending} pending · ${done} reviewed · ${skipped} skipped`;
}

export function Annotations({ api }: { api: Api }) {
  const queues = useResource(api, "/v1/annotation-queues");
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const action = useAction();
  const queue = queues.rows.find(row => String(row.id) === id) ?? (id ? undefined : queues.rows[0]);
  const queueId = queue ? String(queue.id) : "";

  function create() {
    void action.perform(async () => {
      const created = await api.request("/v1/annotation-queues", { method: "POST", body: JSON.stringify({ name: name.trim(), description: description.trim() }) }) as Row;
      setName(""); setDescription(""); setId(String(created.id));
      await queues.refresh();
      return `Created queue ${String(created.name)}.`;
    });
  }
  function remove(target: Row) {
    void action.perform(async () => {
      await api.request(`/v1/annotation-queues/${segment(target.id)}`, { method: "DELETE" });
      setId("");
      await queues.refresh();
      return `Deleted queue ${String(target.name)}.`;
    });
  }

  return <div className="split">
    <div className="stack">
      <div className="panel">
        <div className="panel-heading"><h2>Annotation queues</h2><button disabled={queues.loading} onClick={() => void queues.refresh()}>Refresh ↻</button></div>
        <ResourceStatus {...queues} />
        {!queues.loading && !queues.error && !queues.rows.length && <p className="padded muted">No queues yet. Create one, then add runs to review.</p>}
        {queues.rows.map(row => <button key={String(row.id)} aria-current={row.id === queueId ? "true" : undefined} className={`list-item ${row.id === queueId ? "selected" : ""}`} onClick={() => setId(String(row.id))}><strong>{String(row.name)}</strong><small>{progress(row)}</small></button>)}
      </div>
      <form className="panel padded" aria-label="New queue" onSubmit={e => { e.preventDefault(); create(); }}>
        <h2>New queue</h2>
        <ErrorBox error={action.error} /><Notice notice={action.notice} />
        <label>Queue name<input required maxLength={200} value={name} onChange={e => setName(e.target.value)} placeholder="Support answers – weekly review" /></label>
        <label>Description <small>Optional. Tell reviewers what to look for.</small><textarea rows={2} maxLength={10000} value={description} onChange={e => setDescription(e.target.value)} /></label>
        <button className="primary" disabled={action.busy || !name.trim()}>Create queue</button>
      </form>
    </div>
    {queue ? <Queue key={queueId} api={api} queue={queue} busy={action.busy} onChange={queues.refresh} onDelete={() => remove(queue)} />
      : <div className="panel padded"><h2>Review runs</h2><p className="muted">{queues.loading ? "Loading queues…" : "Select or create a queue to start reviewing."}</p></div>}
  </div>;
}

function Queue({ api, queue, busy, onChange, onDelete }: { api: Api; queue: Row; busy: boolean; onChange: () => Promise<void>; onDelete: () => void }) {
  const base = `/v1/annotation-queues/${segment(queue.id)}`;
  const [filter, setFilter] = useState("");
  const next = useResource(api, `${base}/next`);
  const items = useResource(api, `${base}/items${filter ? `?status=${filter}` : ""}`);
  const [runIds, setRunIds] = useState("");
  const action = useAction();
  const review = useAction();
  const current = next.value && typeof next.value === "object" ? (next.value as Row).item as Row | null : null;

  async function reload() { await Promise.all([next.refresh(), items.refresh(), onChange()]); }
  function enqueue() {
    void action.perform(async () => {
      const result = await api.request(`${base}/items`, { method: "POST", body: JSON.stringify({ run_ids: ids(runIds) }) }) as Row;
      setRunIds("");
      await reload();
      const skipped = Number(result.skipped) || 0;
      return `Added ${plural(Number(result.added) || 0, "run")}${skipped ? `; ${skipped} already queued` : ""}.`;
    });
  }

  return <div className="stack">
    <section className="panel padded" aria-label="Review">
      <div className="section-heading">
        <div><h2>{String(queue.name)}</h2><small>{progress(queue)}</small></div>
        <ConfirmButton key={String(queue.id)} label="Delete queue" confirm="Delete queue and its items" disabled={busy} onConfirm={onDelete} />
      </div>
      {typeof queue.description === "string" && queue.description && <p className="muted">{queue.description}</p>}
      <ResourceStatus {...next} />
      <ErrorBox error={review.error} />
      {next.value !== null && (current ? <Review key={String(current.id)} api={api} action={review} base={base} item={current} pending={Number((next.value as Row).pending) || 0} onDone={reload} />
        : <><Notice notice={review.notice} /><p className="muted">Nothing left to review. Add runs below to keep going.</p></>)}
    </section>
    <section className="panel padded" aria-label="Queue items">
      <h2>Add runs</h2>
      <ErrorBox error={action.error} /><Notice notice={action.notice} />
      <form className="filters" onSubmit={e => { e.preventDefault(); enqueue(); }}>
        <label>Run IDs <small>Separate several with commas, spaces, or new lines. Runs can also be queued from the Agents tab.</small><textarea required rows={3} value={runIds} onChange={e => setRunIds(e.target.value)} placeholder="run-…" /></label>
        <button disabled={action.busy || !ids(runIds).length}>Add to queue</button>
      </form>
      <div className="section-heading run-section">
        <h3>Items</h3>
        <label className="inline">Show<select value={filter} onChange={e => setFilter(e.target.value)}>{STATUSES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      </div>
      <ResourceStatus {...items} />
      {!items.loading && !items.error && !items.rows.length && <p className="muted">No items{filter ? " with this status" : ""}.</p>}
      {items.rows.length > 0 && <div className="table-wrap"><table>
        <thead><tr><th>Run</th><th className="fit">Status</th><th className="fit">Score</th><th>Comment</th></tr></thead>
        <tbody>{items.rows.map(item => { const run = (item.run ?? {}) as Row; return <tr key={String(item.id)}>
          <td className="words">{clip(run.input, 120)}<small><code>{String(item.run_id)}</code></small></td>
          <td className="fit"><StatusBadge status={item.status === "done" ? "reviewed" : item.status} /></td>
          <td className="fit">{formatScore(item.score)}</td>
          <td>{typeof item.comment === "string" && item.comment ? item.comment : <span className="muted">—</span>}</td>
        </tr>; })}</tbody>
      </table></div>}
    </section>
  </div>;
}

function Review({ api, action, base, item, pending, onDone }: { api: Api; action: ReturnType<typeof useAction>; base: string; item: Row; pending: number; onDone: () => Promise<void> }) {
  const run = (item.run ?? {}) as Row;
  const [comment, setComment] = useState("");
  const [custom, setCustom] = useState("");
  function submit(body: Row, message: string) {
    void action.perform(async () => {
      const note = comment.trim();
      try {
        await api.request(`${base}/items/${segment(item.id)}`, { method: "POST", body: JSON.stringify({ ...body, ...(note ? { comment: note } : {}) }) });
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) await onDone();
        throw error;
      }
      await onDone();
      return message;
    });
  }
  const score = (value: number) => submit({ score: value }, `Scored ${value.toFixed(2)}.`);
  return <section className="run-section review" aria-label="Run under review">
    <div className="section-heading"><h3>Run <StatusBadge status={run.status} /></h3><small>{plural(pending, "run")} pending · <code>{String(item.run_id)}</code> · {time(run.created_at)}</small></div>
    <Notice notice={action.notice} />
    <h4>Input</h4><p className="output">{String(run.input ?? "")}</p>
    <h4>Output</h4>{typeof run.output === "string" && run.output ? <p className="output">{run.output}</p> : <p className="muted">No output.</p>}
    {typeof run.error === "string" && run.error && <><h4>Error</h4><p className="run-error">{run.error}</p></>}
    <label>Comment <small>Optional. Saved with your score as run feedback.</small><input maxLength={10000} value={comment} onChange={e => setComment(e.target.value)} placeholder="Why this score?" /></label>
    <div className="actions">
      <button type="button" className="primary" disabled={action.busy} onClick={() => score(1)}>👍 Good (1)</button>
      <button type="button" disabled={action.busy} onClick={() => score(0)}>👎 Bad (0)</button>
      <form className="actions" onSubmit={e => { e.preventDefault(); score(Number(custom)); }}>
        <label className="sr-only" htmlFor="annotation-score">Custom score</label>
        <input id="annotation-score" type="number" min={0} max={1} step={0.05} required value={custom} onChange={e => setCustom(e.target.value)} placeholder="0–1" />
        <button disabled={action.busy || custom === ""}>Submit score</button>
      </form>
      <button type="button" className="subtle" disabled={action.busy} onClick={() => submit({ skip: true }, "Skipped.")}>Skip</button>
    </div>
  </section>;
}
