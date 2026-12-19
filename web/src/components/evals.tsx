"use client";

import { useState } from "react";
import type { Api, Row } from "@/lib/api";
import { ConfirmButton, ErrorBox, Json, Notice, ResourceStatus, StatusBadge, clip, placeholders, plural, rows, score, segment, time, useAction, useResource } from "@/components/common";

const SCORERS = [
  ["exact_match", "Exact match", "Passes when the output equals expected exactly."],
  ["contains", "Contains", "Passes when the output contains expected."],
  ["regex", "Regular expression", "Expected is a regular expression searched for in the output."],
  ["json_schema", "JSON Schema", "Expected is a JSON Schema; the output must be JSON that satisfies it."],
  ["llm_judge", "LLM judge", "The selected model scores the output against expected from 0 to 1."],
] as const;
const EXAMPLE = '[\n  { "input": "", "expected": "" }\n]';
const INLINE = "";
const LABEL = "label:";
const labelsOf = (row: Row | undefined) => Array.isArray(row?.labels) ? row.labels.map(String) : [];
const isCase = (row: unknown) => Boolean(row) && typeof row === "object" && !Array.isArray(row) && typeof (row as Row).input === "string" && "expected" in (row as Row);

function describe(item: Row, agentNames: Map<string, string>) {
  const config = (item.config && typeof item.config === "object" ? item.config : {}) as Row;
  const scorer = SCORERS.find(([id]) => id === config.scorer)?.[1];
  const target = config.agent_id ? `Agent ${agentNames.get(String(config.agent_id)) ?? String(config.agent_id)}`
    : config.prompt_name ? `Prompt ${String(config.prompt_name)}${config.prompt_version ? ` v${String(config.prompt_version)}` : ""}${config.prompt_label ? ` (${String(config.prompt_label)})` : ""}` : "";
  const source = config.dataset_name ? `Dataset ${String(config.dataset_name)}${config.dataset_version ? ` v${String(config.dataset_version)}` : ""}` : "";
  return [scorer, target, source, typeof config.cases === "number" ? plural(config.cases, "case") : ""].filter(Boolean).join(" · ") || `Evaluation ${String(item.id)}`;
}

function Cases({ results }: { results: Row[] }) {
  return <div className="table-wrap"><table>
    <thead><tr><th className="fit">#</th><th className="share">Input</th><th className="share">Expected</th><th>Output</th><th className="fit">Score</th><th className="fit">Result</th></tr></thead>
    <tbody>{results.map((result, i) => <tr key={i}>
      <td className="fit">{Number(result.index ?? i) + 1}</td><td>{clip(result.input, 200)}</td><td>{clip(result.expected, 200)}</td>
      <td>{result.error ? <span className="run-error">{clip(result.error, 200)}</span> : clip(result.output, 200)}</td>
      <td className="fit">{score(result.score)}</td><td className="fit"><span className={`badge ${result.passed ? "status-completed" : "status-failed"}`}>{result.passed ? "Pass" : "Fail"}</span></td>
    </tr>)}</tbody>
  </table></div>;
}

function Outcome({ item }: { item: Row }) {
  const results = rows(item.results);
  return <><p className="score">Score <strong>{score(item.score)}</strong> <span>{results.filter(result => result.passed).length} / {results.length} passed</span></p><Cases results={results} /></>;
}

export function Evals({ api }: { api: Api }) {
  const evals = useResource(api, "/v1/evals");
  const agents = useResource(api, "/v1/agents");
  const prompts = useResource(api, "/v1/prompts");
  const models = useResource(api, "/v1/models");
  const datasets = useResource(api, "/v1/datasets");
  const [source, setSourceValue] = useState(INLINE);
  const [datasetVersion, setDatasetVersion] = useState("");
  const [datasetName, setDatasetName] = useState("");
  const [target, setTarget] = useState("agent");
  const [agentId, setAgentId] = useState("");
  const [promptName, setPromptName] = useState("");
  const [version, setVersion] = useState("");
  const [model, setModel] = useState("");
  const [scorer, setScorer] = useState("exact_match");
  const [threshold, setThreshold] = useState("1");
  const [dataset, setDataset] = useState(EXAMPLE);
  const [result, setResult] = useState<Row | null>(null);
  const action = useAction();

  const agentChoice = agentId || String(agents.rows[0]?.id ?? "");
  const agentNames = new Map(agents.rows.map(row => [String(row.id), String(row.name)]));
  const promptNames = [...new Set(prompts.rows.map(row => String(row.name)))].sort();
  const promptChoice = promptName || promptNames[0] || "";
  const promptVersions = prompts.rows.filter(row => row.name === promptChoice).sort((a, b) => Number(b.version) - Number(a.version));
  const promptLabels = [...new Set(promptVersions.flatMap(labelsOf))].sort();
  const promptRow = version.startsWith(LABEL) ? promptVersions.find(row => labelsOf(row).includes(version.slice(LABEL.length)))
    : version ? promptVersions.find(row => String(row.version) === version) : promptVersions[0];
  const saved = datasets.rows.find(row => String(row.id) === source);
  const otherFields = promptRow ? placeholders(String(promptRow.template)).filter(field => field !== "input") : [];
  const modelIds = models.rows.map(row => String(row.id));
  const modelChoice = model || modelIds[0] || "";
  const needsModel = target === "prompt" || scorer === "llm_judge";
  const ready = (target === "agent" ? Boolean(agentChoice) : Boolean(promptChoice)) && (source === INLINE || Boolean(saved));

  function setSource(value: string) { setSourceValue(value); setDatasetVersion(""); }
  function cases() {
    const parsed: unknown = JSON.parse(dataset);
    if (!Array.isArray(parsed) || !parsed.length || !parsed.every(isCase)) throw new Error("Dataset must be a non-empty JSON array of objects, each with a string input and an expected value.");
    return parsed as Row[];
  }
  function saveDataset() {
    void action.perform(async () => {
      const created = await api.request("/v1/datasets", { method: "POST", body: JSON.stringify({ name: datasetName.trim(), items: cases() }) }) as Row;
      await datasets.refresh();
      setSource(String(created.id)); setDatasetName("");
      return `Saved dataset ${String(created.name)}.`;
    });
  }
  function deleteDataset(id: string) {
    void action.perform(async () => {
      await api.request(`/v1/datasets/${segment(id)}`, { method: "DELETE" });
      setSource(INLINE);
      await datasets.refresh();
      return "Dataset deleted.";
    });
  }

  function submit() {
    void action.perform(async () => {
      const pinned = version.startsWith(LABEL) ? { prompt_label: version.slice(LABEL.length) } : version ? { prompt_version: Number(version) } : {};
      const body = {
        ...(source === INLINE ? { dataset: cases() } : { dataset_id: source, ...(datasetVersion ? { dataset_version: Number(datasetVersion) } : {}) }), scorer, threshold: Number(threshold),
        ...(target === "agent" ? { agent_id: agentChoice } : { prompt_name: promptChoice, ...pinned }),
        ...(needsModel && modelChoice ? { model: modelChoice } : {}),
      };
      setResult(await api.request("/v1/evals", { method: "POST", body: JSON.stringify(body) }) as Row);
      await evals.refresh();
    });
  }

  return <div className="stack"><div className="split">
    <div className="panel padded">
      <h2>Run an evaluation</h2>
      <p className="muted">Real inputs. Expected outputs. Measurable quality.</p>
      <ErrorBox error={action.error} /><Notice notice={action.notice} />
      <form onSubmit={e => { e.preventDefault(); submit(); }}>
        <label>Target type<select value={target} onChange={e => setTarget(e.target.value)}><option value="agent">Agent</option><option value="prompt">Prompt</option></select></label>
        {target === "agent" ? <label>Agent<select required value={agentChoice} disabled={agents.loading} onChange={e => setAgentId(e.target.value)}>
          {!agents.rows.length && <option value="">{agents.loading ? "Loading agents…" : "No agents yet"}</option>}
          {agents.rows.map(row => <option key={String(row.id)} value={String(row.id)}>{String(row.name)}</option>)}
        </select></label> : <div className="two-columns">
          <label>Prompt<select required value={promptChoice} disabled={prompts.loading} onChange={e => { setPromptName(e.target.value); setVersion(""); }}>
            {!promptNames.length && <option value="">{prompts.loading ? "Loading prompts…" : "No prompts yet"}</option>}
            {promptNames.map(name => <option key={name} value={name}>{name}</option>)}
          </select></label>
          <label>Version<select value={version} onChange={e => setVersion(e.target.value)}>
            <option value="">Latest</option>
            {promptLabels.map(name => <option key={name} value={`${LABEL}${name}`}>Label: {name}</option>)}
            {promptVersions.map(row => <option key={String(row.version)} value={String(row.version)}>v{String(row.version)}</option>)}
          </select></label>
        </div>}
        {target === "prompt" && <p className={`hint ${otherFields.length ? "run-error" : "muted"}`}>Each case’s input fills the template’s {"{input}"} placeholder.{otherFields.length ? ` This version also uses ${otherFields.map(field => `{${field}}`).join(", ")}, so its cases will fail.` : ""}</p>}
        <ResourceStatus {...(target === "agent" ? agents : prompts)} />
        <div className="two-columns">
          <label>Scorer<select value={scorer} onChange={e => setScorer(e.target.value)}>{SCORERS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label>
          <label>Pass threshold<input type="number" min={0} max={1} step={0.05} required value={threshold} onChange={e => setThreshold(e.target.value)} /></label>
        </div>
        <p className="muted hint">{SCORERS.find(([id]) => id === scorer)?.[2]} Cases pass when their score is at least the threshold.</p>
        {needsModel && <label>Model <small>{target === "agent" ? "Judges each output. The agent itself runs on its own model." : scorer === "llm_judge" ? "Runs each rendered prompt and judges its output." : "Runs each rendered prompt."}</small><select required value={modelChoice} disabled={models.loading} onChange={e => setModel(e.target.value)}>
          {!modelIds.length && <option value="">No models available</option>}
          {modelIds.map(item => <option key={item} value={item}>{item}</option>)}
        </select></label>}
        <label>Dataset source<select value={source} onChange={e => setSource(e.target.value)}>
          <option value={INLINE}>Paste JSON cases</option>
          {datasets.rows.map(row => <option key={String(row.id)} value={String(row.id)}>Saved: {String(row.name)} ({plural(Number(row.item_count) || 0, "case")})</option>)}
        </select></label>
        <ErrorBox error={datasets.error} />
        {source === INLINE ? <>
          <label>Dataset (JSON) <small>Array of {"{ \"input\": string, \"expected\": any JSON }"}; up to 1000 cases.</small><textarea className="code-input" rows={8} required value={dataset} onChange={e => setDataset(e.target.value)} spellCheck={false} /></label>
          <div className="actions">
            <label className="sr-only" htmlFor="dataset-name">Dataset name</label>
            <input id="dataset-name" maxLength={200} value={datasetName} onChange={e => setDatasetName(e.target.value)} placeholder="Name to save these cases as" />
            <button type="button" disabled={action.busy || !datasetName.trim()} onClick={saveDataset}>Save as dataset</button>
          </div>
        </> : saved && <>
          <div className="actions">
            <span className="muted">{saved.description ? `${String(saved.description)} · ` : ""}{plural(Number(saved.item_count) || 0, "case")}{saved.version ? ` · version ${String(saved.version)}` : ""}. Runs can add cases from the Agents tab.</span>
            <ConfirmButton key={source} label="Delete dataset" confirm="Delete saved dataset" disabled={action.busy} onConfirm={() => deleteDataset(source)} />
          </div>
          <DatasetVersions key={`${source}:${String(saved.version ?? "")}`} api={api} dataset={saved} value={datasetVersion} onChange={setDatasetVersion} busy={action.busy}
            onRestore={restored => void action.perform(async () => {
              await api.request(`/v1/datasets/${segment(source)}/versions/${segment(restored)}/restore`, { method: "POST" });
              setDatasetVersion("");
              await datasets.refresh();
              return `Restored ${String(saved.name)} to version ${restored} as a new version.`;
            })} />
        </>}
        <button className="primary" disabled={action.busy || !ready}>{action.busy ? "Evaluating…" : "Run evaluation →"}</button>
      </form>
    </div>
    <div className="panel padded">
      <div className="section-heading"><h2>Evaluation results</h2><button disabled={evals.loading} onClick={() => void evals.refresh()}>Refresh ↻</button></div>
      <ResourceStatus {...evals} />
      {result && <section className="run-section" aria-label="Latest result">
        <h3>Latest result</h3>
        <p className="muted">{describe(result, agentNames)}</p>
        <Outcome item={result} />
        <details className="raw"><summary>Raw result JSON</summary><Json value={result} /></details>
      </section>}
      {!evals.loading && !evals.rows.length && !result && <p className="muted">No evaluations yet. Run a dataset to establish your baseline.</p>}
      {evals.rows.map((item, i) => <details className="trace" key={String(item.id || i)}>
        <summary><strong>{describe(item, agentNames)}</strong><span className="badge">Score {score(item.score)}</span><StatusBadge status={item.status} /><small>{[time(item.created_at), String(item.id)].filter(Boolean).join(" · ")}</small></summary>
        <Outcome item={item} />
      </details>)}
    </div>
  </div>
  <OnlineEvals api={api} agents={agents.rows} models={modelIds} />
  </div>;
}

/** Pick which saved snapshot of a dataset to evaluate, and roll the dataset back to an older one. */
function DatasetVersions({ api, dataset, value, onChange, onRestore, busy }: { api: Api; dataset: Row; value: string; onChange: (version: string) => void; onRestore: (version: string) => void; busy: boolean }) {
  const versions = useResource(api, `/v1/datasets/${segment(dataset.id)}/versions`);
  const current = Number(dataset.version) || 0;
  const older = versions.rows.filter(row => Number(row.version) !== current).sort((a, b) => Number(b.version) - Number(a.version));
  return <section className="run-section dataset-versions" aria-label="Dataset versions">
    <ErrorBox error={versions.error} />
    <label>Dataset version <small>Every change to a dataset’s cases saves a new version. Pin one to compare evaluations fairly.</small><select value={value} onChange={e => onChange(e.target.value)}>
      <option value="">Current{current ? ` (v${current})` : ""}</option>
      {older.map(row => <option key={String(row.version)} value={String(row.version)}>v{String(row.version)} · {plural(Number(row.item_count) || 0, "case")} · {time(row.created_at)}</option>)}
    </select></label>
    {older.length > 0 && <ul className="results">{older.map(row => <li key={String(row.version)}>
      <strong>v{String(row.version)}</strong> <span className="muted">{plural(Number(row.item_count) || 0, "case")} · {time(row.created_at)}</span>
      <button type="button" aria-label={`Restore version ${String(row.version)}`} disabled={busy} onClick={() => onRestore(String(row.version))}>Restore</button>
    </li>)}</ul>}
  </section>;
}

const expectedLabel = (scorer: string) => scorer === "llm_judge" ? "Grading criteria" : scorer === "json_schema" ? "JSON Schema" : scorer === "regex" ? "Pattern" : "Expected output";

/** Score a sample of live runs automatically; every score is stored as run feedback. */
function OnlineEvals({ api, agents, models }: { api: Api; agents: Row[]; models: string[] }) {
  const [filter, setFilter] = useState("");
  const rules = useResource(api, `/v1/online-evals${filter ? `?agent_id=${segment(filter)}` : ""}`);
  const [agentId, setAgentId] = useState("");
  const [name, setName] = useState("");
  const [scorer, setScorer] = useState("contains");
  const [expected, setExpected] = useState("");
  const [model, setModel] = useState("");
  const [rate, setRate] = useState("1");
  const [enabled, setEnabled] = useState(true);
  const [open, setOpen] = useState("");
  const action = useAction();
  const agentChoice = agentId || String(agents[0]?.id ?? "");
  const agentNames = new Map(agents.map(row => [String(row.id), String(row.name)]));
  const modelChoice = model || models[0] || "";
  const judge = scorer === "llm_judge";

  function create() {
    void action.perform(async () => {
      const value = scorer === "json_schema" ? (() => { try { return JSON.parse(expected) as unknown; } catch { throw new Error("JSON Schema must be valid JSON."); } })() : expected;
      const body = { agent_id: agentChoice, name: name.trim(), scorer, ...(judge && !expected.trim() ? {} : { expected: value }), ...(judge && modelChoice ? { model: modelChoice } : {}), sample_rate: Number(rate), enabled };
      const created = await api.request("/v1/online-evals", { method: "POST", body: JSON.stringify(body) }) as Row;
      setName(""); setExpected("");
      await rules.refresh();
      return `Created rule ${String(created.name)}.`;
    });
  }
  function toggle(rule: Row) {
    void action.perform(async () => {
      await api.request(`/v1/online-evals/${segment(rule.id)}`, { method: "PATCH", body: JSON.stringify({ enabled: !rule.enabled }) });
      await rules.refresh();
      return `${rule.enabled ? "Paused" : "Resumed"} ${String(rule.name)}.`;
    });
  }
  function remove(rule: Row) {
    void action.perform(async () => {
      await api.request(`/v1/online-evals/${segment(rule.id)}`, { method: "DELETE" });
      if (open === rule.id) setOpen("");
      await rules.refresh();
      return `Deleted rule ${String(rule.name)}.`;
    });
  }

  return <section className="panel padded" aria-label="Online evaluation">
    <div className="section-heading">
      <div><h2>Online evaluation</h2><small>Score a sample of real agent runs as they finish. Scores appear as run feedback.</small></div>
      <div className="actions">
        <label className="inline">Show<select aria-label="Filter rules by agent" value={filter} onChange={e => setFilter(e.target.value)}>
          <option value="">All agents</option>
          {agents.map(row => <option key={String(row.id)} value={String(row.id)}>{String(row.name)}</option>)}
        </select></label>
        <button disabled={rules.loading} onClick={() => void rules.refresh()}>Refresh ↻</button>
      </div>
    </div>
    <ErrorBox error={action.error} /><Notice notice={action.notice} />
    <form className="online-form" aria-label="New online evaluation rule" onSubmit={e => { e.preventDefault(); create(); }}>
      <div className="two-columns">
        <label>Agent to monitor<select required value={agentChoice} onChange={e => setAgentId(e.target.value)}>
          {!agents.length && <option value="">No agents yet</option>}
          {agents.map(row => <option key={String(row.id)} value={String(row.id)}>{String(row.name)}</option>)}
        </select></label>
        <label>Rule name<input required maxLength={200} value={name} onChange={e => setName(e.target.value)} placeholder="Cites a source" /></label>
      </div>
      <div className="two-columns">
        <label>Scoring method<select value={scorer} onChange={e => setScorer(e.target.value)}>{SCORERS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label>
        <label>Sample rate <small>0–1. Share of finished runs to score.</small><input type="number" min={0} max={1} step={0.05} required value={rate} onChange={e => setRate(e.target.value)} /></label>
      </div>
      <label>{expectedLabel(scorer)} <small>{judge ? "Optional. What a good answer looks like; the judge scores each output from 0 to 1." : SCORERS.find(([id]) => id === scorer)?.[2]}</small>
        <textarea className={scorer === "json_schema" ? "code-input" : undefined} rows={scorer === "json_schema" ? 4 : 2} required={!judge} value={expected} onChange={e => setExpected(e.target.value)} spellCheck={scorer !== "json_schema" && scorer !== "regex"} /></label>
      {judge && <label>Judge model<select required value={modelChoice} onChange={e => setModel(e.target.value)}>
        {!models.length && <option value="">No models available</option>}
        {models.map(item => <option key={item} value={item}>{item}</option>)}
      </select></label>}
      <div className="actions">
        <label className="check"><input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} /> Start scoring immediately</label>
        <button className="primary" disabled={action.busy || !agentChoice || !name.trim()}>Create rule</button>
      </div>
    </form>
    <ResourceStatus {...rules} />
    {!rules.loading && !rules.error && !rules.rows.length && <p className="muted">No online evaluation rules{filter ? " for this agent" : ""} yet.</p>}
    {rules.rows.length > 0 && <div className="table-wrap"><table>
      <thead><tr><th>Rule</th><th>Agent</th><th className="fit">Scorer</th><th className="fit">Sample</th><th className="fit">Scored</th><th className="fit">Average</th><th className="fit">State</th><th><span className="sr-only">Actions</span></th></tr></thead>
      <tbody>{rules.rows.map(rule => <OnlineRule key={String(rule.id)} api={api} rule={rule} agent={agentNames.get(String(rule.agent_id)) ?? String(rule.agent_id)} open={open === rule.id} busy={action.busy}
        onOpen={() => setOpen(open === rule.id ? "" : String(rule.id))} onToggle={() => toggle(rule)} onDelete={() => remove(rule)} />)}</tbody>
    </table></div>}
  </section>;
}

function OnlineRule({ api, rule, agent, open, busy, onOpen, onToggle, onDelete }: { api: Api; rule: Row; agent: string; open: boolean; busy: boolean; onOpen: () => void; onToggle: () => void; onDelete: () => void }) {
  const label = String(rule.name);
  return <>
    <tr>
      <td className="words">{label}<small><code>{String(rule.id)}</code></small></td>
      <td>{agent}</td>
      <td className="fit">{SCORERS.find(([id]) => id === rule.scorer)?.[1] ?? String(rule.scorer)}</td>
      <td className="fit">{`${Math.round(Number(rule.sample_rate ?? 1) * 100)}%`}</td>
      <td className="fit">{Number(rule.scored) || 0}</td>
      <td className="fit">{score(rule.average_score)}</td>
      <td className="fit"><span className={`badge ${rule.enabled ? "status-completed" : ""}`}>{rule.enabled ? "Active" : "Paused"}</span></td>
      <td><div className="actions row-actions">
        <button type="button" aria-expanded={open} aria-label={`${open ? "Hide" : "Show"} results for ${label}`} onClick={onOpen}>Results</button>
        <button type="button" aria-label={`${rule.enabled ? "Pause" : "Resume"} ${label}`} disabled={busy} onClick={onToggle}>{rule.enabled ? "Pause" : "Resume"}</button>
        <ConfirmButton label="Delete" confirm="Delete rule" name={`Delete rule ${label}`} disabled={busy} onConfirm={onDelete} />
      </div></td>
    </tr>
    {open && <tr className="detail-row"><td colSpan={8}><OnlineResults api={api} rule={rule} /></td></tr>}
  </>;
}

function OnlineResults({ api, rule }: { api: Api; rule: Row }) {
  const results = useResource(api, `/v1/online-evals/${segment(rule.id)}/results`);
  return <div aria-label={`Results for ${String(rule.name)}`} role="region">
    <ResourceStatus {...results} />
    {!results.loading && !results.error && !results.rows.length && <p className="muted">No runs scored yet.</p>}
    {results.rows.length > 0 && <ul className="results">{results.rows.map(item => <li key={String(item.id)}>
      <span className={`badge ${Number(item.score) >= 0.5 ? "status-completed" : "status-failed"}`}>{score(item.score)}</span>
      <code>{String(item.run_id)}</code>
      {typeof item.comment === "string" && item.comment && <span className="muted"> {clip(item.comment, 200)}</span>}
      <small className="muted"> {time(item.created_at)}</small>
    </li>)}</ul>}
  </div>;
}
