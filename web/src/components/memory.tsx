"use client";

import { useState } from "react";
import type { Api, Row } from "@/lib/api";
import { ConfirmButton, ErrorBox, Notice, ResourceStatus, clip, segment, time, useAction, useResource } from "@/components/common";

const LIMIT = 100;
const memories = (count: number) => `${count} ${count === 1 ? "memory" : "memories"}`;

export function MemoryView({ api }: { api: Api }) {
  const sessions = useResource(api, "/v1/memory/sessions");
  const [chosen, setChosen] = useState("");
  const [draft, setDraft] = useState("");
  const [content, setContent] = useState("");
  const [role, setRole] = useState("user");
  const [longTerm, setLongTerm] = useState(false);
  const [includeLongTerm, setIncludeLongTerm] = useState(false);
  const action = useAction();
  const selected = chosen || String(sessions.rows[0]?.session_id ?? "");
  const recalled = useResource(api, selected ? `/v1/memory?${new URLSearchParams({ session_id: selected, limit: String(LIMIT) })}` : null);
  const summary = sessions.rows.find(row => String(row.session_id) === selected);

  function open(next: string) { setChosen(next); setIncludeLongTerm(false); action.setError(""); action.setNotice(""); }
  async function reload() { await Promise.all([sessions.refresh(), recalled.refresh()]); }
  // Each action pins its session so the view doesn't jump when the session list changes.
  function add() {
    const session = selected;
    setChosen(session);
    void action.perform(async () => {
      await api.request("/v1/memory", { method: "POST", body: JSON.stringify({ session_id: session, content: content.trim(), role, long_term: longTerm }) });
      setContent(""); setLongTerm(false);
      await reload();
      return "Memory saved.";
    });
  }
  function forget(row: Row) {
    const session = selected;
    setChosen(session);
    void action.perform(async () => {
      await api.request(`/v1/memory/${segment(row.id)}`, { method: "DELETE" });
      await reload();
      return "Memory forgotten.";
    });
  }
  function clear() {
    const session = selected;
    setChosen(session);
    void action.perform(async () => {
      const result = await api.request(`/v1/memory?${new URLSearchParams({ session_id: session, include_long_term: String(includeLongTerm) })}`, { method: "DELETE" }) as Row;
      setIncludeLongTerm(false);
      await reload();
      return `Deleted ${memories(Number(result?.deleted ?? 0))}.`;
    });
  }

  return <div className="split">
    <div className="panel padded">
      <div className="section-heading"><h2>Sessions</h2><button disabled={sessions.loading || action.busy} onClick={() => void sessions.refresh()}>Refresh ↻</button></div>
      <p className="muted">Agent runs with a session ID remember each exchange. Long-term memories are recalled by every session.</p>
      <form className="filters" onSubmit={e => { e.preventDefault(); if (!action.busy) { open(draft.trim()); setDraft(""); } }}>
        <label>Session ID<input required disabled={action.busy} maxLength={200} value={draft} onChange={e => setDraft(e.target.value)} placeholder="support-42" /></label>
        <button disabled={action.busy || !draft.trim()}>Open session</button>
      </form>
      <ResourceStatus {...sessions} />
      <div className="run-section">
        {!sessions.loading && !sessions.error && !sessions.rows.length && <p className="muted">No memories yet. Run an agent with a session ID, or open a session to add one.</p>}
        {sessions.rows.map(row => <button key={String(row.session_id)} disabled={action.busy} className={`list-item ${selected === row.session_id ? "selected" : ""}`} onClick={() => open(String(row.session_id))}>
          <strong>{String(row.session_id)}</strong>
          <small>{[memories(Number(row.memories ?? 0)), Number(row.long_term) ? `${String(row.long_term)} long-term` : "", time(row.last_at)].filter(Boolean).join(" · ")}</small>
        </button>)}
      </div>
    </div>
    <div className="panel padded">
      <h2>{selected || "Conversation memory"}</h2>
      <ErrorBox error={action.error} /><Notice notice={action.notice} />
      {selected ? <>
        <p className="muted">{summary ? `${memories(Number(summary.memories ?? 0))} stored in this session. ` : "Nothing stored in this session yet. "}Agents recall the newest memories of their session plus long-term ones; this shows up to {LIMIT}, oldest first.</p>
        <ResourceStatus {...recalled} />
        {!recalled.loading && !recalled.error && !recalled.rows.length && <p className="muted">Nothing to recall.</p>}
        <ol className="results memories" aria-label="Recalled memories">{recalled.rows.map(row => <li key={String(row.id)}>
          <div className="section-heading">
            <span><span className="badge">{String(row.role)}</span>{Boolean(row.long_term) && <span className="badge shared">long-term{row.session_id !== selected ? ` · from ${String(row.session_id)}` : ""}</span>}<small>{time(row.created_at)}</small></span>
            <ConfirmButton label="Forget" confirm="Forget memory" name={`Forget “${clip(row.content, 40)}”`} disabled={action.busy} onConfirm={() => forget(row)} />
          </div>
          <p>{String(row.content ?? "")}</p>
        </li>)}</ol>
        <form className="run-section" onSubmit={e => { e.preventDefault(); if (!action.busy) add(); }}>
          <h3>Add a memory</h3>
          <label>Content<textarea rows={3} required disabled={action.busy} maxLength={100000} value={content} onChange={e => setContent(e.target.value)} placeholder="The customer prefers email follow-ups." /></label>
          <div className="actions">
            <label className="inline">Role<select disabled={action.busy} value={role} onChange={e => setRole(e.target.value)}><option value="user">User</option><option value="assistant">Assistant</option></select></label>
            <label className="check"><input type="checkbox" disabled={action.busy} checked={longTerm} onChange={e => setLongTerm(e.target.checked)} /><span><strong>Long-term</strong><small>Recalled by every session</small></span></label>
          </div>
          <button className="primary" disabled={action.busy || !content.trim()}>Save memory</button>
        </form>
        <section className="run-section" aria-label="Clear this session">
          <h3>Clear this session</h3>
          <p className="muted">Deletes the memories stored in this session. Long-term memories it created stay unless you include them.</p>
          <label className="check"><input type="checkbox" disabled={action.busy} checked={includeLongTerm} onChange={e => setIncludeLongTerm(e.target.checked)} /><span>Also delete long-term memories created in this session</span></label>
          <ConfirmButton key={selected} label="Clear session" confirm={includeLongTerm ? "Delete all its memories" : "Delete session memories"} disabled={action.busy} onConfirm={clear} />
        </section>
      </> : <p className="muted">Choose a session, or open one by ID, to see and edit what agents remember.</p>}
    </div>
  </div>;
}
