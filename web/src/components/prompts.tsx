"use client";

import { useState } from "react";
import type { Api, Row } from "@/lib/api";
import { ConfirmButton, ErrorBox, Notice, ResourceStatus, StatusBadge, placeholders, plural, rows, segment, time, useAction, useResource } from "@/components/common";

const labelsOf = (row: Row | undefined) => Array.isArray(row?.labels) ? row.labels.map(String) : [];

function library(rows: Row[]) {
  const groups = new Map<string, Row[]>();
  for (const row of rows) groups.set(String(row.name), [...(groups.get(String(row.name)) ?? []), row]);
  return [...groups].map(([name, versions]) => ({ name, versions: [...versions].sort((a, b) => Number(b.version) - Number(a.version)) }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

export function Prompts({ api }: { api: Api }) {
  const prompts = useResource(api, "/v1/prompts");
  const [name, setName] = useState("");
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState("");
  const [template, setTemplate] = useState("");
  const [version, setVersion] = useState(0);
  const [variables, setVariables] = useState<Record<string, string>>({});
  const [rendered, setRendered] = useState<string | null>(null);
  const [label, setLabel] = useState("");
  const action = useAction();
  const entries = library(prompts.rows);
  const entry = creating ? undefined : entries.find(item => item.name === name) ?? entries[0];
  const current = entry?.versions.find(item => Number(item.version) === version) ?? entry?.versions[0];
  const fields = current ? placeholders(String(current.template)) : [];
  const latest = Number(entry?.versions[0]?.version ?? 0);
  const pinned = entry ? entry.versions.flatMap(item => labelsOf(item).map(name => ({ name, version: Number(item.version) }))).sort((a, b) => a.name.localeCompare(b.name)) : [];

  function choose(next: string | null) {
    setCreating(next === null); setName(next ?? ""); setVersion(0); setTemplate(""); setRendered(null); setVariables({}); setLabel("");
    action.setError(""); action.setNotice("");
  }
  function save(promptName: string) {
    void action.perform(async () => {
      const saved = await api.request("/v1/prompts", { method: "POST", body: JSON.stringify({ name: promptName, template }) }) as Row;
      await prompts.refresh();
      choose(String(saved.name)); setNewName("");
      return `Saved ${String(saved.name)} v${String(saved.version)}.`;
    });
  }
  function render(promptName: string, promptVersion: number) {
    void action.perform(async () => {
      const body = { variables: Object.fromEntries(fields.map(field => [field, variables[field] ?? ""])) };
      const value = await api.request(`/v1/prompts/${segment(promptName)}/${promptVersion}/render`, { method: "POST", body: JSON.stringify(body) }) as Row;
      setRendered(String(value.rendered ?? ""));
    });
  }

  function pin(promptName: string, promptVersion: number) {
    void action.perform(async () => {
      const name = label.trim();
      await api.request(`/v1/prompts/${segment(promptName)}/labels`, { method: "POST", body: JSON.stringify({ label: name, version: promptVersion }) });
      await prompts.refresh();
      setLabel("");
      return `Label ${name} now points to v${promptVersion}.`;
    });
  }
  function unpin(promptName: string, name: string) {
    void action.perform(async () => {
      await api.request(`/v1/prompts/${segment(promptName)}/labels/${segment(name)}`, { method: "DELETE" });
      await prompts.refresh();
      return `Removed label ${name}.`;
    });
  }

  return <div className="stack"><div className="split">
    <div className="panel">
      <div className="panel-heading"><h2>Prompt library</h2><button onClick={() => choose(null)}>+ New</button></div>
      <ResourceStatus {...prompts} />
      {!prompts.loading && !entries.length && <p className="padded muted">No prompts yet. Create your first template.</p>}
      {entries.map(item => <button key={item.name} className={`list-item ${entry?.name === item.name ? "selected" : ""}`} onClick={() => choose(item.name)}><strong>{item.name}</strong><small>v{String(item.versions[0].version)} latest · {plural(item.versions.length, "version")}{item.versions.some(row => labelsOf(row).length) ? ` · ${item.versions.flatMap(labelsOf).sort().join(", ")}` : ""}</small></button>)}
    </div>
    <div className="panel padded">
      <ErrorBox error={action.error} /><Notice notice={action.notice} />
      {entry && current ? <>
        <div className="section-heading">
          <h2>{entry.name}</h2>
          <label className="inline">Version<select value={Number(current.version)} onChange={e => { setVersion(Number(e.target.value)); setRendered(null); }}>{entry.versions.map((item, i) => <option key={String(item.version)} value={Number(item.version)}>v{String(item.version)}{i === 0 ? " (latest)" : ""}{labelsOf(item).length ? ` · ${labelsOf(item).join(", ")}` : ""}</option>)}</select></label>
        </div>
        {labelsOf(current).length > 0 && <p className="labels" aria-label="Labels on this version">{labelsOf(current).map(name => <span key={name} className="badge">{name}</span>)}</p>}
        <h3>Template</h3>
        <pre>{String(current.template)}</pre>
        <form className="run-section" onSubmit={e => { e.preventDefault(); render(entry.name, Number(current.version)); }}>
          <h3>Render</h3>
          {!fields.length && <p className="muted">This template has no variables.</p>}
          <div className="two-columns">{fields.map(field => <label key={field}>{field}<input value={variables[field] ?? ""} onChange={e => setVariables({ ...variables, [field]: e.target.value })} /></label>)}</div>
          <button disabled={action.busy}>Render prompt</button>
          {rendered !== null && <><h4>Rendered</h4><pre>{rendered}</pre></>}
        </form>
        <form className="run-section" onSubmit={e => { e.preventDefault(); pin(entry.name, Number(current.version)); }}>
          <h3>Labels</h3>
          <p className="muted">Labels such as production or staging pin a version. Apps render <code>/v1/prompts/{entry.name}/&lt;label&gt;/render</code>, so moving a label deploys a version without code changes.</p>
          {pinned.length > 0 && <ul className="results">{pinned.map(item => <li key={item.name} className="labels">
            <span className="badge">{item.name}</span><span>→ v{item.version}</span>
            <ConfirmButton label="Remove" confirm={`Remove ${item.name}`} name={`Remove label ${item.name}`} disabled={action.busy} onConfirm={() => unpin(entry.name, item.name)} />
          </li>)}</ul>}
          <div className="actions">
            <label className="sr-only" htmlFor="prompt-label">Label name</label>
            <input id="prompt-label" required maxLength={50} pattern="[a-z][a-z0-9_\-]*" title="Lowercase letters, numbers, dashes and underscores, starting with a letter" value={label} onChange={e => setLabel(e.target.value)} placeholder="production" />
            <button disabled={action.busy || !label.trim() || label.trim() === "latest"}>Point label at v{String(current.version)}</button>
          </div>
        </form>
        <form className="run-section" onSubmit={e => { e.preventDefault(); save(entry.name); }}>
          <h3>New version</h3>
          <label>Template<textarea className="code-input" required rows={6} maxLength={100000} value={template} onChange={e => setTemplate(e.target.value)} placeholder="Use {name} placeholders for variables." /></label>
          <div className="actions">
            <button type="button" onClick={() => setTemplate(String(current.template))}>Copy v{String(current.version)}</button>
            <button className="primary" disabled={action.busy || !template.trim()}>Save as v{latest + 1}</button>
          </div>
        </form>
      </> : <form onSubmit={e => { e.preventDefault(); save(newName.trim()); }}>
        <h2>Create a prompt</h2>
        <p className="muted">Templates use {"{name}"} placeholders. Saving an existing name again creates a new version.</p>
        <label>Prompt name <small>Letters, numbers, dots, dashes, and underscores.</small><input required maxLength={200} pattern="(?=.*[A-Za-z0-9_\-])[A-Za-z0-9_.\-]+" value={newName} onChange={e => setNewName(e.target.value)} placeholder="support-reply" /></label>
        <label>Template<textarea className="code-input" required rows={8} maxLength={100000} value={template} onChange={e => setTemplate(e.target.value)} placeholder="Answer {question} for {customer}." /></label>
        <button className="primary" disabled={action.busy}>Create prompt</button>
      </form>}
    </div>
  </div>
  <Experiments api={api} entries={entries} />
  </div>;
}

type Variant = { name: string; ref: string; weight: string };
const VARIANT_NAME = /^[A-Za-z0-9_-]{1,50}$/;
const starter = (): Variant[] => [{ name: "control", ref: "latest", weight: "1" }, { name: "candidate", ref: "", weight: "1" }];
// Refs are strings on the wire; accept "v2" as shorthand for version 2.
const variantRef = (ref: string) => /^v\d+$/i.test(ref.trim()) ? ref.trim().slice(1) : ref.trim();
const summary = (value: unknown) => rows(value).map(item => `${String(item.name)} → ${/^\d+$/.test(String(item.ref)) ? `v${String(item.ref)}` : String(item.ref)}`).join(" · ");

/** A/B test prompt versions: apps render through the experiment and report outcomes per exposure. */
function Experiments({ api, entries }: { api: Api; entries: { name: string; versions: Row[] }[] }) {
  const experiments = useResource(api, "/v1/experiments");
  const [name, setName] = useState("");
  const [promptName, setPromptName] = useState("");
  const [variants, setVariants] = useState<Variant[]>(starter);
  const [open, setOpen] = useState("");
  const action = useAction();
  const promptChoice = promptName || entries[0]?.name || "";
  const entry = entries.find(item => item.name === promptChoice);
  const refs = entry ? [...entry.versions.map(row => `v${String(row.version)}`), ...new Set(entry.versions.flatMap(labelsOf))] : [];
  const names = variants.map(item => item.name.trim());
  const valid = variants.every(item => VARIANT_NAME.test(item.name.trim()) && item.ref.trim() && Number(item.weight) > 0) && new Set(names).size === names.length;

  function update(index: number, change: Partial<Variant>) { setVariants(variants.map((item, i) => i === index ? { ...item, ...change } : item)); }
  function create() {
    void action.perform(async () => {
      const body = { name: name.trim(), prompt_name: promptChoice, variants: variants.map(item => ({ name: item.name.trim(), ref: variantRef(item.ref), weight: Number(item.weight) })) };
      const created = await api.request("/v1/experiments", { method: "POST", body: JSON.stringify(body) }) as Row;
      setName(""); setVariants(starter());
      await experiments.refresh();
      return `Started experiment ${String(created.name)}.`;
    });
  }
  function setStatus(experiment: Row, status: string) {
    void action.perform(async () => {
      await api.request(`/v1/experiments/${segment(experiment.id)}`, { method: "PATCH", body: JSON.stringify({ status }) });
      await experiments.refresh();
      return `${status === "running" ? "Started" : "Stopped"} ${String(experiment.name)}.`;
    });
  }
  function remove(experiment: Row) {
    void action.perform(async () => {
      await api.request(`/v1/experiments/${segment(experiment.id)}`, { method: "DELETE" });
      if (open === experiment.id) setOpen("");
      await experiments.refresh();
      return `Deleted experiment ${String(experiment.name)}.`;
    });
  }

  return <section className="panel padded" aria-label="Experiments">
    <div className="section-heading">
      <div><h2>Experiments</h2><small>Split traffic between prompt versions and compare the outcomes your app reports.</small></div>
      <button disabled={experiments.loading} onClick={() => void experiments.refresh()}>Refresh ↻</button>
    </div>
    <ErrorBox error={action.error} /><Notice notice={action.notice} />
    <form aria-label="New experiment" onSubmit={e => { e.preventDefault(); create(); }}>
      <div className="two-columns">
        <label>Experiment name<input required maxLength={200} value={name} onChange={e => setName(e.target.value)} placeholder="Shorter greeting" /></label>
        <label>Prompt to test<select required value={promptChoice} onChange={e => setPromptName(e.target.value)}>
          {!entries.length && <option value="">No prompts yet</option>}
          {entries.map(item => <option key={item.name} value={item.name}>{item.name}</option>)}
        </select></label>
      </div>
      <fieldset className="variants">
        <legend>Variants</legend>
        <small className="variants-hint">2–10. Each reference is a version number, a label, or latest{refs.length ? ` (available: ${refs.join(", ")})` : ""}. Traffic splits by weight.</small>
        {variants.map((item, i) => <div className="variant" key={i} role="group" aria-label={`Variant ${i + 1}`}>
          <label>Name<input required maxLength={50} pattern="[A-Za-z0-9_\-]{1,50}" value={item.name} onChange={e => update(i, { name: e.target.value })} /></label>
          <label>Reference<input required maxLength={50} value={item.ref} onChange={e => update(i, { ref: e.target.value })} placeholder="2 or production" /></label>
          <label>Weight<input type="number" required min={0.01} step="any" value={item.weight} onChange={e => update(i, { weight: e.target.value })} /></label>
          <button type="button" className="subtle" aria-label={`Remove variant ${i + 1}`} disabled={variants.length <= 2} onClick={() => setVariants(variants.filter((_, j) => j !== i))}>✕</button>
        </div>)}
        <button type="button" disabled={variants.length >= 10} onClick={() => setVariants([...variants, { name: `variant-${variants.length + 1}`, ref: "", weight: "1" }])}>+ Add variant</button>
      </fieldset>
      {new Set(names).size !== names.length && <p className="hint run-error">Variant names must be unique.</p>}
      <button className="primary" disabled={action.busy || !promptChoice || !name.trim() || !valid}>Create experiment</button>
    </form>
    <ResourceStatus {...experiments} />
    {!experiments.loading && !experiments.error && !experiments.rows.length && <p className="muted">No experiments yet.</p>}
    {experiments.rows.length > 0 && <div className="table-wrap run-section"><table>
      <thead><tr><th>Experiment</th><th className="fit">Prompt</th><th>Variants</th><th className="fit">Status</th><th className="fit">Created</th><th><span className="sr-only">Actions</span></th></tr></thead>
      <tbody>{experiments.rows.map(item => { const label = String(item.name); const running = item.status === "running"; return [
        <tr key={String(item.id)}>
          <td className="words">{label}<small><code>{String(item.id)}</code></small></td>
          <td className="fit">{String(item.prompt_name)}</td>
          <td>{summary(item.variants)}</td>
          <td className="fit"><StatusBadge status={item.status} /></td>
          <td className="fit">{time(item.created_at)}</td>
          <td><div className="actions row-actions">
            <button type="button" aria-expanded={open === item.id} aria-label={`${open === item.id ? "Hide" : "Show"} results for ${label}`} onClick={() => setOpen(open === item.id ? "" : String(item.id))}>Results</button>
            <button type="button" aria-label={`${running ? "Stop" : "Start"} ${label}`} disabled={action.busy} onClick={() => setStatus(item, running ? "stopped" : "running")}>{running ? "Stop" : "Start"}</button>
            <ConfirmButton label="Delete" confirm="Delete experiment" name={`Delete experiment ${label}`} disabled={action.busy} onConfirm={() => remove(item)} />
          </div></td>
        </tr>,
        open === item.id && <tr key={`${String(item.id)}-results`} className="detail-row"><td colSpan={6}><ExperimentResults api={api} experiment={item} /></td></tr>,
      ]; })}</tbody>
    </table></div>}
  </section>;
}

const signed = (value: unknown) => typeof value === "number" ? `${value > 0 ? "+" : ""}${Number(value.toPrecision(4))}` : "—";
const precise = (value: unknown) => typeof value === "number" ? String(value) : "—";
const interval = (value: unknown, format = precise) => Array.isArray(value) ? `${format(value[0])} to ${format(value[1])}` : "—";

function ExperimentResults({ api, experiment }: { api: Api; experiment: Row }) {
  const results = useResource(api, `/v1/experiments/${segment(experiment.id)}/results`);
  const value = results.value && typeof results.value === "object" ? results.value as Row : {};
  const variants = rows(value.variants);
  const significance = value.significance && typeof value.significance === "object" ? value.significance as Row : null;
  const winner = significance?.winner ?? null;
  return <div role="region" aria-label={`Results for ${String(experiment.name)}`}>
    <ResourceStatus {...results} />
    {variants.length > 0 && <table className="nested">
      <thead><tr><th>Variant</th><th className="fit">Reference</th><th className="fit">Weight</th><th className="fit">Exposures</th><th className="fit">Scored subjects</th><th className="fit">Average</th><th className="fit">95% interval</th></tr></thead>
      <tbody>{variants.map(item => <tr key={String(item.name)}>
        <td>{String(item.name)}{winner !== null && item.name === winner && <> <span className="badge status-completed">Winner</span></>}</td>
        <td className="fit">{/^\d+$/.test(String(item.ref)) ? `v${String(item.ref)}` : String(item.ref)}</td>
        <td className="fit">{String(item.weight)}</td>
        <td className="fit">{Number(item.exposures) || 0}</td>
        <td className="fit">{Number(item.scored_subjects) || 0}</td>
        <td className="fit">{precise(item.average_score)}</td>
        <td className="fit">{interval(item.confidence_interval)}</td>
      </tr>)}</tbody>
    </table>}
    {significance && <section className="run-section" aria-label="Significance">
      <p><strong>{winner !== null ? `${String(winner)} is significantly better than every other variant.` : significance.status === "insufficient_data" ? "Not enough data to name a winner." : "No significant winner."}</strong></p>
      {rows(significance.comparisons).length > 0 && <table className="nested">
        <thead><tr><th>Comparison</th><th className="fit">Difference</th><th className="fit">95% interval</th><th className="fit">p-value</th><th className="fit">Significant</th></tr></thead>
        <tbody>{rows(significance.comparisons).map(item => <tr key={`${String(item.baseline)}/${String(item.variant)}`}>
          <td>{String(item.variant)} vs {String(item.baseline)}</td>
          <td className="fit">{signed(item.difference)}</td>
          <td className="fit">{interval(item.confidence_interval, signed)}</td>
          <td className="fit">{typeof item.p_value === "number" ? item.p_value < 0.001 ? "< 0.001" : item.p_value.toFixed(3) : "—"}</td>
          <td className="fit">{item.significant ? "Yes" : "No"}</td>
        </tr>)}</tbody>
      </table>}
      <p className="muted">{String(significance.method)}. Needs at least {plural(Number(significance.min_samples) || 0, "scored subject")} per variant{typeof significance.recommended_samples === "number" ? `; about ${significance.recommended_samples.toLocaleString()} to detect a difference of ${String(significance.minimum_effect)}` : ""}.</p>
      {Array.isArray(significance.caveats) && <ul className="muted">{significance.caveats.map(item => <li key={String(item)}>{String(item)}</li>)}</ul>}
    </section>}
  </div>;
}
