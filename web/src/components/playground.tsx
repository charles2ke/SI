"use client";

import { useEffect, useRef, useState } from "react";
import { streamChat, type Api } from "@/lib/api";
import { ErrorBox, ResourceStatus, useResource } from "@/components/common";

type Message = { role: "user" | "assistant"; content: string };

/** Request overrides from the Options panel; blank fields keep the server defaults. */
function sampling(temperature: string, maxTokens: string) {
  const overrides: { temperature?: number; max_tokens?: number } = {};
  if (temperature.trim()) {
    const value = Number(temperature);
    if (!(value >= 0 && value <= 2)) throw new Error("Temperature must be between 0 and 2.");
    overrides.temperature = value;
  }
  if (maxTokens.trim()) {
    const value = Number(maxTokens);
    if (!Number.isInteger(value) || value < 1 || value > 32768) throw new Error("Max tokens must be a whole number from 1 to 32768.");
    overrides.max_tokens = value;
  }
  return overrides;
}

export function Playground({ api }: { api: Api }) {
  const models = useResource(api, "/v1/models");
  const [model, setModel] = useState("");
  const [input, setInput] = useState("");
  const [messages, setMessages] = useState<Message[]>([]);
  const [system, setSystem] = useState("");
  const [temperature, setTemperature] = useState("");
  const [maxTokens, setMaxTokens] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const abort = useRef<AbortController | null>(null);
  const selected = model || String(models.rows[0]?.id || "");
  const configured = [system.trim() && "system prompt", temperature.trim() && `temperature ${temperature.trim()}`, maxTokens.trim() && `max ${maxTokens.trim()} tokens`].filter(Boolean).join(" · ");
  useEffect(() => () => abort.current?.abort(), []);
  async function send() {
    if (!input.trim() || !selected || busy) return;
    let overrides: ReturnType<typeof sampling>;
    try { overrides = sampling(temperature, maxTokens); }
    catch (e) { setError((e as Error).message); return; }
    const history: Message[] = [...messages, { role: "user", content: input.trim() }];
    setMessages([...history, { role: "assistant", content: "" }]); setInput(""); setBusy(true); setError("");
    const controller = new AbortController(); abort.current = controller;
    const prompt = system.trim() ? [{ role: "system", content: system.trim() }] : [];
    try {
      await streamChat(api, { model: selected, messages: [...prompt, ...history], stream: true, ...overrides }, controller.signal, chunk => {
        setMessages(current => current.map((m, i) => i === current.length - 1 ? { ...m, content: m.content + chunk } : m));
      });
    } catch (e) { if ((e as Error).name !== "AbortError") setError((e as Error).message); }
    finally { setBusy(false); }
  }
  return <div className="panel chat">
    <div className="panel-heading"><div><span className="status-dot" /><strong>Chat playground</strong></div><div className="actions"><label>Model <select aria-label="Model" value={selected} onChange={e => setModel(e.target.value)} disabled={busy || models.loading}>{!models.rows.length && <option value="">No models available</option>}{models.rows.map(m => <option key={String(m.id)} value={String(m.id)}>{String(m.id)}</option>)}</select></label><button type="button" className="subtle" disabled={busy || !messages.length} onClick={() => { setMessages([]); setError(""); }}>Clear conversation</button></div></div>
    <details className="options">
      <summary>Options{configured && <small>{configured}</small>}</summary>
      <label>System prompt <small>Sent first with every message in this conversation.</small><textarea rows={3} maxLength={100000} value={system} onChange={e => setSystem(e.target.value)} placeholder="You are a concise assistant." /></label>
      <div className="two-columns">
        <label>Temperature <small>0–2; blank uses the server default (0). Some models ignore it.</small><input type="number" min={0} max={2} step={0.1} value={temperature} onChange={e => setTemperature(e.target.value)} placeholder="0" /></label>
        <label>Max tokens <small>1–32768; blank uses the server default (512, or 8,192 for Ergo).</small><input type="number" min={1} max={32768} step={1} value={maxTokens} onChange={e => setMaxTokens(e.target.value)} placeholder="512" /></label>
      </div>
    </details>
    <ResourceStatus {...models} /><ErrorBox error={error} />
    <div className="messages" role="log" aria-label="Conversation" aria-live="polite">
      {!messages.length && <div className="chat-empty"><span className="orb" aria-hidden="true">✳</span><h2>What will you build today?</h2><p className="muted">Talk to a model. Test an idea. Find a new direction.</p><div className="chips">{["Explain a complex idea", "Help me plan a project", "Explore a new perspective"].map(s => <button key={s} onClick={() => setInput(s)}>{s} ↗</button>)}</div></div>}
      {messages.map((message, i) => <article className={`message ${message.role}`} key={i}><span className="message-avatar">{message.role === "user" ? "You" : "SI"}</span><div><strong>{message.role === "user" ? "You" : selected}</strong><p>{message.content || (busy ? "Thinking…" : "No text returned.")}</p></div></article>)}
    </div>
    <form className="composer" onSubmit={e => { e.preventDefault(); void send(); }}><label className="sr-only" htmlFor="chat-input">Message</label><textarea id="chat-input" aria-describedby="chat-hint" placeholder="Send a message to your model…" value={input} onChange={e => setInput(e.target.value)} onKeyDown={e => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void send(); } }} rows={3} /><div><small id="chat-hint">Enter to send · Shift+Enter for a new line · Not saved in this browser</small>{busy ? <button type="button" onClick={() => abort.current?.abort()}>Stop generation</button> : <button className="primary" disabled={!selected || !input.trim()} type="submit">Send message ↑</button>}</div></form>
  </div>;
}
