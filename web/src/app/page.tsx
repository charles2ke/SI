"use client";

import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { Api } from "@/lib/api";
import { Empty } from "@/components/common";
import { Playground } from "@/components/playground";
import { Agents } from "@/components/agents";
import { Knowledge } from "@/components/knowledge";
import { MemoryView } from "@/components/memory";
import { Prompts } from "@/components/prompts";
import { Traces } from "@/components/traces";
import { Evals } from "@/components/evals";
import { Settings } from "@/components/settings";

const tabs = ["Playground", "Agents", "Knowledge", "Memory", "Prompts", "Traces", "Evals", "Settings"] as const;
type Tab = (typeof tabs)[number];
const icons: Record<Tab, string> = { Playground: "◈", Agents: "⌘", Knowledge: "▤", Memory: "∞", Prompts: "¶", Traces: "≋", Evals: "◎", Settings: "⚙\uFE0E" };
const descriptions: Record<Tab, string> = {
  Playground: "A space to explore your models. Start a conversation.",
  Agents: "Give your models a purpose, tools, and room to work.",
  Knowledge: "Ground your intelligence in your own knowledge.",
  Memory: "See what your agents remember. Keep what matters, forget the rest.",
  Prompts: "Version your prompts. Render them before you rely on them.",
  Traces: "Follow every step. Understand every outcome.",
  Evals: "Measure what matters before you ship.",
  Settings: "Your key, your usage, and a record of every change.",
};
const DEV_KEY = "si-local-development";

// The open tab lives in the URL hash, so reloads, shared links, and the back button keep it.
const hashOf = (tab: Tab) => `#${tab.toLowerCase()}`;
function onHashChange(notify: () => void) {
  window.addEventListener("hashchange", notify);
  return () => window.removeEventListener("hashchange", notify);
}
const currentHash = () => window.location.hash.toLowerCase();
const serverHash = () => "";

/** The bootstrap dev key can only work against an API on this machine. */
function isLocal(base: string) {
  try { return ["localhost", "127.0.0.1", "[::1]"].includes(new URL(base).hostname); }
  catch { return false; }
}

export default function Home() {
  const [key, setKey] = useState("");
  const [activeKey, setActiveKey] = useState("");
  const [traceRun, setTraceRun] = useState("");
  const hash = useSyncExternalStore(onHashChange, currentHash, serverHash);
  const tab = tabs.find(item => hashOf(item) === hash) ?? "Playground";
  const api = useMemo(() => new Api(activeKey), [activeKey]);
  const local = isLocal(api.base);
  useEffect(() => { document.title = `${tab} · SI`; }, [tab]);
  function open(next: Tab, runId = "") {
    setTraceRun(runId);
    if (currentHash() !== hashOf(next)) window.location.assign(hashOf(next));
  }
  function connect(value: string) { setKey(value); setActiveKey(value.trim()); }

  return <div className="shell">
    <a className="skip-link" href="#main" onClick={e => { e.preventDefault(); document.getElementById("main")?.focus(); }}>Skip to content</a>
    <aside className="sidebar">
      <a className="brand" href={hashOf("Playground")}><span className="brand-icon">si</span><span>SI<span className="muted"> / console</span></span></a>
      <div className="workspace"><span className="workspace-icon">W</span><div>My workspace<small>Intelligence, connected.</small></div></div>
      <p className="eyebrow">WORKSPACE</p>
      <nav aria-label="Workspace">{tabs.map(item => <button key={item} aria-current={tab === item ? "page" : undefined} onClick={() => open(item)}><span aria-hidden="true">{icons[item]}</span>{item}</button>)}</nav>
      <div className="sidebar-bottom"><span className="status-dot" /> Your infrastructure. Your intelligence.<small>SI · Developer console</small></div>
    </aside>
    <div className="content">
      <header><span>Workspace <span className="muted">/ {tab}</span></span><span className="environment" title={api.base}>{local ? "LOCAL WORKSPACE" : "REMOTE WORKSPACE"}</span></header>
      <main id="main" tabIndex={-1}>
        <div className="page-heading"><div><p className="eyebrow">BUILD WITH INTELLIGENCE</p><h1>{tab}</h1><p className="muted">{descriptions[tab]}</p></div><span className="section-number">0{tabs.indexOf(tab) + 1} / 0{tabs.length}</span></div>
        <form className="connection panel" onSubmit={e => { e.preventDefault(); setActiveKey(key.trim()); }}>
          <div><strong>API connection</strong><small>{api.base} · Key stays in memory for this page only.</small></div>
          <label className="sr-only" htmlFor="api-key">API key</label><input id="api-key" type="password" autoComplete="off" placeholder="Enter your API key" value={key} onChange={e => setKey(e.target.value)} required />
          <button className="primary" type="submit">{activeKey ? "Reconnect" : "Connect"}</button>
          {activeKey && <button type="button" className="subtle" onClick={() => connect("")}>Disconnect</button>}
          {local && <button type="button" className="subtle" onClick={() => connect(DEV_KEY)}>Use local dev key</button>}
        </form>
        {!activeKey ? <Empty title="Your workspace is ready" detail={`Connect with an API key to load live models, agents, and knowledge.${local ? " For the local bootstrap server, choose “Use local dev key”." : ""}`} /> :
          <section key={`${activeKey}-${tab}-${traceRun}`} aria-label={`${tab} workspace`}>
            {tab === "Playground" && <Playground api={api} />}
            {tab === "Agents" && <Agents api={api} onTraces={runId => open("Traces", runId)} />}
            {tab === "Knowledge" && <Knowledge api={api} />}
            {tab === "Memory" && <MemoryView api={api} />}
            {tab === "Prompts" && <Prompts api={api} />}
            {tab === "Traces" && <Traces api={api} runId={traceRun} />}
            {tab === "Evals" && <Evals api={api} />}
            {tab === "Settings" && <Settings api={api} />}
          </section>}
        <footer>Built for the way you think.<span>SI / OPEN INTELLIGENCE</span></footer>
      </main>
    </div>
  </div>;
}
