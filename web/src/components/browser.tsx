"use client";

import { useEffect, useRef, useState, type MouseEvent } from "react";
import { ApiError, type Api, type Row } from "@/lib/api";
import { ConfirmButton, ErrorBox, Notice, ResourceStatus, segment, useAction, useResource } from "@/components/common";

// Polls stay well inside the per-project rate limit of 120 requests a minute.
const POLL_MS = 2000;
const KEYS = ["Enter", "Tab", "Escape", "Backspace"];
const VIEWPORT = { width: 1280, height: 800 };

/** Where a pending batch of computer actions will point, numbered in order. */
function points(actions: Row[]) {
  return actions.flatMap(action => {
    const type = String(action.type);
    if (type === "drag") return (Array.isArray(action.path) ? action.path as Row[] : []).map(point => ({ type, x: Number(point.x), y: Number(point.y) }));
    return typeof action.x === "number" && typeof action.y === "number" ? [{ type, x: action.x, y: action.y }] : [];
  }).filter(point => Number.isFinite(point.x) && Number.isFinite(point.y));
}

/** The browser service reports seconds since the epoch. */
function since(value: unknown) {
  return typeof value === "number" ? new Date(value * 1000).toLocaleTimeString() : "";
}

export function Browser({ api }: { api: Api }) {
  const sessions = useResource(api, "/v1/browser-sessions");
  const configured = (sessions.value as Row | null)?.configured !== false;
  const [chosen, setChosen] = useState("");
  const [url, setUrl] = useState("");
  const action = useAction();
  const selected = chosen || String(sessions.rows[0]?.id ?? "");

  function open() {
    void action.perform(async () => {
      const state = await api.request("/v1/browser-sessions", { method: "POST", body: JSON.stringify(url.trim() ? { url: url.trim() } : {}) }) as Row;
      setUrl(""); setChosen(String(state.id));
      await sessions.refresh();
      return state.error ? String(state.error) : "Browser session opened.";
    });
  }

  if (sessions.value !== null && !configured) return <div className="panel padded">
    <h2>Browser not configured</h2>
    <p className="muted">Computer use needs the browser service. Start it with <code>docker compose --profile browser up</code>, or set <code>SI_BROWSER_URL</code> and <code>SI_BROWSER_TOKEN</code> on the API and worker.</p>
  </div>;

  return <div className="split">
    <div className="panel padded">
      <div className="section-heading"><h2>Sessions</h2><button disabled={sessions.loading || action.busy} onClick={() => void sessions.refresh()}>Refresh ↻</button></div>
      <p className="muted">Agents with the <code>computer</code> tool look at screenshots and act with the mouse and keyboard. Every batch of actions needs approval. Watch here, or take over at any time.</p>
      <ErrorBox error={action.error} /><Notice notice={action.notice} />
      <form className="filters" onSubmit={e => { e.preventDefault(); if (!action.busy) open(); }}>
        <label>Start page <small>Optional</small><input type="url" disabled={action.busy} maxLength={8192} value={url} onChange={e => setUrl(e.target.value)} placeholder="https://example.com" /></label>
        <button disabled={action.busy}>Open browser</button>
      </form>
      <ResourceStatus {...sessions} />
      <div className="run-section">
        {!sessions.loading && !sessions.error && !sessions.rows.length && <p className="muted">No open browsers. Open one, or run an agent with the computer tool.</p>}
        {sessions.rows.map(row => <button key={String(row.id)} disabled={action.busy} className={`list-item ${selected === row.id ? "selected" : ""}`} onClick={() => setChosen(String(row.id))}>
          <strong>{String(row.title || row.url || row.id)}</strong>
          <small>{[String(row.id), since(row.last_used_at) && `active ${since(row.last_used_at)}`].filter(Boolean).join(" · ")}</small>
        </button>)}
      </div>
    </div>
    <div className="panel padded">
      {selected ? <BrowserView key={selected} api={api} id={selected} onClosed={() => { setChosen(""); void sessions.refresh(); }} /> : <><h2>Live view</h2><p className="muted">Choose a session to watch it and take over.</p></>}
    </div>
  </div>;
}

/** Live screenshot of one session; when interactive, clicks on the image become clicks in the browser. */
export function BrowserView({ api, id, interactive = true, targets = [], onClosed }: { api: Api; id: string; interactive?: boolean; targets?: Row[]; onClosed?: () => void }) {
  const [state, setState] = useState<Row | null>(null);
  const [pollError, setPollError] = useState("");
  const [missing, setMissing] = useState(false);
  const [address, setAddress] = useState("");
  const [typed, setTyped] = useState("");
  const action = useAction();
  const busy = useRef(false);
  const pollGeneration = useRef(0);
  const path = `/v1/browser-sessions/${segment(id)}`;

  useEffect(() => {
    const controller = new AbortController();
    let pollInFlight = false;
    async function poll() {
      if (busy.current || pollInFlight || document.hidden) return;
      pollInFlight = true;
      const generation = pollGeneration.current;
      try {
        const next = await api.request(path, { signal: controller.signal }) as Row;
        if (!controller.signal.aborted && generation === pollGeneration.current && !busy.current) { setState(next); setPollError(""); setMissing(false); }
      } catch (e) {
        if (controller.signal.aborted || generation !== pollGeneration.current || busy.current) return;
        if ((e as Error).name === "AbortError") return;
        // A run's own browser opens with its first approved action.
        if (e instanceof ApiError && e.status === 404) { setState(null); setPollError(""); setMissing(true); }
        else setPollError((e as Error).message);
      } finally {
        pollInFlight = false;
      }
    }
    void poll();
    const timer = setInterval(() => void poll(), POLL_MS);
    return () => { clearInterval(timer); controller.abort(); };
  }, [api, path]);

  function act(actions: Row[]) {
    if (busy.current) return;
    busy.current = true;
    pollGeneration.current += 1;
    void action.perform(async () => {
      try {
        const next = await api.request(`${path}/actions`, { method: "POST", body: JSON.stringify({ actions }) }) as Row;
        setState(next);
        if (next.error) throw new Error(String(next.error));
      } finally { busy.current = false; }
    });
  }
  const viewport = (state?.viewport ?? VIEWPORT) as { width: number; height: number };
  function click(e: MouseEvent<HTMLImageElement>) {
    const box = e.currentTarget.getBoundingClientRect();
    const x = Math.round((e.clientX - box.left) * viewport.width / box.width);
    const y = Math.round((e.clientY - box.top) * viewport.height / box.height);
    act([{ type: "click", x, y }]);
  }
  function close() {
    void action.perform(async () => {
      await api.request(path, { method: "DELETE" });
      onClosed?.();
    });
  }

  const image = typeof state?.screenshot === "string" ? state.screenshot : "";
  return <section className="browser" aria-label="Browser session">
    <div className="section-heading"><h2>{String(state?.title || "Live view")}</h2><small>{id}{state?.busy ? " · agent acting" : ""}</small></div>
    <ErrorBox error={action.error} /><ErrorBox error={pollError} />
    {interactive && <form className="browser-bar" onSubmit={e => { e.preventDefault(); if (address.trim()) { act([{ type: "navigate", url: address.trim() }]); setAddress(""); } }}>
      <button type="button" aria-label="Back" disabled={action.busy} onClick={() => act([{ type: "back" }])}>←</button>
      <button type="button" aria-label="Forward" disabled={action.busy} onClick={() => act([{ type: "forward" }])}>→</button>
      <label className="sr-only" htmlFor={`address-${id}`}>Address</label>
      <input id={`address-${id}`} disabled={action.busy} maxLength={8192} value={address} onChange={e => setAddress(e.target.value)} placeholder={String(state?.url ?? "https://")} />
      <button disabled={action.busy || !address.trim()}>Go</button>
    </form>}
    {!interactive && typeof state?.url === "string" && <p className="muted browser-url">{state.url}</p>}
    {image
      ? <div className="screen-frame">
        {/* eslint-disable-next-line @next/next/no-img-element -- live data URL screenshots cannot use next/image. */}
        <img className={`screen ${interactive ? "interactive" : ""}`} src={image} alt={`Screenshot of ${String(state?.title || state?.url || "the page")}`} onClick={interactive && !action.busy ? click : undefined} />
        {points(targets).map((point, i) => <span key={i} className="target" title={`${point.type} at ${point.x}, ${point.y}`} style={{ left: `${point.x * 100 / viewport.width}%`, top: `${point.y * 100 / viewport.height}%` }}>{i + 1}</span>)}
      </div>
      : <p role="status" className="muted">{missing ? "This browser is not open yet. It opens with the first approved action." : pollError ? "No screenshot." : "Loading screenshot…"}</p>}
    {interactive && <>
      <p className="muted">Click the screenshot to click in the browser.</p>
      <form className="actions" onSubmit={e => { e.preventDefault(); if (typed) { act([{ type: "type", text: typed }]); setTyped(""); } }}>
        <label className="sr-only" htmlFor={`type-${id}`}>Text to type</label>
        <input id={`type-${id}`} disabled={action.busy} maxLength={5000} value={typed} onChange={e => setTyped(e.target.value)} placeholder="Text to type into the focused field" />
        <button disabled={action.busy || !typed}>Type</button>
      </form>
      <div className="actions" role="group" aria-label="Keys and scrolling">
        {KEYS.map(key => <button key={key} type="button" disabled={action.busy} onClick={() => act([{ type: "keypress", keys: [key] }])}>{key}</button>)}
        <button type="button" disabled={action.busy} onClick={() => act([{ type: "scroll", x: 640, y: 400, scroll_y: -600 }])}>Scroll up</button>
        <button type="button" disabled={action.busy} onClick={() => act([{ type: "scroll", x: 640, y: 400, scroll_y: 600 }])}>Scroll down</button>
        <ConfirmButton label="Close browser" confirm="Yes, close it" disabled={action.busy} onConfirm={close} />
      </div>
      <Notice notice={action.notice} />
    </>}
  </section>;
}
