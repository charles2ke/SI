"use client";

import { useId, useRef, useState } from "react";
import { list, type Api, type Row } from "@/lib/api";
import { ConfirmButton, ErrorBox, Notice, ResourceStatus, clip, day, instant, segment, time, useAction, useResource } from "@/components/common";

const ROLES = [
  ["developer", "Developer", "Builds and runs agents, knowledge, memory, prompts, and evals."],
  ["viewer", "Viewer", "Read-only: can list and inspect everything but change nothing."],
  ["admin", "Admin", "Everything a developer can do, plus API keys and the audit log."],
] as const;
const EXPIRY = [["", "Never"], ["30", "30 days"], ["90", "90 days"], ["365", "1 year"]] as const;
const BADGES = { Active: "", Expired: "warn", Revoked: "status-cancelled" } as const;
const FAMILIES = ["agent.", "api_key.", "chat.", "collection.", "document.", "eval.", "memory.", "prompt.", "run."];
const PAGE = 50;
const count = (value: number) => value.toLocaleString();
const money = (value: number) => `$${value.toFixed(value > 0 && value < 1 ? 4 : 2)}`;
const describe = (role: unknown) => ROLES.find(([id]) => id === role)?.[2] ?? "";

/** Expired keys stay unrevoked in the list, but the API rejects them. */
function status(row: Row): keyof typeof BADGES {
  if (row.revoked) return "Revoked";
  const expires = instant(row.expires_at);
  return expires && expires.getTime() <= Date.now() ? "Expired" : "Active";
}
const rank = (row: Row) => Object.keys(BADGES).indexOf(status(row));

function When({ value, empty }: { value: unknown; empty: string }) {
  return instant(value) ? <time dateTime={String(value)} title={time(value)}>{day(value)}</time> : <span className="muted">{empty}</span>;
}

function Meter({ label, period, value, format = count }: { label: string; period: string; value: unknown; format?: (value: number) => string }) {
  const { used = 0, limit = 0 } = (value && typeof value === "object" ? value : {}) as { used?: number; limit?: number };
  const share = limit > 0 ? Math.min(1, used / limit) : 1;
  return <div className="usage">
    <div className="usage-label"><span>{label}<small>{period}</small></span><span><strong>{format(used)}</strong> <span className="muted">/ {format(limit)}</span></span></div>
    <div className={`meter${share >= 1 ? " full" : share >= 0.8 ? " high" : ""}`} role="meter" aria-label={`${label} ${period}`} aria-valuemin={0} aria-valuemax={limit} aria-valuenow={Math.min(used, limit)} aria-valuetext={`${format(used)} of ${format(limit)}`}><span style={{ width: `${share * 100}%` }} /></div>
  </div>;
}

function Keys({ api, self }: { api: Api; self: string }) {
  const keys = useResource(api, "/v1/api-keys");
  const [name, setName] = useState("");
  const [role, setRole] = useState("developer");
  const [expires, setExpires] = useState("");
  const [issued, setIssued] = useState<Row | null>(null);
  const [copied, setCopied] = useState("");
  const secret = useRef<HTMLInputElement>(null);
  const roleHint = useId();
  const action = useAction();
  const sorted = [...keys.rows].sort((a, b) => rank(a) - rank(b));
  function create() {
    void action.perform(async () => {
      setIssued(null); setCopied("");
      const body = { name: name.trim(), role, ...(expires ? { expires_in_days: Number(expires) } : {}) };
      const created = await api.request("/v1/api-keys", { method: "POST", body: JSON.stringify(body) }) as Row;
      setIssued(created); setName("");
      await keys.refresh();
    });
  }
  async function copy() {
    try { await navigator.clipboard.writeText(String(issued?.key ?? "")); setCopied("Copied to the clipboard."); }
    catch { secret.current?.select(); setCopied("The browser blocked copying. The key is selected; copy it manually."); }
  }
  function dismiss() { setIssued(null); setCopied(""); }
  function revoke(row: Row) {
    void action.perform(async () => {
      await api.request(`/v1/api-keys/${segment(row.id)}`, { method: "DELETE" });
      await keys.refresh();
      return `Revoked ${String(row.name)}.`;
    });
  }
  return <section className="panel padded" aria-label="API keys">
    <h2>API keys</h2>
    <p className="muted">Keys authenticate the console, SDK, and CLI for this project. SI keeps only a hash, so each new key is shown once.</p>
    <ResourceStatus {...keys} /><ErrorBox error={action.error} /><Notice notice={action.notice} />
    {issued && <section className="secret" aria-label="New API key">
      <strong>{String(issued.name)}<span className="badge">{String(issued.role)}</span></strong>
      <label>Copy this key now. SI will not show it again.<input ref={secret} className="code-input" readOnly value={String(issued.key ?? "")} onFocus={e => e.currentTarget.select()} /></label>
      <p className="muted">{issued.expires_at ? `Expires ${time(issued.expires_at)}.` : "Never expires. Revoke it when it is no longer needed."}</p>
      <div className="actions">
        <button type="button" className="primary" onClick={() => void copy()}>Copy key</button>
        <button type="button" onClick={dismiss}>I’ve stored it</button>
        <span className="muted" aria-live="polite">{copied}</span>
      </div>
    </section>}
    <form className="filters" onSubmit={e => { e.preventDefault(); create(); }}>
      <label>Key name<input required maxLength={200} value={name} onChange={e => setName(e.target.value)} placeholder="CI pipeline" /></label>
      <label>Role<select value={role} onChange={e => setRole(e.target.value)} aria-describedby={roleHint}>{ROLES.map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label>
      <label>Expires<select value={expires} onChange={e => setExpires(e.target.value)}>{EXPIRY.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <p id={roleHint} className="muted hint">{describe(role)}</p>
      <button className="primary" disabled={action.busy || !name.trim()}>Create key</button>
    </form>
    {sorted.length > 0 && <div className="table-wrap"><table>
      <thead><tr><th>Name</th><th className="fit">Role</th><th className="fit">Status</th><th className="fit">Expires</th><th className="fit">Last used</th><th className="fit"><span className="sr-only">Actions</span></th></tr></thead>
      <tbody>{sorted.map(row => { const state = status(row); return <tr key={String(row.id)}>
        <td className="words">{String(row.name)}{row.id === self && <span className="badge">this key</span>}<small><code>{String(row.id)}</code></small></td>
        <td className="fit">{String(row.role)}</td>
        <td className="fit"><span className={`badge ${BADGES[state]}`}>{state}</span></td>
        <td className="fit"><When value={row.expires_at} empty="Never" /></td>
        <td className="fit"><When value={row.last_used_at} empty="Never" /></td>
        <td className="fit">{!row.revoked && row.id !== self && <ConfirmButton label="Revoke" confirm="Revoke key" name={`Revoke ${String(row.name)}`} disabled={action.busy} onConfirm={() => revoke(row)} />}</td>
      </tr>; })}</tbody>
    </table></div>}
  </section>;
}

function AuditLog({ api }: { api: Api }) {
  const [filter, setFilter] = useState("");
  const [draft, setDraft] = useState("");
  const [older, setOlder] = useState<Row[]>([]);
  const [done, setDone] = useState(false);
  const generation = useRef(0);
  const action = useAction();
  const query = new URLSearchParams({ ...(filter ? { action: filter } : {}), limit: String(PAGE) }).toString();
  const first = useResource(api, `/v1/audit?${query}`);
  const entries = [...first.rows, ...older];
  const more = !done && first.rows.length === PAGE;

  function reset() { generation.current += 1; setOlder([]); setDone(false); action.setError(""); }
  function apply(next: string) { reset(); setFilter(next); }
  function loadMore() {
    const request = generation.current;
    const before = entries.at(-1)?.id;
    void action.perform(async () => {
      const page = list(await api.request(`/v1/audit?${query}&before=${segment(before)}`));
      if (request !== generation.current) return;
      setOlder(current => [...current, ...page]); setDone(page.length < PAGE);
    });
  }
  return <section className="panel padded" aria-label="Audit log">
    <div className="section-heading"><h2>Audit log</h2><button disabled={first.loading} onClick={() => { reset(); void first.refresh(); }}>Refresh ↻</button></div>
    <p className="muted">Every change and every model call, newest first, with the key that made it.</p>
    <form className="filters" onSubmit={e => { e.preventDefault(); apply(draft.trim()); }}>
      <label>Action <small>An exact action or a prefix such as api_key.</small><input list="audit-actions" value={draft} maxLength={200} onChange={e => setDraft(e.target.value)} placeholder="All actions" /></label>
      <datalist id="audit-actions">{FAMILIES.map(family => <option key={family} value={family} />)}</datalist>
      <button>Apply filter</button>
      {filter && <button type="button" className="subtle" onClick={() => { setDraft(""); apply(""); }}>Clear</button>}
    </form>
    <ResourceStatus {...first} /><ErrorBox error={action.error} />
    {!first.loading && !first.error && !entries.length && <p className="muted">No audit entries{filter ? ` matching ${filter}` : ""}.</p>}
    {entries.length > 0 && <div className="table-wrap"><table>
      <thead><tr><th className="fit">Time</th><th className="fit">Action</th><th>Key</th><th>Resource</th></tr></thead>
      <tbody>{entries.map(row => <tr key={String(row.id)}>
        <td className="fit">{time(row.created_at)}</td>
        <td className="fit"><code>{String(row.action)}</code></td>
        <td className="words">{String(row.key_name ?? row.key_id ?? "")}</td>
        <td>{row.resource_id ? <code>{clip(row.resource_id, 80)}</code> : <span className="muted">—</span>}</td>
      </tr>)}</tbody>
    </table></div>}
    {(more || older.length > 0) && <div className="actions"><span className="muted">Showing {count(entries.length)} entries.</span>{more && <button disabled={action.busy || first.loading} onClick={loadMore}>{action.busy ? "Loading…" : "Load older entries"}</button>}</div>}
  </section>;
}

export function Settings({ api }: { api: Api }) {
  const me = useResource(api, "/v1/me");
  const usage = useResource(api, "/v1/usage");
  const identity = (me.value ?? {}) as Row;
  const current = (usage.value ?? {}) as Row;
  return <div className="split">
    <div className="stack">
      <section className="panel padded" aria-label="This key">
        <h2>This key</h2>
        <ResourceStatus {...me} />
        {me.value !== null && <dl className="facts">
          <dt>Name</dt><dd>{String(identity.name ?? "")}</dd>
          <dt>Role</dt><dd><span className="badge">{String(identity.role ?? "")}</span><small>{describe(identity.role)}</small></dd>
          <dt>Project</dt><dd>{String(identity.project_name ?? identity.project_id ?? "")}</dd>
          <dt>Key ID</dt><dd><code>{String(identity.id ?? "")}</code></dd>
          <dt>Expires</dt><dd>{identity.expires_at ? time(identity.expires_at) : "Never"}</dd>
        </dl>}
      </section>
      <section className="panel padded" aria-label="Usage">
        <div className="section-heading"><h2>Usage</h2><button disabled={usage.loading} onClick={() => void usage.refresh()}>Refresh ↻</button></div>
        <ResourceStatus {...usage} />
        {usage.value !== null && <>
          <Meter label="Tokens" period="this month" value={current.tokens} />
          <Meter label="Cost" period="this month" value={current.cost} format={money} />
          <Meter label="API requests" period="this minute" value={current.requests_per_minute} />
          <Meter label="Model calls" period="this minute" value={current.model_calls_per_minute} />
          <p className="muted">Monthly budgets reset {time(current.resets_at)}. Requests over a limit get HTTP 429 and a Retry-After header.</p>
        </>}
      </section>
    </div>
    <div className="stack">
      {me.value !== null && (identity.role === "admin" ? <><Keys api={api} self={String(identity.id)} /><AuditLog api={api} /></>
        : <section className="panel padded" aria-label="Administration"><h2>Keys and audit log</h2><p className="muted">Managing API keys and reading the audit log need an admin key. This is a {String(identity.role)} key.</p></section>)}
    </div>
  </div>;
}
