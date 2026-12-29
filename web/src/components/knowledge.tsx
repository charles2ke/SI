"use client";

import { useEffect, useRef, useState } from "react";
import { list, type Api, type Row } from "@/lib/api";
import { ConfirmButton, ErrorBox, Notice, ResourceStatus, clip, plural, segment, time, useAction, useResource } from "@/components/common";

const chunks = (collection: Row | undefined) => typeof collection?.chunks === "number" ? plural(collection.chunks, "chunk") : "";
const documentCount = (collection: Row | undefined) => typeof collection?.documents === "number" ? plural(collection.documents, "document") : "";
function size(value: unknown) {
  const bytes = Number(value) || 0;
  return bytes < 1024 ? `${bytes} B` : bytes < 1024 ** 2 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1024 ** 2).toFixed(1)} MB`;
}

export function Knowledge({ api }: { api: Api }) {
  const collections = useResource(api, "/v1/collections");
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [renaming, setRenaming] = useState<string | null>(null);
  const [url, setUrl] = useState("");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState("5");
  const [results, setResults] = useState<Row[] | null>(null);
  const searchRequest = useRef(0);
  const action = useAction();
  const selected = id || String(collections.rows[0]?.id || "");
  const selectedRef = useRef(selected);
  useEffect(() => { selectedRef.current = selected; }, [selected]);
  const collection = collections.rows.find(row => String(row.id) === selected);
  const stale = Number(collection?.stale_chunks) || 0;
  const base = `/v1/collections/${segment(selected)}`;
  const documents = useResource(api, selected ? `${base}/documents` : null);
  const tracked = documents.rows.reduce((total, row) => total + (Number(row.chunks) || 0), 0);
  // Compare only settled counts; mid-refresh, one list can be newer than the other.
  const untracked = typeof collection?.chunks === "number" && documents.value !== null && !documents.loading && !collections.loading ? collection.chunks - tracked : 0;

  function choose(next: string) {
    searchRequest.current += 1;
    selectedRef.current = next || String(collections.rows[0]?.id || "");
    setId(next); setResults(null); setRenaming(null); action.setError(""); action.setNotice("");
  }
  /** Refresh counts, and the document list if the user is still looking at the changed collection. */
  async function refreshAfter(target: string) {
    await Promise.all([collections.refresh(), selectedRef.current === target ? documents.refresh() : undefined]);
  }
  function create() {
    void action.perform(async () => {
      const created = await api.request("/v1/collections", { method: "POST", body: JSON.stringify({ name }) }) as Row;
      setId(String(created.id)); setName(""); setResults(null);
      await collections.refresh();
      return `Created ${String(created.name)}.`;
    });
  }
  function rename() {
    const next = (renaming ?? "").trim();
    void action.perform(async () => {
      const updated = await api.request(base, { method: "PATCH", body: JSON.stringify({ name: next }) }) as Row;
      setRenaming(null);
      await collections.refresh();
      return `Renamed to ${String(updated.name)}.`;
    });
  }
  function upload(form: HTMLFormElement) {
    const data = new FormData(form);
    const target = selected;
    void action.perform(async () => {
      const uploaded = await api.request(`${base}/documents`, { method: "POST", body: data }) as Row;
      form.reset();
      await refreshAfter(target);
      return `Document uploaded. ${plural(Number(uploaded?.chunks ?? 0), "chunk")} indexed.`;
    });
  }
  function importUrl() {
    const target = selected;
    void action.perform(async () => {
      const imported = await api.request(`${base}/urls`, { method: "POST", body: JSON.stringify({ url }) }) as Row;
      setUrl("");
      await refreshAfter(target);
      return `Imported ${String(imported.url ?? url)}. ${plural(Number(imported.chunks ?? 0), "chunk")} indexed.`;
    });
  }
  function removeDocument(document: Row) {
    const target = selected;
    void action.perform(async () => {
      await api.request(`${base}/documents/${segment(document.id)}`, { method: "DELETE" });
      await refreshAfter(target);
      return `Removed ${clip(document.name, 80)}.`;
    });
  }
  /** The API embeds a limited number of chunks per call, so repeat until none are left. */
  function reembed() {
    const target = selected;
    void action.perform(async () => {
      let total = 0, remaining = 0;
      try {
        do {
          const batch = await api.request(`${base}/reembed`, { method: "POST" }) as Row;
          remaining = Number(batch.remaining) || 0;
          if (!Number(batch.reembedded)) break;
          total += Number(batch.reembedded);
        } while (remaining > 0);
      } finally { await refreshAfter(target); }
      return `Re-embedded ${plural(total, "chunk")}.${remaining ? ` ${plural(remaining, "chunk")} left; try again.` : ""}`;
    });
  }
  function search() {
    const target = selected;
    const request = ++searchRequest.current;
    void action.perform(async () => {
      const result = await api.request(`${base}/search`, { method: "POST", body: JSON.stringify({ query, limit: Number(limit) }) });
      if (request === searchRequest.current && target === selectedRef.current) setResults(list(result));
    });
  }
  function remove() {
    void action.perform(async () => {
      await api.request(base, { method: "DELETE" });
      choose("");
      await collections.refresh();
      return "Collection deleted.";
    });
  }

  return <div className="split">
    <div className="panel padded">
      <h2>Knowledge bases</h2>
      <ResourceStatus {...collections} />
      <form onSubmit={e => { e.preventDefault(); create(); }}>
        <label>Collection name<input required maxLength={200} value={name} onChange={e => setName(e.target.value)} placeholder="Product documentation" /></label>
        <button disabled={action.busy || !name.trim()}>+ Create collection</button>
      </form>
      <div className="run-section">
        {!collections.loading && !collections.rows.length && <p className="muted">No collections yet.</p>}
        {collections.rows.map(row => <button key={String(row.id)} className={`list-item ${selected === row.id ? "selected" : ""}`} onClick={() => choose(String(row.id))}><strong>{String(row.name)}</strong><small>{[documentCount(row), chunks(row), String(row.id)].filter(Boolean).join(" · ")}</small></button>)}
      </div>
    </div>
    <div className="panel padded">
      <div className="section-heading">
        <h2>{collection ? String(collection.name) : "Explore your knowledge"}</h2>
        {collection && <div className="actions">
          <button type="button" disabled={action.busy} onClick={() => setRenaming(String(collection.name))}>Rename</button>
          <ConfirmButton key={selected} label="Delete collection" confirm="Delete collection and chunks" disabled={action.busy} onConfirm={remove} />
        </div>}
      </div>
      {collection && renaming !== null && <form className="filters" onSubmit={e => { e.preventDefault(); rename(); }}>
        <label>New name<input required maxLength={200} value={renaming} onChange={e => setRenaming(e.target.value)} autoFocus /></label>
        <button className="primary" disabled={action.busy || !renaming.trim()}>Save name</button>
        <button type="button" className="subtle" onClick={() => setRenaming(null)}>Cancel</button>
      </form>}
      <ErrorBox error={action.error} /><Notice notice={action.notice} />
      {selected ? <>
        <p className="muted">{chunks(collection) ? `${[documentCount(collection), chunks(collection)].filter(Boolean).join(", ")} indexed. ` : ""}Add documents or web pages, then search for relevant passages. Collections used by agents can’t be deleted.</p>
        {stale > 0 && <div className="actions" role="group" aria-label="Outdated embeddings">
          <span className="badge warn">{plural(stale, "chunk")} outdated</span>
          <span className="muted">Indexed with another embedding model, so only keyword search finds {stale === 1 ? "it" : "them"}.</span>
          <button type="button" disabled={action.busy} onClick={reembed}>{action.busy ? "Working…" : "Re-embed"}</button>
        </div>}
        <form onSubmit={e => { e.preventDefault(); upload(e.currentTarget); }}>
          <label>Document<input type="file" name="file" required /></label>
          <button disabled={action.busy}>Upload document ↑</button>
        </form>
        <form className="run-section" onSubmit={e => { e.preventDefault(); importUrl(); }}>
          <label>Web page URL <small>Only hosts on the server’s HTTP_ALLOWED_HOSTS allowlist can be fetched.</small><input type="url" required maxLength={8192} value={url} onChange={e => setUrl(e.target.value)} placeholder="https://docs.example.com/guide" /></label>
          <button disabled={action.busy || !url.trim()}>Import URL ↓</button>
        </form>
        <section className="run-section" aria-label="Documents">
          <h3>Documents {documents.value !== null && <small>{plural(documents.rows.length, "document")}</small>}</h3>
          <ResourceStatus {...documents} />
          {!documents.loading && !documents.error && !documents.rows.length && <p className="muted">No documents yet.</p>}
          {documents.rows.length > 0 && <div className="table-wrap"><table>
            <thead><tr><th>Name</th><th className="fit">Source</th><th className="fit">Chunks</th><th className="fit">Size</th><th className="fit">Added</th><th className="fit"><span className="sr-only">Actions</span></th></tr></thead>
            <tbody>{documents.rows.map(row => <tr key={String(row.id)}>
              <td>{clip(row.name, 120)}</td>
              <td className="fit"><span className="badge">{row.source === "url" ? "Web page" : "Upload"}</span></td>
              <td className="fit">{String(row.chunks ?? 0)}</td>
              <td className="fit">{size(row.bytes)}</td>
              <td className="fit">{time(row.created_at)}</td>
              <td className="fit"><ConfirmButton label="Remove" confirm="Remove document" name={`Remove ${clip(row.name, 80)}`} disabled={action.busy} onConfirm={() => removeDocument(row)} /></td>
            </tr>)}</tbody>
          </table></div>}
          {untracked > 0 && <p className="muted hint">{plural(untracked, "chunk")} {untracked === 1 ? "was" : "were"} indexed before SI tracked documents. They stay searchable and are deleted with the collection.</p>}
        </section>
        <form className="run-section" onSubmit={e => { e.preventDefault(); search(); }}>
          <div className="two-columns wide-first">
            <label>Search query<input value={query} required maxLength={10000} onChange={e => setQuery(e.target.value)} placeholder="What would you like to find?" /></label>
            <label>Results<input type="number" min={1} max={50} required value={limit} onChange={e => setLimit(e.target.value)} /></label>
          </div>
          <button className="primary" disabled={action.busy || !query.trim()}>{action.busy ? "Working…" : "Search knowledge →"}</button>
        </form>
        {results && <section className="run-section" aria-label="Search results">
          <h3>Results <small>{plural(results.length, "passage")}</small></h3>
          {!results.length && <p className="muted">No matching passages.</p>}
          <ol className="results">{results.map((result, i) => <li key={String(result.id ?? i)}>
            <span className="badge">Score {typeof result.score === "number" ? result.score.toFixed(3) : "—"}</span><small>{result.document_name ? clip(result.document_name, 120) : "Indexed before document tracking"}</small>
            <p>{String(result.text ?? "")}</p>
          </li>)}</ol>
        </section>}
      </> : <p className="muted">Create a collection to upload documents and search.</p>}
    </div>
  </div>;
}
