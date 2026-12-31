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
      {me.value !== null && (identity.role === "admin" ? <><Keys api={api} self={String(identity.id)} /><Webhooks api={api} /><Alerts api={api} /><AuditLog api={api} /></>
        : <><section className="panel padded" aria-label="Administration"><h2>Keys, webhooks, and audit log</h2><p className="muted">Managing API keys and reading the audit log need an admin key. This is a {String(identity.role)} key. Webhooks need an admin key too.</p></section><Alerts api={api} /></>)}
    </div>
  </div>;
}

const EVENTS = [
  ["run.completed", "Run completed"], ["run.failed", "Run failed"], ["eval.completed", "Evaluation completed"], ["alert.triggered", "Alert triggered"], ["*", "All events"],
] as const;

function Webhooks({ api }: { api: Api }) {
  const hooks = useResource(api, "/v1/webhooks");
  const [url, setUrl] = useState("");
  const [events, setEvents] = useState<string[]>(["run.failed"]);
  const [issued, setIssued] = useState<Row | null>(null);
  const [copied, setCopied] = useState("");
  const secret = useRef<HTMLInputElement>(null);
  const action = useAction();
  const toggleEvent = (event: string, on: boolean) => setEvents(on ? [...new Set([...events, event])] : events.filter(item => item !== event));

  function create() {
    void action.perform(async () => {
      setIssued(null); setCopied("");
      const created = await api.request("/v1/webhooks", { method: "POST", body: JSON.stringify({ url: url.trim(), events }) }) as Row;
      setIssued(created); setUrl("");
      await hooks.refresh();
    });
  }
  async function copy() {
    try { await navigator.clipboard.writeText(String(issued?.secret ?? "")); setCopied("Copied to the clipboard."); }
    catch { secret.current?.select(); setCopied("The browser blocked copying. The secret is selected; copy it manually."); }
  }
  function dismiss() { setIssued(null); setCopied(""); }
  function test(hook: Row) {
    void action.perform(async () => {
      const result = await api.request(`/v1/webhooks/${segment(hook.id)}/test`, { method: "POST" }) as Row;
      await hooks.refresh();
      if (!result.delivered) throw new Error(`Test delivery to ${String(hook.url)} failed${result.status ? ` with HTTP ${String(result.status)}` : ""}${result.error ? `: ${String(result.error)}` : "."}`);
      return `Test delivered to ${String(hook.url)} (HTTP ${String(result.status)}).`;
    });
  }
  function toggle(hook: Row) {
    void action.perform(async () => {
      await api.request(`/v1/webhooks/${segment(hook.id)}`, { method: "PATCH", body: JSON.stringify({ enabled: !hook.enabled }) });
      await hooks.refresh();
      return `${hook.enabled ? "Paused" : "Resumed"} ${String(hook.url)}.`;
    });
  }
  function remove(hook: Row) {
    void action.perform(async () => {
      await api.request(`/v1/webhooks/${segment(hook.id)}`, { method: "DELETE" });
      await hooks.refresh();
      return `Deleted webhook ${String(hook.url)}.`;
    });
  }
  return <section className="panel padded" aria-label="Webhooks">
    <h2>Webhooks</h2>
    <p className="muted">SI POSTs a signed JSON payload to each endpoint when a subscribed event happens. Verify the <code>X-SI-Signature</code> header with the endpoint’s secret.</p>
    <ResourceStatus {...hooks} /><ErrorBox error={action.error} /><Notice notice={action.notice} />
    {issued && <section className="secret" aria-label="New webhook secret">
      <strong>{String(issued.url)}</strong>
      <label>Copy this signing secret now. SI will not show it again.<input ref={secret} className="code-input" readOnly value={String(issued.secret ?? "")} onFocus={e => e.currentTarget.select()} /></label>
      <div className="actions">
        <button type="button" className="primary" onClick={() => void copy()}>Copy secret</button>
        <button type="button" onClick={dismiss}>I’ve stored it</button>
        <span className="muted" aria-live="polite">{copied}</span>
      </div>
    </section>}
    <form onSubmit={e => { e.preventDefault(); create(); }}>
      <label>Endpoint URL<input type="url" required maxLength={2000} value={url} onChange={e => setUrl(e.target.value)} placeholder="https://example.com/hooks/si" /></label>
      <fieldset className="choices"><legend>Events</legend>
        {EVENTS.map(([id, label]) => <label key={id} className="check"><input type="checkbox" checked={events.includes(id)} onChange={e => toggleEvent(id, e.target.checked)} /> {label} {id !== "*" && <code>{id}</code>}</label>)}
      </fieldset>
      <button className="primary" disabled={action.busy || !url.trim() || !events.length}>Add webhook</button>
    </form>
    {hooks.rows.length > 0 && <div className="table-wrap run-section"><table>
      <thead><tr><th>Endpoint</th><th className="fit">State</th><th>Last delivery</th><th className="fit"><span className="sr-only">Actions</span></th></tr></thead>
      <tbody>{hooks.rows.map(hook => { const url = String(hook.url); const failed = Boolean(hook.last_error) || (typeof hook.last_status === "number" && (hook.last_status < 200 || hook.last_status >= 300)); return <tr key={String(hook.id)}>
        <td className="words">{url}<small>{Array.isArray(hook.events) ? hook.events.map(String).join(", ") : ""}</small></td>
        <td className="fit"><span className={`badge ${hook.enabled ? "status-completed" : ""}`}>{hook.enabled ? "Active" : "Paused"}</span></td>
        <td>{hook.last_delivery_at ? <><span className={`badge ${failed ? "status-failed" : "status-completed"}`}>{hook.last_status ? `HTTP ${String(hook.last_status)}` : "Failed"}</span> <When value={hook.last_delivery_at} empty="" />{typeof hook.last_error === "string" && hook.last_error && <small className="run-error">{clip(hook.last_error, 160)}</small>}</> : <span className="muted">Never</span>}</td>
        <td className="fit"><div className="actions row-actions">
          <button type="button" aria-label={`Send test to ${url}`} disabled={action.busy} onClick={() => test(hook)}>Test</button>
          <button type="button" aria-label={`${hook.enabled ? "Pause" : "Resume"} ${url}`} disabled={action.busy} onClick={() => toggle(hook)}>{hook.enabled ? "Pause" : "Resume"}</button>
          <ConfirmButton label="Delete" confirm="Delete webhook" name={`Delete webhook ${url}`} disabled={action.busy} onConfirm={() => remove(hook)} />
        </div></td>
      </tr>; })}</tbody>
    </table></div>}
    <Deliveries api={api} hooks={hooks.rows} />
  </section>;
}

const DELIVERY = { pending: "warn", delivered: "status-completed", dead: "status-failed" } as const;

/** The outbox: what was sent, what will be retried, and what SI gave up on. */
function Deliveries({ api, hooks }: { api: Api; hooks: Row[] }) {
  const [status, setStatus] = useState("");
  const deliveries = useResource(api, `/v1/webhook-deliveries?limit=${PAGE}${status ? `&status=${status}` : ""}`);
  const [older, setOlder] = useState<Row[]>([]);
  const [more, setMore] = useState(true);
  const generation = useRef(0);
  const action = useAction();
  const urls = new Map(hooks.map(hook => [String(hook.id), String(hook.url)]));
  const all = [...deliveries.rows, ...older];
  function restart() { generation.current += 1; setOlder([]); setMore(true); }
  async function reload() { restart(); await deliveries.refresh(); }
  function next() {
    if (deliveries.loading) return;
    const request = generation.current;
    void action.perform(async () => {
      try {
        const page = list(await api.request(`/v1/webhook-deliveries?limit=${PAGE}${status ? `&status=${status}` : ""}&before=${segment(all[all.length - 1].id)}`));
        if (request !== generation.current) return;
        setOlder(current => [...current, ...page]); setMore(page.length === PAGE);
      } catch (error) {
        if (request === generation.current) throw error;
      }
    });
  }
  function replay(delivery: Row) {
    void action.perform(async () => {
      await api.request(`/v1/webhook-deliveries/${segment(delivery.id)}/replay`, { method: "POST" });
      await reload();
      return `Queued ${String(delivery.event)} for another delivery.`;
    });
  }
  return <section className="run-section" aria-label="Webhook deliveries">
    <div className="section-heading"><h3>Deliveries</h3><button type="button" disabled={deliveries.loading} onClick={() => void reload()}>Refresh ↻</button></div>
    <p className="muted">Failed deliveries are retried with growing delays. After the last attempt they are dead until you replay them. A replay keeps its event ID, so receivers can discard duplicates.</p>
    <label>Show<select value={status} disabled={action.busy} onChange={e => { restart(); setStatus(e.target.value); }}>
      <option value="">All deliveries</option><option value="pending">Pending</option><option value="delivered">Delivered</option><option value="dead">Dead</option>
    </select></label>
    <ResourceStatus {...deliveries} /><ErrorBox error={action.error} /><Notice notice={action.notice} />
    {!deliveries.loading && !deliveries.error && !all.length && <p className="muted">No deliveries.</p>}
    {all.length > 0 && <div className="table-wrap run-section"><table>
      <thead><tr><th>Event</th><th className="fit">State</th><th className="fit">Attempts</th><th>Last response</th><th className="fit"><span className="sr-only">Actions</span></th></tr></thead>
      <tbody>{all.map(item => { const state = String(item.status) as keyof typeof DELIVERY; return <tr key={String(item.id)}>
        <td className="words">{String(item.event)}<small>{urls.get(String(item.webhook_id)) ?? String(item.webhook_id)}</small><small><code>{String(item.event_id)}</code></small></td>
        <td className="fit"><span className={`badge ${DELIVERY[state] ?? ""}`}>{state}</span><small>{state === "pending" ? `next ${time(item.next_attempt_at)}` : time(item.last_attempt_at)}</small></td>
        <td className="fit">{String(item.attempts)} of {String(item.max_attempts)}</td>
        <td>{item.last_status ? `HTTP ${String(item.last_status)}` : item.last_error ? "" : <span className="muted">None yet</span>}{typeof item.last_error === "string" && item.last_error && <small className="run-error">{clip(item.last_error, 160)}</small>}</td>
        <td className="fit">{state !== "pending" && <button type="button" aria-label={`Replay ${String(item.event)} ${String(item.event_id)}`} disabled={action.busy} onClick={() => replay(item)}>Replay</button>}</td>
      </tr>; })}</tbody>
    </table></div>}
    {more && deliveries.rows.length === PAGE && <button type="button" disabled={action.busy || deliveries.loading} onClick={next}>Load older</button>}
  </section>;
}

const METRICS = [
  ["error_rate", "Error rate", "Share of finished runs that failed, from 0 to 1.", true],
  ["negative_feedback_rate", "Negative feedback rate", "Share of feedback scored below 0.5, from 0 to 1.", true],
  ["cost", "Cost", "Model spend in US dollars across the project during the window.", false],
  ["avg_latency_ms", "Average latency", "Average model-call latency in milliseconds across the project.", false],
] as const;
const metricOf = (id: unknown) => METRICS.find(([metric]) => metric === id);
function measure(metric: unknown, value: unknown) {
  if (typeof value !== "number") return "—";
  if (metric === "cost") return money(value);
  if (metric === "avg_latency_ms") return `${Math.round(value).toLocaleString()} ms`;
  return `${(value * 100).toFixed(1)}%`;
}

function Alerts({ api }: { api: Api }) {
  const alerts = useResource(api, "/v1/alerts");
  const agents = useResource(api, "/v1/agents");
  const [name, setName] = useState("");
  const [metric, setMetric] = useState("error_rate");
  const [agentId, setAgentId] = useState("");
  const [threshold, setThreshold] = useState("0.2");
  const [window, setWindow] = useState("60");
  const [cooldown, setCooldown] = useState("60");
  const action = useAction();
  const scoped = metricOf(metric)?.[3] ?? false;
  const ratio = metric === "error_rate" || metric === "negative_feedback_rate";
  const agentNames = new Map(agents.rows.map(row => [String(row.id), String(row.name)]));

  function create() {
    void action.perform(async () => {
      const body = { name: name.trim(), metric, ...(scoped && agentId ? { agent_id: agentId } : {}), threshold: Number(threshold), window_minutes: Number(window), cooldown_minutes: Number(cooldown), enabled: true };
      const created = await api.request("/v1/alerts", { method: "POST", body: JSON.stringify(body) }) as Row;
      setName("");
      await alerts.refresh();
      return `Created alert ${String(created.name)}.`;
    });
  }
  function check(rule: Row) {
    void action.perform(async () => {
      const result = await api.request(`/v1/alerts/${segment(rule.id)}/check`, { method: "POST" }) as Row;
      await alerts.refresh();
      const value = measure(rule.metric, result.value);
      return result.fired ? `${String(rule.name)} fired: ${value} is over ${measure(rule.metric, rule.threshold)}.`
        : `${String(rule.name)} is quiet at ${value}${result.value === null ? " (no data in the window)" : ""}.`;
    });
  }
  function toggle(rule: Row) {
    void action.perform(async () => {
      await api.request(`/v1/alerts/${segment(rule.id)}`, { method: "PATCH", body: JSON.stringify({ enabled: !rule.enabled }) });
      await alerts.refresh();
      return `${rule.enabled ? "Paused" : "Resumed"} ${String(rule.name)}.`;
    });
  }
  function remove(rule: Row) {
    void action.perform(async () => {
      await api.request(`/v1/alerts/${segment(rule.id)}`, { method: "DELETE" });
      await alerts.refresh();
      return `Deleted alert ${String(rule.name)}.`;
    });
  }
  return <section className="panel padded" aria-label="Alerts">
    <div className="section-heading"><h2>Alerts</h2><button disabled={alerts.loading} onClick={() => void alerts.refresh()}>Refresh ↻</button></div>
    <p className="muted">SI checks each rule over a rolling window and sends <code>alert.triggered</code> to webhooks when it crosses the threshold.</p>
    <ResourceStatus {...alerts} /><ErrorBox error={action.error} /><Notice notice={action.notice} />
    <form onSubmit={e => { e.preventDefault(); create(); }}>
      <div className="two-columns">
        <label>Alert name<input required maxLength={200} value={name} onChange={e => setName(e.target.value)} placeholder="Support agent failing" /></label>
        <label>Metric<select value={metric} onChange={e => setMetric(e.target.value)}>{METRICS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label>
      </div>
      <p className="muted hint">{metricOf(metric)?.[2]}</p>
      <div className="two-columns">
        <label>Agent<select value={scoped ? agentId : ""} disabled={!scoped} onChange={e => setAgentId(e.target.value)}>
          <option value="">Whole project</option>
          {scoped && agents.rows.map(row => <option key={String(row.id)} value={String(row.id)}>{String(row.name)}</option>)}
        </select></label>
        <label>Threshold <small>{ratio ? "0–1" : metric === "cost" ? "USD" : "ms"}</small><input type="number" required min={0} max={ratio ? 1 : undefined} step="any" value={threshold} onChange={e => setThreshold(e.target.value)} /></label>
      </div>
      <div className="two-columns">
        <label>Window <small>minutes</small><input type="number" required min={5} max={10080} value={window} onChange={e => setWindow(e.target.value)} /></label>
        <label>Cooldown <small>minutes between notifications</small><input type="number" required min={0} max={10080} value={cooldown} onChange={e => setCooldown(e.target.value)} /></label>
      </div>
      <button className="primary" disabled={action.busy || !name.trim()}>Create alert</button>
    </form>
    {alerts.rows.length > 0 && <div className="table-wrap run-section"><table>
      <thead><tr><th>Alert</th><th className="fit">Last value</th><th className="fit">State</th><th className="fit"><span className="sr-only">Actions</span></th></tr></thead>
      <tbody>{alerts.rows.map(rule => { const label = String(rule.name); return <tr key={String(rule.id)}>
        <td className="words">{label}<small>{metricOf(rule.metric)?.[1] ?? String(rule.metric)} over {measure(rule.metric, rule.threshold)} · {rule.agent_id ? agentNames.get(String(rule.agent_id)) ?? String(rule.agent_id) : "whole project"} · {String(rule.window_minutes)} min window</small></td>
        <td className="fit">{measure(rule.metric, rule.last_value)}<small>{rule.last_triggered_at ? <>fired <When value={rule.last_triggered_at} empty="" /></> : rule.last_checked_at ? "not fired" : "not checked"}</small></td>
        <td className="fit"><span className={`badge ${rule.enabled ? "status-completed" : ""}`}>{rule.enabled ? "Active" : "Paused"}</span></td>
        <td className="fit"><div className="actions row-actions">
          <button type="button" aria-label={`Check ${label} now`} disabled={action.busy} onClick={() => check(rule)}>Check now</button>
          <button type="button" aria-label={`${rule.enabled ? "Pause" : "Resume"} ${label}`} disabled={action.busy} onClick={() => toggle(rule)}>{rule.enabled ? "Pause" : "Resume"}</button>
          <ConfirmButton label="Delete" confirm="Delete alert" name={`Delete alert ${label}`} disabled={action.busy} onConfirm={() => remove(rule)} />
        </div></td>
      </tr>; })}</tbody>
    </table></div>}
  </section>;
}
