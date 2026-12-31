import { test, expect, type Locator, type Page } from "@playwright/test";
import { Api, streamChat } from "../src/lib/api";

type Body = Record<string, unknown> | null;
type Handler = (path: string, method: string, body: Body, query: URLSearchParams) => unknown | Promise<unknown>;
/** Return from a mock handler to send a non-200 response. */
class Reply { constructor(readonly status: number, readonly body?: unknown, readonly headers?: Record<string, string>) {} }

async function connect(page: Page) {
  await page.goto("/");
  await page.getByRole("button", { name: "Use local dev key" }).click();
  expect(await page.evaluate(() => ({ local: Object.keys(localStorage), session: Object.keys(sessionStorage) }))).toEqual({ local: [], session: [] });
}
async function mock(page: Page, handler?: Handler) {
  await page.route("http://localhost:8000/**", async route => {
    const req = route.request();
    if (req.method() === "OPTIONS") { await route.fulfill({ status: 204 }); return; }
    const url = new URL(req.url());
    // SSO discovery runs before anyone has a key.
    if (url.pathname !== "/v1/auth/sso") expect(req.headers().authorization).toBe(["Bearer", "si-local-development"].join(" "));
    const data = req.headers()["content-type"]?.includes("application/json") ? req.postDataJSON() : null;
    const result = await handler?.(url.pathname, req.method(), data, url.searchParams);
    if (result instanceof Reply) { await route.fulfill({ status: result.status, headers: result.headers, ...(result.body === undefined ? {} : { json: result.body }) }); return; }
    await route.fulfill({ json: result ?? (url.pathname === "/v1/models" ? { data: [{ id: "local-model" }] } : { data: [] }) });
  });
}
const go = async (page: Page, tab: string) => page.getByRole("navigation", { name: "Workspace" }).getByRole("button", { name: tab, exact: true }).click();
async function fitsMobile(page: Page) {
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
}
/** Number of rendered lines in an element's text; more than one means it wrapped. */
const lineCount = (locator: Locator) => locator.evaluate(el => { const range = document.createRange(); range.selectNodeContents(el); return range.getClientRects().length; });
const USAGE = {
  period: "2025-01", resets_at: "2025-02-01T00:00:00+00:00",
  tokens: { used: 42000, limit: 1000000 }, cost: { used: 0.84, limit: 100 },
  requests_per_minute: { used: 2, limit: 120 }, model_calls_per_minute: { used: 1, limit: 120 },
};

test("connect, stream chat, and render responsive workspace", async ({ page }, testInfo) => {
  await mock(page);
  await page.route("**/v1/chat/completions", async route => {
    expect(route.request().postDataJSON()).toMatchObject({ model: "local-model", stream: true, messages: [{ role: "user", content: "Hello" }] });
    await route.fulfill({ contentType: "text/event-stream", body: 'data: {"choices":[{"delta":{"content":"Hello 🌍"}}]}\n\ndata: {"choices":[{"delta":{"content":" — ready."}}]}\n\ndata: [DONE]\n\n' });
  });
  await page.goto("/");
  await expect(page.getByText("Your workspace is ready")).toBeVisible();
  await page.getByRole("button", { name: "Use local dev key" }).click();
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("local-model");
  await page.getByLabel("Message", { exact: true }).fill("Hello");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByRole("log")).toContainText("Hello 🌍 — ready.");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("console-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole("button", { name: "Send message" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("console-mobile.png"), fullPage: true });
  await page.reload();
  await expect(page.getByText("Your workspace is ready")).toBeVisible();
  await expect(page.getByLabel("API key", { exact: true })).toHaveValue("");
});

test("API and streaming errors surface accessibly", async ({ page }) => {
  await page.route("http://localhost:8000/**", route => route.fulfill({ status: 401, json: { detail: "Invalid API key" } }));
  await connect(page);
  await expect(page.getByRole("alert").filter({ hasText: "API 401" })).toContainText("API 401: Invalid API key");
  await mock(page);
  await go(page, "Agents");
  await go(page, "Playground");
  await page.route("**/v1/chat/completions", route => route.fulfill({ contentType: "text/event-stream", body: 'data: {"error":{"message":"Provider unavailable"}}\n\n' }));
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("local-model");
  await page.getByLabel("Message", { exact: true }).fill("Hello");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "Provider unavailable" })).toBeVisible();
});

test("create an agent from the tool catalog, run it, and approve a sensitive call", async ({ page }, testInfo) => {
  let agent: Body = null;
  let patched = false;
  let run: Body = null;
  const call = { id: "call-1", name: "http_fetch", arguments: { url: "https://docs.example.com" } };
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/models") return { data: [{ id: "local-model" }, { id: "other-model" }] };
    if (path === "/v1/tools") return {
      data: [
        { name: "calculator", description: "Evaluate arithmetic.", sensitive: false, available: true, unavailable_reason: null },
        { name: "http_fetch", description: "Fetch an allowlisted URL.", sensitive: true, available: true, unavailable_reason: null },
        { name: "python", description: "Run Python code.", sensitive: true, available: false, unavailable_reason: "Disabled; SI_ENABLE_PYTHON_TOOL=true is unsafe for production" },
      ],
      mcp_servers: [{ name: "docs", tool_prefix: "mcp_docs_" }],
    };
    if (path === "/v1/collections") return { data: [{ id: "docs", name: "Docs", chunks: 3 }] };
    if (path === "/v1/agents" && method === "POST") {
      expect(body).toEqual({ name: "Researcher", system_prompt: "Research carefully.", model: "other-model", tools: ["calculator", "http_fetch", "mcp_docs_search"], collection_ids: ["docs"], max_steps: 8 });
      agent = { id: "agent-1", ...body }; return agent;
    }
    if (path === "/v1/agents") return { data: agent ? [agent] : [] };
    if (path === "/v1/agents/agent-1" && method === "PATCH") { expect(body).toMatchObject({ name: "Updated researcher", model: "other-model" }); patched = true; agent = { ...agent, ...body }; return agent; }
    if (path === "/v1/runs") { expect(Object.fromEntries(query)).toEqual({ agent_id: "agent-1", limit: "20" }); return { data: run ? [run] : [] }; }
    if (path === "/v1/agents/agent-1/runs") {
      expect(body).toEqual({ input: "Find the answer", background: true, session_id: "session-7" });
      run = { id: "run-1", status: "queued", input: "Find the answer", session_id: "session-7", created_at: "2025-01-02T10:00:00", events: [] };
      return run;
    }
    if (path === "/v1/runs/run-1/approve") {
      expect(body).toEqual({ approved: true });
      run = { ...run, status: "completed", output: "Approved answer", pending_tool: null, events: [...(run?.events as unknown[]), { type: "approval", data: { tool_call_id: "call-1", approved: true } }, { type: "completed", data: { output: "Approved answer" } }] };
      return run;
    }
    if (path === "/v1/runs/run-1") {
      if (run?.status === "queued") run = { ...run, status: "waiting_approval", pending_tool: { ...call, approved: null, remaining: [] }, events: [{ type: "started", data: { steps: 0 }, at: "2025-01-02T10:00:01" }, { type: "model_response", data: { content: "", tool_calls: [call], step: 1 } }, { type: "approval_required", data: call }] };
      return run;
    }
  });
  await connect(page); await go(page, "Agents");
  await expect(page.getByText("No agents yet. Create your first one.")).toBeVisible();
  const tools = page.getByRole("group", { name: "Tools", exact: true });
  await expect(tools.getByRole("checkbox", { name: /^python/ })).toBeDisabled();
  await expect(tools.getByText("Requires approval")).toHaveCount(2);
  await expect(page.getByText("Configured servers: mcp_docs_…")).toBeVisible();
  await page.getByLabel("Name", { exact: true }).fill("Researcher");
  await page.getByLabel("System prompt").fill("Research carefully.");
  const model = page.getByRole("combobox", { name: "Model", exact: true });
  await expect(model).toHaveValue("local-model");
  await model.selectOption("other-model");
  await tools.getByRole("checkbox", { name: /^calculator/ }).check();
  await tools.getByRole("checkbox", { name: /^http_fetch/ }).check();
  await page.getByLabel("Additional tools").fill("mcp_docs_search");
  await page.getByRole("group", { name: "Knowledge collections" }).getByRole("checkbox", { name: /^Docs/ }).check();
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Agent saved." })).toBeVisible();
  await page.getByLabel("Name", { exact: true }).fill("Updated researcher");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect.poll(() => patched).toBe(true);
  await page.getByLabel("Task input").fill("Find the answer");
  await page.getByLabel("Session ID").fill("session-7");
  await page.getByRole("button", { name: "Start run" }).click();
  const detail = page.getByRole("region", { name: "Selected run" });
  await expect(detail.getByText("Approval required: http_fetch")).toBeVisible();
  await expect(detail.locator(".approval pre")).toContainText('"url": "https://docs.example.com"');
  await expect(detail.locator(".timeline")).toContainText("Requested http_fetch");
  await detail.getByRole("button", { name: "Approve tool call" }).click();
  await expect(detail.locator(".output")).toHaveText("Approved answer");
  await expect(detail.getByRole("heading", { name: "Run completed" })).toBeVisible();
  await expect(detail.locator(".timeline")).toContainText("Tool call approved");
  await expect(page.getByRole("region", { name: "Recent runs" }).getByRole("button", { name: /Find the answer/ })).toContainText("session session-7");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("agents-desktop.png"), fullPage: true });
  await fitsMobile(page);
  await page.screenshot({ path: testInfo.outputPath("agents-mobile.png"), fullPage: true });
});

test("reject, cancel, resume, trace, and delete agent runs", async ({ page }, testInfo) => {
  let agents = [{ id: "agent-1", name: "Researcher", system_prompt: "Research.", model: "local-model", tools: ["http_fetch"], collection_ids: [], max_steps: 8 }];
  let deletes = 0;
  let traceQuery: string | null = null;
  const pending = { id: "call-1", name: "http_fetch", arguments: { url: "https://example.com/report" } };
  const interrupted = "Worker interrupted; inspect persisted events before retrying";
  const runs: Record<string, Record<string, unknown>> = {
    "run-a": { id: "run-a", input: "Fetch the report", status: "waiting_approval", pending_tool: { ...pending, approved: null, remaining: [] }, created_at: "2025-01-02T10:00:00", events: [{ type: "approval_required", data: pending }] },
    "run-b": { id: "run-b", input: "Summarize findings", status: "interrupted", error: interrupted, session_id: "s-1", created_at: "2025-01-02T09:00:00", events: [{ type: "interrupted", data: interrupted }] },
  };
  const update = (id: string, changes: Record<string, unknown>, event: Record<string, unknown>) => {
    runs[id] = { ...runs[id], ...changes, events: [...(runs[id].events as unknown[]), event] };
    return runs[id];
  };
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/agents") return { data: agents };
    if (path === "/v1/agents/agent-1" && method === "DELETE") {
      deletes += 1;
      if (deletes === 1) return new Reply(409, { detail: "Agent has 1 active run(s); cancel them before deleting" });
      agents = []; return new Reply(204);
    }
    if (path === "/v1/runs") return { data: Object.values(runs).map(row => ({ ...row, events: undefined })) };
    if (path === "/v1/runs/run-a/approve") { expect(body).toEqual({ approved: false }); return update("run-a", { status: "running", pending_tool: null }, { type: "approval", data: { tool_call_id: "call-1", approved: false } }); }
    if (path === "/v1/runs/run-a/cancel") { expect(body).toBeNull(); runs["run-a"] = { ...runs["run-a"], status: "cancelling" }; return runs["run-a"]; }
    if (path === "/v1/runs/run-a") {
      if (runs["run-a"].status === "cancelling") update("run-a", { status: "cancelled", error: "Cancelled by request" }, { type: "cancelled", data: { previous_status: "running" } });
      return runs["run-a"];
    }
    if (path === "/v1/runs/run-b/resume") { expect(body).toEqual({ background: true }); return update("run-b", { status: "queued", error: null }, { type: "resumed", data: { pending_tool: null } }); }
    if (path === "/v1/runs/run-b") {
      if (runs["run-b"].status === "queued") update("run-b", { status: "completed", output: "Recovered answer" }, { type: "completed", data: { output: "Recovered answer" } });
      return runs["run-b"];
    }
    if (path === "/v1/traces") {
      traceQuery = query.toString();
      return [{ id: "span-1", kind: "model", name: "local-model", run_id: "run-b", latency_ms: 31, tokens: 42, cost: 0, created_at: "2025-01-02T10:05:00", inputs: {}, outputs: { content: "Recovered answer" } }];
    }
  });
  await connect(page); await go(page, "Agents");
  await page.getByRole("button", { name: /^Researcher/ }).click();
  const history = page.getByRole("region", { name: "Recent runs" });
  const detail = page.getByRole("region", { name: "Selected run" });
  await history.getByRole("button", { name: /Fetch the report/ }).click();
  await expect(detail.getByText("Approval required: http_fetch")).toBeVisible();
  await detail.getByRole("button", { name: "Reject tool call" }).click();
  await expect(detail.locator(".timeline")).toContainText("Tool call rejected");
  await detail.getByRole("button", { name: "Cancel run", exact: true }).click();
  await detail.getByRole("group", { name: "Cancel run" }).getByRole("button", { name: "Yes, cancel run" }).click();
  await expect(detail.getByText("Cancellation requested.", { exact: false })).toBeVisible();
  await expect(detail.getByRole("heading", { name: "Run cancelled" })).toBeVisible();
  await expect(detail.locator(".timeline")).toContainText("Cancelled while running");
  await expect(detail.getByRole("button", { name: "Cancel run", exact: true })).toHaveCount(0);
  await expect(history.getByRole("button", { name: /Fetch the report/ })).toContainText("cancelled");

  await history.getByRole("button", { name: /Summarize findings/ }).click();
  await expect(detail.getByText("The worker stopped before this run finished.", { exact: false })).toBeVisible();
  await expect(detail.locator(".run-error")).toHaveText(interrupted);
  await detail.getByRole("button", { name: "Resume run" }).click();
  await expect(detail.locator(".output")).toHaveText("Recovered answer");
  await expect(detail.locator(".timeline")).toContainText("Resumed");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("run-lifecycle.png"), fullPage: true });

  await detail.getByRole("button", { name: "View traces" }).click();
  await expect(page.getByRole("heading", { name: "Traces", level: 1 })).toBeVisible();
  await expect(page.getByLabel("Run ID")).toHaveValue("run-b");
  await expect.poll(() => traceQuery).toBe("run_id=run-b&limit=50");
  await expect(page.getByText("local-model", { exact: true })).toBeVisible();

  await go(page, "Agents");
  await page.getByRole("button", { name: /^Researcher/ }).click();
  await page.getByRole("button", { name: "Delete agent", exact: true }).click();
  await page.getByRole("button", { name: "Delete agent and its runs" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "409" })).toContainText("Agent has 1 active run(s)");
  await page.getByRole("button", { name: "Delete agent", exact: true }).click();
  await page.getByRole("button", { name: "Delete agent and its runs" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Agent deleted." })).toBeVisible();
  await expect(page.getByText("No agents yet. Create your first one.")).toBeVisible();
  expect(deletes).toBe(2);
});

test("manage collections, import knowledge, and search with scores", async ({ page }, testInfo) => {
  let collections: Record<string, unknown>[] = [{ id: "collection-0", name: "Archive", chunks: 4, documents: 1 }];
  let documents: Record<string, unknown>[] = [];
  let deletes = 0;
  const recount = () => { collections = collections.map(row => row.id === "collection-1" ? { ...row, chunks: documents.reduce((total, doc) => total + Number(doc.chunks), 0), documents: documents.length } : row); };
  const add = (document: Record<string, unknown>) => {
    documents = [{ id: `doc-${documents.length + 1}`, collection_id: "collection-1", created_at: "2025-01-02T10:00:00", ...document }, ...documents];
    recount();
    return documents[0];
  };
  await mock(page, (path, method, body) => {
    if (path === "/v1/collections" && method === "POST") { expect(body).toEqual({ name: "Research" }); collections = [...collections, { id: "collection-1", name: "Research", chunks: 0, documents: 0 }]; return collections[1]; }
    if (path === "/v1/collections") return { data: collections };
    // Archive predates document tracking: 1 of its 4 chunks has no document.
    if (path === "/v1/collections/collection-0/documents") return [{ id: "doc-0", collection_id: "collection-0", name: "handbook.pdf", source: "upload", bytes: 3 * 1024 ** 2, chunks: 3, created_at: "2025-01-01T09:00:00" }];
    if (path === "/v1/collections/collection-1/documents" && method === "POST") return { chunks: 2, document: add({ name: "notes.txt", source: "upload", bytes: 25, chunks: 2 }) };
    if (path === "/v1/collections/collection-1/documents") return documents;
    if (path === "/v1/collections/collection-1/documents/doc-1" && method === "DELETE") { documents = documents.filter(doc => doc.id !== "doc-1"); recount(); return new Reply(204); }
    if (path === "/v1/collections/collection-1/urls") {
      expect(body).toEqual({ url: "https://docs.example.com/guide" });
      return { url: "https://docs.example.com/guide", chunks: 3, document: add({ name: "https://docs.example.com/guide", source: "url", bytes: 2048, chunks: 3 }) };
    }
    if (path === "/v1/collections/collection-0/search") return [{ id: "chunk-legacy", text: "Expenses are reimbursed monthly.", score: 0.7, document_id: null, document_name: null }];
    if (path === "/v1/collections/collection-1/search") {
      expect(body).toEqual({ query: "What is SI?", limit: 3 });
      return [
        { id: "chunk-1", text: "SI connects intelligence.", score: 0.9, document_id: "doc-1", document_name: "notes.txt" },
        { id: "chunk-2", text: "Agents use tools.", score: 0.41, document_id: "doc-2", document_name: "https://docs.example.com/guide" },
      ];
    }
    if (path === "/v1/collections/collection-1" && method === "PATCH") {
      expect(body).toEqual({ name: "Research notes" });
      collections = collections.map(row => row.id === "collection-1" ? { ...row, name: "Research notes" } : row);
      return collections.find(row => row.id === "collection-1");
    }
    if (path === "/v1/collections/collection-1" && method === "DELETE") {
      deletes += 1;
      if (deletes === 1) return new Reply(409, { detail: "Collection is used by agents: Researcher" });
      collections = collections.filter(row => row.id !== "collection-1"); return new Reply(204);
    }
  });
  await connect(page); await go(page, "Knowledge");
  await expect(page.getByRole("heading", { name: "Archive", exact: true })).toBeVisible();
  const documentList = page.getByRole("region", { name: "Documents" });
  await expect(documentList.getByRole("row").nth(1)).toContainText(/handbook\.pdf\s*Upload\s*3\s*3\.0 MB/);
  await expect(documentList).toContainText("1 chunk was indexed before SI tracked documents.");
  await page.getByLabel("Search query").fill("expenses");
  await page.getByRole("button", { name: "Search knowledge" }).click();
  const legacy = page.getByRole("region", { name: "Search results" }).getByRole("listitem");
  await expect(legacy).toHaveCount(1);
  await expect(legacy).toContainText(/Score 0\.700\s*Indexed before document tracking\s*Expenses are reimbursed monthly\./);
  await expect(legacy).not.toContainText("chunk-legacy");
  await page.getByLabel("Collection name").fill("Research");
  await page.getByRole("button", { name: "Create collection" }).click();
  await expect(page.getByRole("heading", { name: "Research", exact: true })).toBeVisible();
  await expect(documentList).toContainText("No documents yet.");
  await page.getByLabel("Document", { exact: true }).setInputFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("SI connects intelligence.") });
  await page.getByRole("button", { name: "Upload document" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Document uploaded" })).toHaveText("Document uploaded. 2 chunks indexed.");
  await expect(page.getByRole("button", { name: /^Research/ })).toContainText("1 document · 2 chunks · collection-1");
  await page.getByLabel("Web page URL").fill("https://docs.example.com/guide");
  await page.getByRole("button", { name: "Import URL" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Imported" })).toHaveText("Imported https://docs.example.com/guide. 3 chunks indexed.");
  await expect(page.getByRole("button", { name: /^Research/ })).toContainText("2 documents · 5 chunks");
  const listed = documentList.getByRole("row");
  await expect(listed).toHaveCount(3);
  await expect(listed.nth(1)).toContainText(/https:\/\/docs\.example\.com\/guide\s*Web page\s*3\s*2\.0 KB/);
  await expect(listed.nth(2)).toContainText(/notes\.txt\s*Upload\s*2\s*25 B/);
  await expect(documentList).not.toContainText("indexed before SI tracked documents");
  await page.getByLabel("Search query").fill("What is SI?");
  await page.getByLabel("Results", { exact: true }).fill("3");
  await page.getByRole("button", { name: "Search knowledge" }).click();
  const results = page.getByRole("region", { name: "Search results" }).getByRole("listitem");
  await expect(results).toHaveCount(2);
  await expect(results.first()).toContainText("Score 0.900");
  await expect(results.first()).toContainText("notes.txt");
  await expect(results.first()).toContainText("SI connects intelligence.");
  await expect(results.nth(1)).toContainText("Score 0.410");
  await expect(results.nth(1)).toContainText("https://docs.example.com/guide");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("knowledge-desktop.png"), fullPage: true });
  await fitsMobile(page);
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.getByRole("button", { name: "Rename", exact: true }).click();
  await expect(page.getByLabel("New name")).toHaveValue("Research");
  await page.getByLabel("New name").fill("Research notes");
  await page.getByRole("button", { name: "Save name" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Renamed" })).toHaveText("Renamed to Research notes.");
  await expect(page.getByRole("heading", { name: "Research notes", exact: true })).toBeVisible();
  await expect(page.getByLabel("New name")).toHaveCount(0);
  await page.getByRole("button", { name: "Remove notes.txt" }).click();
  await page.getByRole("group", { name: "Remove notes.txt" }).getByRole("button", { name: "Remove document" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Removed" })).toHaveText("Removed notes.txt.");
  await expect(listed).toHaveCount(2);
  await expect(page.getByRole("button", { name: /^Research notes/ })).toContainText("1 document · 3 chunks · collection-1");
  await page.getByRole("button", { name: "Delete collection", exact: true }).click();
  await page.getByRole("button", { name: "Delete collection and chunks" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "409" })).toContainText("Collection is used by agents: Researcher");
  await page.getByRole("button", { name: "Delete collection", exact: true }).click();
  await page.getByRole("button", { name: "Delete collection and chunks" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Collection deleted." })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Research/ })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Archive", exact: true })).toBeVisible();
});

test("run details and confirmations stay bound to the selected agent and run", async ({ page }) => {
  const agents = [
    { id: "agent-a", name: "Agent A", system_prompt: "A", model: "local-model", tools: [], collection_ids: [], max_steps: 8 },
    { id: "agent-b", name: "Agent B", system_prompt: "B", model: "local-model", tools: [], collection_ids: [], max_steps: 8 },
  ];
  const runA = { id: "run-a", input: "Run A", status: "waiting_approval", pending_tool: { name: "http_fetch", arguments: {} }, events: [] };
  const runB = { id: "run-b", input: "Run B", status: "interrupted", events: [] };
  let releaseA!: () => void;
  let requestAStarted = false;
  const delayedA = new Promise<typeof runA>(resolve => { releaseA = () => resolve(runA); });
  await mock(page, async (path, method, _body, query) => {
    if (path === "/v1/agents") return { data: agents };
    if (path === "/v1/runs") return { data: query.get("agent_id") === "agent-a" ? [runA] : [runB] };
    if (path === "/v1/runs/run-a") { requestAStarted = true; return delayedA; }
    if (path === "/v1/runs/run-b") return runB;
  });
  await connect(page); await go(page, "Agents");
  await page.getByRole("button", { name: /^Agent A/ }).click();
  const history = page.getByRole("region", { name: "Recent runs" });
  await history.getByRole("button", { name: /Run A/ }).click();
  await expect.poll(() => requestAStarted).toBe(true);
  await page.getByRole("button", { name: /^Agent B/ }).click();
  const historyB = page.getByRole("region", { name: "Recent runs" });
  await historyB.getByRole("button", { name: /Run B/ }).click();
  const detail = page.getByRole("region", { name: "Selected run" });
  await expect(detail.getByText("Run interrupted")).toBeVisible();
  releaseA();
  await expect(detail).toContainText("run-b");
  await expect(detail).not.toContainText("run-a");

  await page.getByRole("button", { name: "Delete agent", exact: true }).click();
  await expect(page.getByRole("group", { name: "Delete agent" }).getByRole("button", { name: "Delete agent and its runs" })).toBeVisible();
  await page.getByRole("button", { name: /^Agent A/ }).click();
  await expect(page.getByRole("group", { name: "Delete agent" })).toHaveCount(0);

  await page.getByRole("button", { name: /^Agent B/ }).click();
  const historyAgain = page.getByRole("region", { name: "Recent runs" });
  await historyAgain.getByRole("button", { name: /Run B/ }).click();
  const selected = page.getByRole("region", { name: "Selected run" });
  await expect(selected.getByRole("button", { name: "Cancel run", exact: true })).toBeVisible();
  await selected.getByRole("button", { name: "Cancel run", exact: true }).click();
  await expect(selected.getByRole("group", { name: "Cancel run" })).toBeVisible();
  await page.getByRole("button", { name: /^Agent A/ }).click();
  await page.getByRole("region", { name: "Recent runs" }).getByRole("button", { name: /Run A/ }).click();
  await expect(page.getByRole("region", { name: "Selected run" }).getByRole("group", { name: "Cancel run" })).toHaveCount(0);
});

test("collection search results and delete confirmation stay bound to selection", async ({ page }) => {
  const collections = [
    { id: "collection-a", name: "Collection A", chunks: 1 },
    { id: "collection-b", name: "Collection B", chunks: 1 },
  ];
  let releaseSearch!: () => void;
  let searchStarted = false;
  const delayedSearch = new Promise<unknown>(resolve => { releaseSearch = () => resolve([{ id: "a-result", text: "Result from A", score: 0.9 }]); });
  await mock(page, async path => {
    if (path === "/v1/collections") return { data: collections };
    if (path === "/v1/collections/collection-a/search") { searchStarted = true; return delayedSearch; }
    if (path.endsWith("/search")) return [{ id: "b-result", text: "Result from B", score: 0.8 }];
  });
  await connect(page); await go(page, "Knowledge");
  await page.getByLabel("Search query").fill("find");
  await page.getByRole("button", { name: "Search knowledge" }).click();
  await expect.poll(() => searchStarted).toBe(true);
  await page.getByRole("button", { name: /^Collection B/ }).click();
  await expect(page.getByRole("heading", { name: "Collection B", exact: true })).toBeVisible();
  releaseSearch();
  await expect(page.getByRole("region", { name: "Search results" })).toHaveCount(0);

  await page.getByRole("button", { name: "Delete collection", exact: true }).click();
  await expect(page.getByRole("group", { name: "Delete collection" })).toBeVisible();
  await page.getByRole("button", { name: /^Collection A/ }).click();
  await expect(page.getByRole("group", { name: "Delete collection" })).toHaveCount(0);
});

test("filter traces and evaluate agents and prompts", async ({ page }, testInfo) => {
  const traceQueries: string[] = [];
  const spans = [
    { id: "span-1", kind: "model", name: "local-model", run_id: "run-1", latency_ms: 24, tokens: 12, cost: 0.0012, created_at: "2025-01-02T10:00:00", inputs: { messages: 2 }, outputs: { content: "Hello" } },
    { id: "span-2", kind: "request", name: "GET /v1/models", run_id: null, latency_ms: 3, tokens: 0, cost: 0, created_at: "2025-01-02T10:00:01", inputs: {}, outputs: {} },
  ];
  const evalBodies: Body[] = [];
  const evals: Record<string, unknown>[] = [];
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/traces") {
      traceQueries.push(query.toString());
      return spans.filter(span => (!query.get("kind") || span.kind === query.get("kind")) && (!query.get("run_id") || span.run_id === query.get("run_id")));
    }
    if (path === "/v1/agents") return { data: [{ id: "agent-1", name: "Researcher" }] };
    if (path === "/v1/prompts") return { data: [{ id: "p1", name: "greeting", version: 1, template: "Say hello to {input}" }, { id: "p2", name: "greeting", version: 2, template: "Greet {input} in {language}" }] };
    if (path === "/v1/evals" && method === "POST") {
      evalBodies.push(body);
      const dataset = body?.dataset as Record<string, unknown>[];
      const results = dataset.map((item, index) => ({ index, input: item.input, expected: item.expected, output: index ? `[${'"unbroken-token",'.repeat(12)}]` : '{"greeting": "Hello"}', score: index ? 0 : 1, passed: !index }));
      const config = { scorer: body?.scorer, threshold: body?.threshold, model: body?.model ?? "mock", agent_id: body?.agent_id ?? null, prompt_name: body?.prompt_name ?? null, prompt_version: body?.prompt_version ?? null, cases: dataset.length };
      const result = { id: `eval-${evals.length + 1}`, status: "completed", score: 1 / dataset.length, results, config, created_at: "2025-01-02T10:00:00" };
      evals.unshift(result);
      return result;
    }
    if (path === "/v1/evals") return evals;
  });
  await connect(page); await go(page, "Traces");
  await expect(page.getByText("GET /v1/models", { exact: true })).toBeVisible();
  await page.getByRole("combobox", { name: "Kind" }).selectOption("model");
  await expect(page.getByText("GET /v1/models", { exact: true })).toHaveCount(0);
  await page.getByLabel("Run ID").fill("run-1");
  await page.getByRole("button", { name: "Apply filter" }).click();
  await expect.poll(() => traceQueries.at(-1)).toBe("run_id=run-1&kind=model&limit=50");
  expect(traceQueries).toContain("kind=model&limit=50");
  await expect(page.getByText("Showing spans (Agent model calls) for run run-1, newest first.")).toBeVisible();
  await page.getByText("local-model", { exact: true }).click();
  await expect(page.locator(".trace pre")).toContainText('"latency_ms": 24');
  await expect(page.locator(".trace summary small")).toContainText("24 ms · 12 tokens · $0.0012");
  await page.screenshot({ path: testInfo.outputPath("traces-desktop.png"), fullPage: true });
  await page.getByRole("button", { name: "Clear" }).click();
  await expect.poll(() => traceQueries.at(-1)).toBe("limit=50");
  await expect(page.getByLabel("Run ID")).toHaveValue("");

  await go(page, "Evals");
  const scorer = page.getByRole("combobox", { name: "Scorer", exact: true });
  const modelSelect = page.getByRole("combobox", { name: /^Model/ });
  const dataset = page.getByLabel("Dataset (JSON)");
  const run = page.getByRole("button", { name: "Run evaluation" });
  await expect(scorer.locator("option")).toHaveText(["Exact match", "Contains", "Regular expression", "JSON Schema", "LLM judge"]);
  await expect(page.getByRole("combobox", { name: "Agent", exact: true })).toHaveValue("agent-1");
  await expect(modelSelect).toHaveCount(0);
  await dataset.fill("invalid");
  await run.click();
  await expect(page.getByRole("alert").filter({ hasText: /JSON/ })).toBeVisible();
  await dataset.fill('[{"input":"Hi"}]');
  await run.click();
  await expect(page.getByRole("alert").filter({ hasText: "Dataset must be" })).toContainText("each with a string input and an expected value");
  await dataset.fill('[{"input":"Hi","expected":"Hello"}]');
  await scorer.selectOption("contains");
  await run.click();
  const latest = page.getByRole("region", { name: "Latest result" });
  await expect(latest).toContainText("Contains · Agent Researcher · 1 case");
  await expect(latest).toContainText("1 / 1 passed");
  await expect(latest.getByRole("cell", { name: "Pass" })).toBeVisible();

  await page.getByRole("combobox", { name: "Target type" }).selectOption("prompt");
  await expect(page.getByRole("combobox", { name: "Prompt", exact: true })).toHaveValue("greeting");
  await expect(page.getByText("This version also uses {language}", { exact: false })).toBeVisible();
  await page.getByRole("combobox", { name: "Version", exact: true }).selectOption("1");
  await expect(page.getByText("This version also uses", { exact: false })).toHaveCount(0);
  await scorer.selectOption("json_schema");
  await page.getByLabel("Pass threshold").fill("0.5");
  await expect(modelSelect).toHaveValue("local-model");
  await dataset.fill(JSON.stringify([{ input: "Ada", expected: { type: "object", required: ["greeting"] } }, { input: "Lin", expected: { type: "object" } }]));
  await run.click();
  await expect(latest).toContainText("JSON Schema · Prompt greeting v1 · 2 cases");
  await expect(latest).toContainText("1 / 2 passed");
  await expect(latest.getByRole("row")).toHaveCount(3);
  await expect(latest.getByRole("cell", { name: "Fail" })).toBeVisible();
  for (const name of ["Input", "Expected", "Score", "Result"]) expect(await lineCount(latest.getByRole("columnheader", { name, exact: true }))).toBe(1);
  expect(await lineCount(latest.getByRole("cell", { name: "Fail" }).locator(".badge"))).toBe(1);
  expect(evalBodies).toEqual([
    { dataset: [{ input: "Hi", expected: "Hello" }], scorer: "contains", threshold: 1, agent_id: "agent-1" },
    { dataset: [{ input: "Ada", expected: { type: "object", required: ["greeting"] } }, { input: "Lin", expected: { type: "object" } }], scorer: "json_schema", threshold: 0.5, prompt_name: "greeting", prompt_version: 1, model: "local-model" },
  ]);
  const history = page.locator("details.trace");
  await expect(history).toHaveCount(2);
  await expect(history.first().locator("summary")).toContainText("JSON Schema · Prompt greeting v1 · 2 cases");
  await expect(history.nth(1).locator("summary")).toContainText("Contains · Agent Researcher · 1 case");
  await page.getByRole("combobox", { name: "Target type" }).selectOption("agent");
  await expect(modelSelect).toHaveCount(0);
  await scorer.selectOption("llm_judge");
  await expect(modelSelect).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("evals-desktop.png"), fullPage: true });
  await fitsMobile(page);
  await page.screenshot({ path: testInfo.outputPath("evals-mobile.png"), fullPage: true });
});

test("browse, render, version, and create prompts", async ({ page }, testInfo) => {
  let prompts: Record<string, unknown>[] = [
    { id: "p1", name: "greeting", version: 1, template: "Hi {name}" },
    { id: "p2", name: "greeting", version: 2, template: "Hello {name}, welcome to {place}! {{literal}}" },
  ];
  const renders: unknown[] = [];
  await mock(page, (path, method, body) => {
    if (path === "/v1/prompts" && method === "POST") {
      const created = { id: `p${prompts.length + 1}`, name: body?.name, version: prompts.filter(row => row.name === body?.name).length + 1, template: body?.template };
      prompts = [...prompts, created];
      return created;
    }
    if (path === "/v1/prompts") return { data: prompts };
    const match = /^\/v1\/prompts\/([^/]+)\/(\d+)\/render$/.exec(path);
    if (match) {
      renders.push({ name: decodeURIComponent(match[1]), version: Number(match[2]), ...body });
      const variables = body?.variables as Record<string, string>;
      return { name: match[1], version: Number(match[2]), rendered: `Hello ${variables.name}, welcome to ${variables.place}! {literal}` };
    }
  });
  await connect(page); await go(page, "Prompts");
  await expect(page.getByRole("button", { name: /^greeting/ })).toContainText("v2 latest · 2 versions");
  const template = page.locator("pre").first();
  await expect(template).toHaveText("Hello {name}, welcome to {place}! {{literal}}");
  const render = page.locator("form").filter({ has: page.getByRole("button", { name: "Render prompt" }) });
  await expect(render.getByRole("textbox")).toHaveCount(2);
  await render.getByLabel("name", { exact: true }).fill("Ada");
  await render.getByLabel("place", { exact: true }).fill("SI");
  await render.getByRole("button", { name: "Render prompt" }).click();
  await expect(render.locator("pre")).toHaveText("Hello Ada, welcome to SI! {literal}");
  expect(renders).toEqual([{ name: "greeting", version: 2, variables: { name: "Ada", place: "SI" } }]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("prompts-desktop.png"), fullPage: true });

  await page.getByRole("combobox", { name: "Version" }).selectOption("1");
  await expect(template).toHaveText("Hi {name}");
  await expect(render.getByRole("textbox")).toHaveCount(1);
  await page.getByRole("button", { name: "Copy v1" }).click();
  // getByLabel reads label text, which includes the textarea's mirrored value, so match the prefix.
  const draft = page.getByLabel(/^Template/);
  await expect(draft).toHaveValue("Hi {name}");
  await draft.fill("Hi {name}!");
  await page.getByRole("button", { name: "Save as v3" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Saved" })).toHaveText("Saved greeting v3.");
  await expect(page.getByRole("button", { name: /^greeting/ })).toContainText("v3 latest · 3 versions");
  await expect(template).toHaveText("Hi {name}!");

  await page.getByRole("button", { name: "+ New" }).click();
  const name = page.getByLabel("Prompt name");
  await name.fill("..");
  await draft.fill("Reply to {input}");
  await page.getByRole("button", { name: "Create prompt" }).click();
  expect(await name.evaluate(input => (input as HTMLInputElement).validity.patternMismatch)).toBe(true);
  expect(prompts).toHaveLength(3);
  await name.fill("support.reply");
  await page.getByRole("button", { name: "Create prompt" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Saved" })).toHaveText("Saved support.reply v1.");
  await expect(page.getByRole("heading", { name: "support.reply" })).toBeVisible();
  await expect(template).toHaveText("Reply to {input}");
  await fitsMobile(page);
});

test("settings show the key, usage, API keys, and a paged audit log", async ({ page }, testInfo) => {
  let keys: Record<string, unknown>[] = [
    { id: "key-admin", project_id: "project-1", name: "Local admin", role: "admin", revoked: false },
    { id: "key-ci", project_id: "project-1", name: "CI pipeline", role: "developer", revoked: false },
    { id: "key-old", project_id: "project-1", name: "Old laptop", role: "viewer", revoked: true },
  ];
  const entry = (n: number) => ({ id: `audit-${String(n).padStart(3, "0")}`, project_id: "project-1", key_id: "key-admin", key_name: "Local admin", action: "chat.completion", resource_id: `5091b223-b34e-4389-bc2b-${String(n).padStart(12, "0")}`, created_at: "2025-01-02T10:00:00" });
  const audits: string[] = [];
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/me") return { id: "key-admin", name: "Local admin", role: "admin", project_id: "project-1", project_name: "Default project" };
    if (path === "/v1/usage") return {
      period: "2025-01", resets_at: "2025-02-01T00:00:00+00:00",
      tokens: { used: 850000, limit: 1000000, remaining: 150000 }, cost: { used: 12.5, limit: 100, remaining: 87.5 },
      requests_per_minute: { used: 3, limit: 120 }, model_calls_per_minute: { used: 120, limit: 120 },
    };
    if (path === "/v1/api-keys" && method === "POST") {
      expect(body).toEqual({ name: "Nightly evals", role: "viewer" });
      keys = [...keys, { id: "key-new", project_id: "project-1", name: "Nightly evals", role: "viewer", revoked: false }];
      return new Reply(201, { id: "key-new", name: "Nightly evals", role: "viewer", key: "si-example-new-key" });
    }
    if (path === "/v1/api-keys") return keys;
    if (path === "/v1/api-keys/key-ci" && method === "DELETE") { keys = keys.map(row => row.id === "key-ci" ? { ...row, revoked: true } : row); return new Reply(204); }
    if (path === "/v1/audit") {
      audits.push(query.toString());
      if (query.get("action") === "api_key.") return [{ ...entry(1), action: "api_key.create", resource_id: "key-new" }];
      if (query.get("before") === "audit-050") return Array.from({ length: 5 }, (_, i) => entry(51 + i));
      return Array.from({ length: 50 }, (_, i) => entry(1 + i));
    }
  });
  await connect(page); await go(page, "Settings");
  const identity = page.getByRole("region", { name: "This key" });
  await expect(identity).toContainText(/Name\s*Local admin\s*Role\s*admin/);
  await expect(identity).toContainText("Everything a developer can do, plus API keys and the audit log.");
  await expect(identity).toContainText(/Project\s*Default project\s*Key ID\s*key-admin/);
  const tokens = page.getByRole("meter", { name: "Tokens this month" });
  // Any digit-group separator, so the check holds in every locale.
  await expect(tokens).toHaveAttribute("aria-valuetext", /^850.000 of 1.000.000$/);
  await expect(tokens).toHaveClass(/\bhigh\b/);
  await expect(page.getByRole("meter", { name: "Cost this month" })).toHaveAttribute("aria-valuetext", "$12.50 of $100.00");
  await expect(page.getByRole("meter", { name: "API requests this minute" })).toHaveAttribute("aria-valuetext", "3 of 120");
  await expect(page.getByRole("meter", { name: "Model calls this minute" })).toHaveClass(/\bfull\b/);

  const keyList = page.getByRole("region", { name: "API keys", exact: true });
  const keyRows = keyList.getByRole("row");
  await expect(keyRows).toHaveCount(4);
  await expect(keyRows.nth(1)).toContainText(/Local admin\s*this key\s*key-admin\s*admin\s*Active/);
  await expect(keyRows.nth(1).getByRole("button")).toHaveCount(0);
  await expect(keyRows.nth(3)).toContainText(/Old laptop\s*key-old\s*viewer\s*Revoked/);
  await expect(keyRows.nth(3).getByRole("button")).toHaveCount(0);
  await keyList.getByLabel("Key name").fill("Nightly evals");
  await keyList.getByLabel("Role").selectOption("viewer");
  await expect(keyList).toContainText("Read-only: can list and inspect everything but change nothing.");
  await keyList.getByRole("button", { name: "Create key" }).click();
  const issued = page.getByRole("region", { name: "New API key" });
  await expect(issued.getByLabel("Copy this key now. SI will not show it again.")).toHaveValue("si-example-new-key");
  await expect(keyRows).toHaveCount(5);
  await expect(keyList.getByLabel("Key name")).toHaveValue("");

  const audit = page.getByRole("region", { name: "Audit log" });
  const auditRows = audit.getByRole("row");
  await expect(auditRows).toHaveCount(51);
  // Long resource ids must not squeeze actions into mid-word breaks.
  expect(await lineCount(auditRows.nth(1).locator("code").first())).toBe(1);
  await audit.getByLabel("Action").fill("api_key.");
  await audit.getByRole("button", { name: "Apply filter" }).click();
  await expect(auditRows).toHaveCount(2);
  await expect(auditRows.nth(1)).toContainText(/api_key\.create\s*Local admin\s*key-new/);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("settings-desktop.png"), fullPage: true });
  await fitsMobile(page);
  await page.screenshot({ path: testInfo.outputPath("settings-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1280, height: 720 });

  await issued.getByRole("button", { name: "I’ve stored it" }).click();
  await expect(issued).toHaveCount(0);
  await keyList.getByRole("button", { name: "Revoke CI pipeline" }).click();
  await keyList.getByRole("group", { name: "Revoke CI pipeline" }).getByRole("button", { name: "Revoke key" }).click();
  await expect(keyList.getByRole("status")).toHaveText("Revoked CI pipeline.");
  await expect(keyRows.filter({ hasText: "CI pipeline" })).toContainText("Revoked");
  await expect(keyList.getByRole("button", { name: /^Revoke / })).toHaveCount(1);

  await audit.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(audit.getByLabel("Action")).toHaveValue("");
  await expect(auditRows).toHaveCount(51);
  await audit.getByRole("button", { name: "Load older entries" }).click();
  await expect(auditRows).toHaveCount(56);
  await expect(audit).toContainText("Showing 55 entries.");
  await expect(audit.getByRole("button", { name: "Load older entries" })).toHaveCount(0);
  expect(audits).toEqual(["limit=50", "action=api_key.&limit=50", "limit=50", "limit=50&before=audit-050"]);
});

test("settings for a non-admin key skip admin endpoints and explain rate limits", async ({ page }) => {
  const paths: string[] = [];
  await mock(page, path => {
    paths.push(path);
    if (path === "/v1/me") return { id: "key-viewer", name: "Dashboard", role: "viewer", project_id: "project-1", project_name: "Default project" };
    // Browsers hide Retry-After from cross-origin scripts unless the API exposes it.
    if (path === "/v1/usage") return new Reply(429, { detail: "Rate limit exceeded" }, { "Retry-After": "30", "Access-Control-Expose-Headers": "Retry-After" });
  });
  await connect(page); await go(page, "Settings");
  await expect(page.getByRole("region", { name: "This key" })).toContainText("Read-only: can list and inspect everything but change nothing.");
  await expect(page.getByRole("region", { name: "Administration" })).toContainText("Managing API keys and reading the audit log need an admin key. This is a viewer key.");
  await expect(page.getByRole("region", { name: "Usage" }).getByRole("alert")).toHaveText("API 429: Rate limit exceeded (retry after 30s)");
  await expect(page.getByRole("meter")).toHaveCount(0);
  expect(paths).not.toContain("/v1/api-keys");
  expect(paths).not.toContain("/v1/audit");
});

test("browse, add, forget, and clear session memory", async ({ page }, testInfo) => {
  type Memory = { id: string; session_id: string; role: string; content: string; long_term: boolean; created_at: string };
  let memories: Memory[] = [
    { id: "m-1", session_id: "onboarding", role: "user", content: "The customer prefers email follow-ups.", long_term: true, created_at: "2025-01-01T09:00:00" },
    { id: "m-2", session_id: "support-42", role: "user", content: "My name is Ada.", long_term: false, created_at: "2025-01-02T10:00:00" },
    { id: "m-3", session_id: "support-42", role: "assistant", content: "Nice to meet you, Ada.", long_term: false, created_at: "2025-01-02T10:00:05" },
    { id: "m-4", session_id: "support-42", role: "user", content: "I work at Example Corp.", long_term: true, created_at: "2025-01-02T10:01:00" },
  ];
  const sessions = () => {
    const groups = new Map<string, { session_id: string; memories: number; long_term: number; last_at: string }>();
    for (const row of memories) {
      const group = groups.get(row.session_id) ?? { session_id: row.session_id, memories: 0, long_term: 0, last_at: "" };
      groups.set(row.session_id, { ...group, memories: group.memories + 1, long_term: group.long_term + Number(row.long_term), last_at: row.created_at > group.last_at ? row.created_at : group.last_at });
    }
    return [...groups.values()].sort((a, b) => b.last_at.localeCompare(a.last_at));
  };
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/memory/sessions") return sessions();
    if (path === "/v1/memory" && method === "GET") {
      expect(query.get("limit")).toBe("100");
      return memories.filter(row => row.session_id === query.get("session_id") || row.long_term);
    }
    if (path === "/v1/memory" && method === "POST") {
      expect(body).toEqual({ session_id: "support-42", content: "Prefers short answers.", role: "assistant", long_term: true });
      const row = { id: "m-5", created_at: "2025-01-02T10:02:00", ...body } as Memory;
      memories = [...memories, row]; return new Reply(201, row);
    }
    if (path === "/v1/memory/m-2" && method === "DELETE") { memories = memories.filter(row => row.id !== "m-2"); return new Reply(204); }
    if (path === "/v1/memory" && method === "DELETE") {
      expect(Object.fromEntries(query)).toEqual({ session_id: "support-42", include_long_term: "true" });
      const before = memories.length;
      memories = memories.filter(row => row.session_id !== "support-42");
      return { deleted: before - memories.length };
    }
  });
  await connect(page); await go(page, "Memory");
  const session = (id: string) => page.getByRole("button", { name: new RegExp(`^${id}`) });
  await expect(page.getByRole("heading", { name: "support-42", exact: true })).toBeVisible();
  await expect(session("support-42")).toHaveClass(/selected/);
  await expect(session("support-42")).toContainText("3 memories · 1 long-term");
  await expect(session("onboarding")).toContainText("1 memory · 1 long-term");
  await expect(page.getByText("3 memories stored in this session.")).toBeVisible();
  const recalled = page.getByRole("list", { name: "Recalled memories" }).getByRole("listitem");
  await expect(recalled).toHaveCount(4);
  await expect(recalled.first()).toContainText("long-term · from onboarding");
  await expect(recalled.first()).toContainText("The customer prefers email follow-ups.");
  await expect(recalled.nth(3).locator(".badge.shared")).toHaveText("long-term");

  // The label's text includes the textarea's mirrored value, so match the prefix.
  await page.getByLabel(/^Content/).fill("Prefers short answers.");
  await page.getByLabel("Role").selectOption("assistant");
  await page.getByRole("checkbox", { name: /^Long-term/ }).check();
  await page.getByRole("button", { name: "Save memory" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Memory saved." })).toBeVisible();
  await expect(recalled).toHaveCount(5);
  await expect(recalled.nth(4)).toContainText(/assistant\s*long-term.*Prefers short answers\./);
  await expect(session("support-42")).toContainText("4 memories · 2 long-term");
  await expect(page.getByLabel(/^Content/)).toHaveValue("");
  await expect(page.getByRole("checkbox", { name: /^Long-term/ })).not.toBeChecked();
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("memory-desktop.png"), fullPage: true });
  await fitsMobile(page);
  await page.screenshot({ path: testInfo.outputPath("memory-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1280, height: 720 });

  await page.getByRole("button", { name: "Forget “My name is Ada.”" }).click();
  await page.getByRole("group", { name: "Forget “My name is Ada.”" }).getByRole("button", { name: "Forget memory" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Memory forgotten." })).toBeVisible();
  await expect(recalled).toHaveCount(4);
  await expect(page.getByRole("list", { name: "Recalled memories" })).not.toContainText("My name is Ada.");

  const clearing = page.getByRole("region", { name: "Clear this session" });
  await clearing.getByRole("checkbox", { name: "Also delete long-term memories created in this session" }).check();
  await clearing.getByRole("button", { name: "Clear session" }).click();
  await clearing.getByRole("button", { name: "Delete all its memories" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Deleted" })).toHaveText("Deleted 3 memories.");
  await expect(session("support-42")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "support-42", exact: true })).toBeVisible();
  await expect(page.getByText("Session memory count unavailable.")).toBeVisible();
  await expect(recalled).toHaveCount(1);
  await expect(recalled.first()).toContainText("long-term · from onboarding");
  await expect(clearing.getByRole("checkbox")).not.toBeChecked();

  await page.getByLabel("Session ID").fill("support-99");
  await page.getByRole("button", { name: "Open session" }).click();
  await expect(page.getByRole("heading", { name: "support-99", exact: true })).toBeVisible();
  await expect(page.getByLabel("Session ID")).toHaveValue("");
});

test("refresh reloads recalled memories and unknown sessions have no empty count", async ({ page }) => {
  let added = false;
  const sessions = Array.from({ length: 100 }, (_, i) => ({ session_id: `session-${i}`, memories: 1, long_term: 0 }));
  await mock(page, (path, method, _body, query) => {
    if (path === "/v1/memory/sessions") return sessions;
    if (path === "/v1/memory" && method === "GET") {
      const session = query.get("session_id");
      const entries = [{ id: "m-1", session_id: session, role: "user", content: "Existing memory", long_term: false }];
      if (session === "session-0" && added) entries.push({ id: "m-2", session_id: session, role: "user", content: "New memory", long_term: false });
      return entries;
    }
  });
  await connect(page); await go(page, "Memory");
  await expect(page.getByRole("heading", { name: "session-0", exact: true })).toBeVisible();
  const recalled = page.getByRole("list", { name: "Recalled memories" });
  await expect(recalled).toContainText("Existing memory");
  added = true;
  sessions[0].memories = 2;
  await page.getByRole("button", { name: "Refresh ↻" }).click();
  await expect(page.getByText("2 memories stored in this session.")).toBeVisible();
  await expect(recalled).toContainText("New memory");

  await page.getByLabel("Session ID").fill("session-old");
  await page.getByRole("button", { name: "Open session" }).click();
  await expect(page.getByRole("heading", { name: "session-old", exact: true })).toBeVisible();
  await expect(page.getByText("Session memory count unavailable.")).toBeVisible();
  await expect(recalled).toContainText("Existing memory");
  await expect(page.getByText("Nothing stored in this session yet.")).toHaveCount(0);
});

test("memory mutations lock session navigation and drafts until they finish", async ({ page }) => {
  let release: (() => void) | undefined;
  let pending: Promise<void> = Promise.resolve();
  let reordered = false;
  let failSave = false;
  const rows = [
    { session_id: "session-a", memories: 1, long_term: 0 },
    { session_id: "session-b", memories: 1, long_term: 0 },
  ];
  await mock(page, async (path, method, _body, query) => {
    if (path === "/v1/memory/sessions") return reordered ? [...rows].reverse() : rows;
    if (path === "/v1/memory" && method === "GET") return [{ id: "m-1", session_id: query.get("session_id"), role: "user", content: "Existing memory", long_term: false }];
    if ((path === "/v1/memory" && method !== "GET") || (path === "/v1/memory/m-1" && method === "DELETE")) {
      await pending;
      reordered = true;
      if (method === "POST" && failSave) return new Reply(500, { detail: "Save failed" });
      return method === "DELETE" && path === "/v1/memory" ? { deleted: 1 } : method === "POST" ? new Reply(201, {}) : new Reply(204);
    }
  });
  await connect(page); await go(page, "Memory");
  await expect(page.getByRole("heading", { name: "session-a", exact: true })).toBeVisible();
  const content = page.getByLabel(/^Content/);
  const sessionId = page.getByLabel("Session ID");
  const sessionB = page.getByRole("button", { name: /^session-b/ });
  const clearing = page.getByRole("region", { name: "Clear this session" });

  for (const operation of ["save", "forget", "clear", "failed save"]) {
    pending = new Promise<void>(resolve => { release = resolve; });
    failSave = operation === "failed save";
    await content.fill("Draft for session A");
    await sessionId.fill("session-c");
    if (operation === "save" || operation === "failed save") await page.getByRole("button", { name: "Save memory" }).click();
    if (operation === "forget") {
      await page.getByRole("button", { name: "Forget “Existing memory”" }).click();
      await page.getByRole("group", { name: "Forget “Existing memory”" }).getByRole("button", { name: "Forget memory" }).click();
    }
    if (operation === "clear") {
      await clearing.getByRole("button", { name: "Clear session" }).click();
      await clearing.getByRole("button", { name: "Delete session memories" }).click();
    }
    await expect(sessionB).toBeDisabled();
    await expect(sessionId).toBeDisabled();
    await expect(page.getByRole("button", { name: "Open session" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "Refresh ↻" })).toBeDisabled();
    await expect(content).toBeDisabled();
    await expect(page.getByLabel("Role")).toBeDisabled();
    await expect(page.getByRole("checkbox", { name: /^Long-term/ })).toBeDisabled();
    await expect(clearing.getByRole("checkbox")).toBeDisabled();
    release!();
    await expect(sessionB).toBeEnabled();
    await expect(page.getByRole("heading", { name: "session-a", exact: true })).toBeVisible();
    await expect(sessionId).toHaveValue("session-c");
    await expect(content).toHaveValue(operation === "save" ? "" : "Draft for session A");
    if (failSave) await expect(page.getByRole("alert").filter({ hasText: "Save failed" })).toBeVisible();
  }
  await sessionB.click();
  await content.fill("Draft for session B");
  await expect(page.getByRole("heading", { name: "session-b", exact: true })).toBeVisible();
  await expect(content).toHaveValue("Draft for session B");
});

test("playground options shape requests and the conversation can be cleared", async ({ page }, testInfo) => {
  const bodies: Body[] = [];
  await mock(page);
  await page.route("**/v1/chat/completions", async route => {
    bodies.push(route.request().postDataJSON());
    await route.fulfill({ contentType: "text/event-stream", body: `data: {"choices":[{"delta":{"content":"Answer ${bodies.length}."}}]}\n\ndata: [DONE]\n\n` });
  });
  await connect(page);
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("local-model");
  await expect(page.getByRole("button", { name: "Clear conversation" })).toBeDisabled();
  await page.getByText("Options", { exact: true }).click();
  await page.getByLabel("System prompt").fill("Answer in one sentence.");
  await page.getByLabel("Temperature").fill("3");
  await page.getByLabel("Max tokens").fill("256");
  await expect(page.locator("details.options summary")).toContainText("system prompt · temperature 3 · max 256 tokens");
  await page.getByLabel("Message", { exact: true }).fill("Hello");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "Temperature" })).toHaveText("Temperature must be between 0 and 2.");
  await expect(page.getByLabel("Message", { exact: true })).toHaveValue("Hello");
  expect(bodies).toEqual([]);

  await page.getByLabel("Temperature").fill("0.7");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByRole("log")).toContainText("Answer 1.");
  await expect(page.getByRole("alert").filter({ hasText: "Temperature" })).toHaveCount(0);
  await page.getByLabel("Message", { exact: true }).fill("And then?");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByRole("log")).toContainText("Answer 2.");
  const system = { role: "system", content: "Answer in one sentence." };
  expect(bodies).toEqual([
    { model: "local-model", stream: true, temperature: 0.7, max_tokens: 256, messages: [system, { role: "user", content: "Hello" }] },
    { model: "local-model", stream: true, temperature: 0.7, max_tokens: 256, messages: [system, { role: "user", content: "Hello" }, { role: "assistant", content: "Answer 1." }, { role: "user", content: "And then?" }] },
  ]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("playground-options.png"), fullPage: true });

  await page.getByRole("button", { name: "Clear conversation" }).click();
  await expect(page.getByRole("heading", { name: "What will you build today?" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Clear conversation" })).toBeDisabled();
  await expect(page.getByLabel("System prompt")).toHaveValue("Answer in one sentence.");
  await fitsMobile(page);
});

test("the console sends security headers and runs without CSP violations", async ({ page }) => {
  await page.addInitScript(() => {
    const violations: string[] = [];
    (window as unknown as { violations: string[] }).violations = violations;
    document.addEventListener("securitypolicyviolation", event => violations.push(`${event.violatedDirective} ${event.blockedURI}`));
  });
  await mock(page);
  const response = await page.goto("/");
  const headers = response!.headers();
  expect(headers["content-security-policy"]).toContain("connect-src 'self' http://localhost:8000;");
  expect(headers["content-security-policy"]).toContain("frame-ancestors 'none'");
  expect(headers["content-security-policy"]).not.toContain("unsafe-eval");
  expect(headers).toMatchObject({ "x-frame-options": "DENY", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer", "x-robots-tag": "noindex, nofollow" });
  expect(headers["x-powered-by"]).toBeUndefined();
  await page.getByRole("button", { name: "Use local dev key" }).click();
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("local-model");
  await go(page, "Settings");
  await expect(page.getByRole("region", { name: "This key" })).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { violations: string[] }).violations)).toEqual([]);
});

test("tabs deep-link through the URL hash, follow history, and disconnect forgets the key", async ({ page }, testInfo) => {
  await mock(page, path => {
    if (path === "/v1/me") return { id: "key-dev", name: "CI pipeline", role: "developer", project_id: "project-1", project_name: "Default project", expires_at: "2099-04-01T00:00:00+00:00" };
    if (path === "/v1/usage") return USAGE;
  });
  await page.goto("/#settings");
  await expect(page.getByRole("heading", { name: "Settings", level: 1 })).toBeVisible();
  await page.getByRole("button", { name: "Use local dev key" }).click();
  await expect(page.getByRole("region", { name: "Settings workspace" })).toBeVisible();
  await go(page, "Traces");
  await expect(page).toHaveURL(/#traces$/);
  await expect(page).toHaveTitle("Traces · SI");
  await page.goBack();
  await expect(page).toHaveURL(/#settings$/);
  await expect(page.getByRole("region", { name: "Settings workspace" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Administration" })).toContainText("This is a developer key.");

  await page.getByRole("link", { name: "Skip to content" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("main")).toBeFocused();
  await expect(page).toHaveURL(/#settings$/);
  await page.mouse.move(0, 0);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("deep-link-settings.png"), fullPage: true });

  await page.getByRole("button", { name: "Disconnect" }).click();
  await expect(page.getByText("Your workspace is ready")).toBeVisible();
  await expect(page.getByLabel("API key", { exact: true })).toHaveValue("");
  await expect(page.getByRole("button", { name: "Disconnect" })).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Settings", level: 1 })).toBeVisible();
  await expect(page.getByText("Your workspace is ready")).toBeVisible();
});

test("the composer sends on Enter and keeps Shift+Enter for new lines", async ({ page }) => {
  const bodies: Body[] = [];
  await mock(page);
  await page.route("**/v1/chat/completions", async route => {
    bodies.push(route.request().postDataJSON());
    await route.fulfill({ contentType: "text/event-stream", body: 'data: {"choices":[{"delta":{"content":"Noted."}}]}\n\ndata: [DONE]\n\n' });
  });
  await connect(page);
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("local-model");
  const message = page.getByLabel("Message", { exact: true });
  await message.click();
  await page.keyboard.type("First line");
  await page.keyboard.press("Shift+Enter");
  await page.keyboard.type("Second line");
  await expect(message).toHaveValue("First line\nSecond line");
  expect(bodies).toEqual([]);
  await page.keyboard.press("Enter");
  await expect(page.getByRole("log")).toContainText("Noted.");
  expect(bodies).toEqual([{ model: "local-model", stream: true, messages: [{ role: "user", content: "First line\nSecond line" }] }]);
  await expect(message).toHaveValue("");
  await expect(message).toBeFocused();
});

test("unreachable APIs explain themselves and server errors carry the request ID", async ({ page }) => {
  await page.route("http://localhost:8000/**", route => route.abort("connectionrefused"));
  await connect(page);
  await expect(page.getByRole("alert").first()).toHaveText("Cannot reach the API at http://localhost:8000. Check that it is running and that CORS_ORIGINS allows this console.");
  await page.unroute("http://localhost:8000/**");
  await mock(page, path => path === "/v1/models"
    ? new Reply(500, { detail: "Internal server error", request_id: "3f2a9c" }, { "X-Request-ID": "3f2a9c", "Access-Control-Expose-Headers": "X-Request-ID" })
    : undefined);
  await go(page, "Agents");
  await go(page, "Playground");
  await expect(page.getByRole("alert").first()).toHaveText("API 500: Internal server error (request 3f2a9c)");
});

test("API keys can expire, show their last use, and copy once", async ({ page, context }, testInfo) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const keys: Record<string, unknown>[] = [
    { id: "key-admin", project_id: "project-1", name: "Local admin", role: "admin", revoked: false, last_used_at: "2025-01-02T10:00:00", expires_at: null },
    { id: "key-temp", project_id: "project-1", name: "Contractor", role: "developer", revoked: false, last_used_at: null, expires_at: "2020-01-01T00:00:00" },
  ];
  const bodies: Body[] = [];
  await mock(page, (path, method, body) => {
    if (path === "/v1/me") return { id: "key-admin", name: "Local admin", role: "admin", project_id: "project-1", project_name: "Default project", expires_at: "2099-03-01T12:00:00+00:00" };
    if (path === "/v1/usage") return USAGE;
    if (path === "/v1/api-keys" && method === "POST") {
      bodies.push(body);
      keys.push({ id: "key-ci", project_id: "project-1", name: "CI pipeline", role: "developer", revoked: false, last_used_at: null, expires_at: "2099-04-01T00:00:00+00:00" });
      return new Reply(201, { id: "key-ci", name: "CI pipeline", role: "developer", expires_at: "2099-04-01T00:00:00+00:00", key: "si_example_copy_me" });
    }
    if (path === "/v1/api-keys") return keys;
  });
  await connect(page); await go(page, "Settings");
  const local = (value: string, format: "date" | "time") => page.evaluate(([value, format]) => format === "date" ? new Date(value).toLocaleDateString() : new Date(value).toLocaleString(), [value, format] as const);
  await expect(page.getByRole("region", { name: "This key" }).locator("dd").last()).toHaveText(await local("2099-03-01T12:00:00+00:00", "time"));

  const keyList = page.getByRole("region", { name: "API keys", exact: true });
  const rows = keyList.getByRole("row");
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(1)).toContainText(/Local admin\s*this key\s*key-admin\s*admin\s*Active\s*Never/);
  await expect(rows.nth(1).locator("time")).toHaveText(await local("2025-01-02T10:00:00Z", "date"));
  await expect(rows.nth(2)).toContainText(/Contractor\s*key-temp\s*developer\s*Expired/);
  await expect(rows.nth(2).locator("time")).toHaveAttribute("datetime", "2020-01-01T00:00:00");
  await expect(rows.nth(2).getByRole("cell").nth(4)).toHaveText("Never");
  await expect(rows.nth(2).getByRole("button", { name: "Revoke Contractor" })).toBeVisible();

  await keyList.getByLabel("Key name").fill("CI pipeline");
  await expect(keyList.getByLabel("Role")).toHaveAccessibleDescription("Builds and runs agents, knowledge, memory, prompts, and evals.");
  await keyList.getByLabel("Expires").selectOption("90");
  await keyList.getByRole("button", { name: "Create key" }).click();
  const issued = page.getByRole("region", { name: "New API key" });
  await expect(issued).toContainText(`Expires ${await local("2099-04-01T00:00:00+00:00", "time")}.`);
  await issued.getByRole("button", { name: "Copy key" }).click();
  await expect(issued).toContainText("Copied to the clipboard.");
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("si_example_copy_me");
  expect(bodies).toEqual([{ name: "CI pipeline", role: "developer", expires_in_days: 90 }]);
  await expect(rows).toHaveCount(4);
  await expect(rows.nth(2)).toContainText(/CI pipeline\s*key-ci\s*developer\s*Active/);
  await expect(rows.nth(3)).toContainText("Expired");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("settings-key-lifecycle.png"), fullPage: true });
  await issued.getByRole("button", { name: "I’ve stored it" }).click();
  await expect(issued).toHaveCount(0);
});

test("traces load older spans page by page", async ({ page }, testInfo) => {
  const queries: string[] = [];
  const span = (n: number) => ({ id: `span-${String(n).padStart(3, "0")}`, kind: "request", name: `GET /v1/agents/${n}`, run_id: null, latency_ms: 2, tokens: 0, cost: 0, created_at: "2025-01-02T10:00:00", inputs: {}, outputs: {} });
  await mock(page, (path, method, body, query) => {
    if (path !== "/v1/traces") return;
    queries.push(query.toString());
    return query.get("before") === "span-050" ? Array.from({ length: 3 }, (_, i) => span(51 + i)) : Array.from({ length: 50 }, (_, i) => span(1 + i));
  });
  await connect(page); await go(page, "Traces");
  await expect(page.locator(".trace")).toHaveCount(50);
  const older = page.getByRole("button", { name: "Load older spans" });
  await older.scrollIntoViewIfNeeded();
  await page.screenshot({ path: testInfo.outputPath("traces-paging.png") });
  await older.click();
  await expect(page.locator(".trace")).toHaveCount(53);
  await expect(page.getByText("Showing 53 spans.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Load older spans" })).toHaveCount(0);
  expect(queries).toEqual(["limit=50", "limit=50&before=span-050"]);
});

test("stale trace-page errors do not appear after changing filters", async ({ page }) => {
  const queries: string[] = [];
  let markOlderStarted!: () => void;
  let releaseOlder!: (result: Reply) => void;
  const olderStarted = new Promise<void>(resolve => { markOlderStarted = resolve; });
  const pendingOlder = new Promise<Reply>(resolve => { releaseOlder = resolve; });
  const span = (n: number) => ({ id: `span-${String(n).padStart(3, "0")}`, kind: "request", name: `GET /v1/agents/${n}`, run_id: null, latency_ms: 2, tokens: 0, cost: 0, created_at: "2025-01-02T10:00:00", inputs: {}, outputs: {} });
  await mock(page, async (path, method, body, query) => {
    if (path !== "/v1/traces") return;
    queries.push(query.toString());
    if (query.has("before")) {
      markOlderStarted();
      return pendingOlder;
    }
    if (query.has("kind")) return [];
    return Array.from({ length: 50 }, (_, i) => span(1 + i));
  });
  await connect(page); await go(page, "Traces");
  await expect(page.locator(".trace")).toHaveCount(50);
  await page.getByRole("button", { name: "Load older spans" }).click();
  await olderStarted;
  await page.getByLabel("Kind").selectOption("model");
  await expect.poll(() => queries).toContain("kind=model&limit=50");
  const failedResponse = page.waitForResponse(response => response.url().includes("before=span-050"));
  releaseOlder(new Reply(500, { detail: "Old cursor failed" }));
  await failedResponse;
  await expect(page.locator(".error")).toHaveCount(0);
});

test("SSE parser preserves partial UTF-8, line boundaries, final events and DONE", async () => {
  const bytes = new TextEncoder().encode('data: {"choices":\r\ndata: [{"delta":{"content":"🌍"}}]}\r\n\r\ndata: {"choices":[{"delta":{"content":" ok"}}]}\n\ndata: [DONE]\n\ndata: invalid\n\n');
  const stream = new ReadableStream<Uint8Array>({ start(controller) { for (let i = 0; i < bytes.length; i++) controller.enqueue(bytes.slice(i, i + 1)); controller.close(); } });
  const api = new Api("test-only");
  api.response = async () => new Response(stream);
  let output = "";
  await streamChat(api, {}, new AbortController().signal, chunk => { output += chunk; });
  expect(output).toBe("🌍 ok");
  api.response = async () => new Response('data: {"choices":[{"delta":{"content":"final"}}]}');
  await streamChat(api, {}, new AbortController().signal, chunk => { output += chunk; });
  expect(output).toBe("🌍 okfinal");
});

test("rate finished runs and collect them into a saved dataset", async ({ page }, testInfo) => {
  const agent = { id: "agent-1", name: "Support bot", system_prompt: "Help", model: "local-model", tools: [], collection_ids: [], max_steps: 8 };
  const run = { id: "run-1", agent_id: "agent-1", input: "How do I reset my password?", output: "Open Settings, then choose Reset password.", status: "completed", events: [], created_at: "2025-01-02T10:00:00" };
  let feedback: Record<string, unknown>[] = [];
  const posted: Body[] = [];
  const appended: Body[] = [];
  const datasets = [{ id: "ds-1", name: "Support answers", description: "", item_count: 4 }];
  await mock(page, (path, method, body) => {
    if (path === "/v1/agents") return { data: [agent] };
    if (path === "/v1/runs") return { data: [run] };
    if (path === "/v1/runs/run-1") return run;
    if (path === "/v1/runs/run-1/feedback" && method === "POST") {
      posted.push(body);
      const item = { id: `fb-${posted.length}`, run_id: "run-1", score: body?.score, comment: body?.comment ?? null, created_at: "2025-01-02T10:05:00" };
      feedback = [item, ...feedback];
      return new Reply(201, item);
    }
    if (path === "/v1/runs/run-1/feedback") return feedback;
    if (path === "/v1/feedback/fb-1" && method === "DELETE") { feedback = feedback.filter(item => item.id !== "fb-1"); return new Reply(204); }
    if (path === "/v1/datasets") return datasets;
    if (path === "/v1/datasets/ds-1/items" && method === "POST") {
      appended.push(body);
      datasets[0].item_count += 1;
      return { ...datasets[0] };
    }
  });
  await connect(page); await go(page, "Agents");
  await page.getByRole("button", { name: /^Support bot/ }).click();
  await page.getByRole("region", { name: "Recent runs" }).getByRole("button", { name: /reset my password/ }).click();
  const rating = page.getByRole("region", { name: "Run feedback" });
  await rating.getByLabel(/^Comment/).fill("Clear and correct");
  await rating.getByRole("button", { name: "👍 Good response" }).click();
  await expect(rating.getByRole("status")).toHaveText("Marked as a good response.");
  await expect(rating.getByRole("listitem")).toContainText("Good Clear and correct");
  await expect(rating.getByLabel(/^Comment/)).toHaveValue("");
  await rating.getByRole("button", { name: "👎 Bad response" }).click();
  await expect(rating.getByRole("listitem")).toHaveCount(2);
  expect(posted).toEqual([{ score: 1, comment: "Clear and correct" }, { score: 0 }]);
  await expect(rating.getByRole("combobox", { name: "Dataset" })).toHaveValue("ds-1");
  await rating.getByRole("button", { name: "Add to dataset" }).click();
  await expect(rating.getByRole("status")).toHaveText("Added to Support answers (5 cases).");
  expect(appended).toEqual([{ items: [{ input: run.input, expected: run.output }] }]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("run-feedback-desktop.png"), fullPage: true });
  await rating.getByRole("button", { name: "Remove feedback 2" }).click();
  await rating.getByRole("button", { name: "Remove feedback", exact: true }).click();
  await expect(rating.getByRole("listitem")).toHaveCount(1);
  await expect(rating.getByRole("listitem")).toContainText("Bad");
  await fitsMobile(page);
});

test("pin prompt versions with labels, move them, and remove them", async ({ page }, testInfo) => {
  const labels: Record<string, number> = { staging: 2 };
  const requests: unknown[] = [];
  const prompts = () => [1, 2].map(version => ({ id: `p${version}`, name: "greeting", version, template: version === 1 ? "Hi {name}" : "Hello {name}", labels: Object.keys(labels).filter(label => labels[label] === version).sort() }));
  await mock(page, (path, method, body) => {
    if (path === "/v1/prompts") return { data: prompts() };
    if (path === "/v1/prompts/greeting/labels" && method === "POST") {
      requests.push(body);
      labels[String(body?.label)] = Number(body?.version);
      return { name: "greeting", label: body?.label, version: body?.version };
    }
    const removed = /^\/v1\/prompts\/greeting\/labels\/([^/]+)$/.exec(path);
    if (removed && method === "DELETE") { requests.push(`delete ${removed[1]}`); delete labels[removed[1]]; return new Reply(204); }
  });
  await connect(page); await go(page, "Prompts");
  await expect(page.getByRole("button", { name: /^greeting/ })).toContainText("v2 latest · 2 versions · staging");
  await expect(page.getByLabel("Labels on this version")).toHaveText("staging");
  await expect(page.getByRole("combobox", { name: "Version" }).locator("option")).toHaveText(["v2 (latest) · staging", "v1"]);
  await page.getByRole("combobox", { name: "Version" }).selectOption("1");
  const name = page.getByLabel("Label name");
  await name.fill("Production");
  await page.getByRole("button", { name: "Point label at v1" }).click();
  expect(await name.evaluate(input => (input as HTMLInputElement).validity.patternMismatch)).toBe(true);
  await name.fill("production");
  await page.getByRole("button", { name: "Point label at v1" }).click();
  await expect(page.getByRole("status")).toHaveText("Label production now points to v1.");
  await expect(page.getByLabel("Labels on this version")).toHaveText("production");
  await expect(page.getByRole("listitem").filter({ hasText: "production" })).toContainText("→ v1");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("prompt-labels-desktop.png"), fullPage: true });
  await page.getByRole("combobox", { name: "Version" }).selectOption("2");
  await name.fill("production");
  await page.getByRole("button", { name: "Point label at v2" }).click();
  await expect(page.getByLabel("Labels on this version")).toHaveText("productionstaging");
  await page.getByRole("button", { name: "Remove label staging" }).click();
  await page.getByRole("button", { name: "Remove staging" }).click();
  await expect(page.getByRole("status")).toHaveText("Removed label staging.");
  await expect(page.getByLabel("Labels on this version")).toHaveText("production");
  expect(requests).toEqual([{ label: "production", version: 1 }, { label: "production", version: 2 }, "delete staging"]);
  await fitsMobile(page);
});

test("save evaluation datasets and run them against a prompt label", async ({ page }, testInfo) => {
  let datasets: Record<string, unknown>[] = [{ id: "ds-1", name: "Regression suite", description: "Known good answers", item_count: 12 }];
  const created: Body[] = [];
  const evalBodies: Body[] = [];
  await mock(page, (path, method, body) => {
    if (path === "/v1/prompts") return { data: [{ id: "p1", name: "greeting", version: 1, template: "Hi {input}", labels: ["production"] }, { id: "p2", name: "greeting", version: 2, template: "Hello {input}", labels: [] }] };
    if (path === "/v1/datasets" && method === "POST") {
      created.push(body);
      const item = { id: "ds-2", name: body?.name, description: "", items: body?.items, item_count: (body?.items as unknown[]).length };
      datasets = [item, ...datasets];
      return new Reply(201, item);
    }
    if (path === "/v1/datasets") return datasets;
    if (path === "/v1/datasets/ds-1" && method === "DELETE") { datasets = datasets.filter(item => item.id !== "ds-1"); return new Reply(204); }
    if (path === "/v1/evals" && method === "POST") {
      evalBodies.push(body);
      return { id: "eval-1", status: "completed", score: 1, results: [{ index: 0, input: "Ada", expected: "Hi Ada", output: "Hi Ada", score: 1, passed: true }], config: { scorer: body?.scorer, prompt_name: "greeting", prompt_version: 1, prompt_label: "production", dataset_id: "ds-1", dataset_name: "Regression suite", cases: 12 }, created_at: "2025-01-02T10:00:00" };
    }
  });
  await connect(page); await go(page, "Evals");
  await page.getByRole("combobox", { name: "Target type" }).selectOption("prompt");
  await expect(page.getByRole("combobox", { name: "Version", exact: true }).locator("option")).toHaveText(["Latest", "Label: production", "v2", "v1"]);
  await page.getByRole("combobox", { name: "Version", exact: true }).selectOption("label:production");
  await page.getByLabel("Dataset (JSON)").fill('[{"input":"Ada","expected":"Hi Ada"}]');
  await page.getByLabel("Dataset name").fill("Smoke");
  await page.getByRole("button", { name: "Save as dataset" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved dataset Smoke.");
  expect(created).toEqual([{ name: "Smoke", items: [{ input: "Ada", expected: "Hi Ada" }] }]);
  const source = page.getByRole("combobox", { name: "Dataset source" });
  await expect(source).toHaveValue("ds-2");
  await expect(page.getByLabel("Dataset (JSON)")).toHaveCount(0);
  await source.selectOption("ds-1");
  await expect(page.getByText("Known good answers · 12 cases.")).toBeVisible();
  await page.getByRole("button", { name: "Run evaluation" }).click();
  const latest = page.getByRole("region", { name: "Latest result" });
  await expect(latest).toContainText("Exact match · Prompt greeting v1 (production) · Dataset Regression suite · 12 cases");
  expect(evalBodies).toEqual([{ dataset_id: "ds-1", scorer: "exact_match", threshold: 1, prompt_name: "greeting", prompt_label: "production", model: "local-model" }]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("eval-datasets-desktop.png"), fullPage: true });
  await page.getByRole("button", { name: "Delete dataset", exact: true }).click();
  await page.getByRole("button", { name: "Delete saved dataset" }).click();
  await expect(page.getByRole("status")).toHaveText("Dataset deleted.");
  await expect(source).toHaveValue("");
  await expect(source.locator("option")).toHaveText(["Paste JSON cases", "Saved: Smoke (1 case)"]);
  await fitsMobile(page);
});

test("traces summarise usage by model, day, runs and feedback", async ({ page }, testInfo) => {
  const windows: string[] = [];
  await mock(page, (path, _method, _body, query) => {
    if (path === "/v1/analytics") {
      windows.push(String(query.get("days")));
      return {
        days: Number(query.get("days")), since: "2025-01-01T00:00:00+00:00",
        totals: { calls: 1240, tokens: 385000, cost: 1.2345, avg_latency_ms: 412.4 },
        by_model: [
          { kind: "gateway", model: "openai:gpt-6-luna", calls: 1000, tokens: 350000, cost: 1.2, avg_latency_ms: 450 },
          { kind: "embedding", model: "local-embed", calls: 240, tokens: 35000, cost: 0.0345, avg_latency_ms: 254 },
        ],
        by_day: [{ date: "2025-01-01", calls: 400, tokens: 1, cost: 0 }, { date: "2025-01-02", calls: 840, tokens: 1, cost: 0 }],
        runs: { total: 52, by_status: { completed: 48, failed: 4 } },
        feedback: { count: 20, positive: 17, average_score: 0.85 },
      };
    }
  });
  await connect(page); await go(page, "Traces");
  const analytics = page.getByRole("region", { name: "Usage analytics" });
  await expect(analytics.getByText("1,240", { exact: true })).toBeVisible();
  await expect(analytics).toContainText("$1.2345");
  await expect(analytics).toContainText("412 ms");
  await expect(analytics).toContainText("85% of 20 ratings");
  await expect(analytics).toContainText("Runs: 48 completed · 4 failed");
  await expect(analytics.getByRole("img", { name: /Model calls per day: 2025-01-01 400, 2025-01-02 840/ })).toBeVisible();
  await expect(analytics.getByRole("row")).toHaveCount(3);
  await expect(analytics.getByRole("row").nth(1)).toContainText("openai:gpt-6-luna");
  await analytics.getByRole("combobox", { name: "Window" }).selectOption("7");
  await expect.poll(() => windows.at(-1)).toBe("7");
  expect(windows[0]).toBe("30");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("analytics-desktop.png"), fullPage: true });
  await fitsMobile(page);
  await page.screenshot({ path: testInfo.outputPath("analytics-mobile.png"), fullPage: true });
});

test("annotation queues collect runs and record each review as feedback", async ({ page }, testInfo) => {
  type Item = { id: string; queue_id: string; run_id: string; status: string; score: number | null; comment: string | null; completed_at: string | null; created_at: string; run: Record<string, unknown> };
  const runs: Record<string, Record<string, unknown>> = {
    "run-1": { id: "run-1", agent_id: "agent-1", status: "completed", input: "How do I reset my password?", output: "Open Settings → Security, then choose Reset password. We email a link that works for 30 minutes.", error: null, created_at: "2025-01-02T10:00:00" },
    "run-2": { id: "run-2", agent_id: "agent-1", status: "failed", input: "Cancel my subscription and refund this month.", output: null, error: "Tool billing_lookup timed out after 30s", created_at: "2025-01-02T10:04:00" },
    "run-3": { id: "run-3", agent_id: "agent-1", status: "completed", input: "Do you ship to Canada?", output: "Yes. Orders to Canada arrive in 5–7 business days.", error: null, created_at: "2025-01-02T10:09:00" },
  };
  let queues = [{ id: "queue-1", name: "Weekly quality sample", description: "Random 5% of support runs.", created_at: "2025-01-01T09:00:00" }];
  let items: Item[] = [{ id: "item-0", queue_id: "queue-1", run_id: "run-1", status: "done", score: 1, comment: null, completed_at: "2025-01-01T09:30:00", created_at: "2025-01-01T09:00:00", run: runs["run-1"] }];
  const enqueued: Body[] = [];
  const reviews: { item: string; body: Body }[] = [];
  const counts = (queue: string) => Object.fromEntries(["pending", "done", "skipped"].map(status => [status, items.filter(item => item.queue_id === queue && item.status === status).length]));
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/annotation-queues" && method === "POST") {
      const queue = { id: "queue-2", name: String(body?.name), description: String(body?.description), created_at: "2025-01-02T11:00:00" };
      queues = [queue, ...queues];
      return new Reply(201, { ...queue, counts: counts(queue.id) });
    }
    if (path === "/v1/annotation-queues") return queues.map(queue => ({ ...queue, counts: counts(queue.id) }));
    const match = path.match(/^\/v1\/annotation-queues\/(queue-\d)(?:\/(items|next))?(?:\/(item-\d))?$/);
    if (!match) return;
    const [, queue, part, itemId] = match;
    if (!part && method === "DELETE") { queues = queues.filter(row => row.id !== queue); items = items.filter(item => item.queue_id !== queue); return new Reply(204); }
    if (part === "next") { const pending = items.filter(item => item.queue_id === queue && item.status === "pending"); return { item: pending[0] ?? null, pending: pending.length }; }
    if (part === "items" && itemId && method === "POST") {
      reviews.push({ item: itemId, body });
      items = items.map(item => item.id === itemId ? { ...item, status: body?.skip ? "skipped" : "done", score: body?.skip ? null : body?.score as number, comment: (body?.comment as string) ?? null, completed_at: "2025-01-02T11:10:00" } : item);
      return items.find(item => item.id === itemId);
    }
    if (part === "items" && method === "POST") {
      enqueued.push(body);
      const ids = body?.run_ids as string[];
      const missing = ids.find(id => !runs[id]);
      if (missing) return new Reply(404, { detail: `Run not found: ${missing}` });
      const fresh = ids.filter(id => !items.some(item => item.queue_id === queue && item.run_id === id));
      items = [...items, ...fresh.map((id, i) => ({ id: `item-${items.length + i + 1}`, queue_id: queue, run_id: id, status: "pending", score: null, comment: null, completed_at: null, created_at: "2025-01-02T11:01:00", run: runs[id] }))];
      return new Reply(201, { added: fresh.length, skipped: ids.length - fresh.length });
    }
    if (part === "items") return items.filter(item => item.queue_id === queue && (!query.get("status") || item.status === query.get("status")));
  });
  await connect(page); await go(page, "Annotations");
  await expect(page.getByRole("button", { name: /^Weekly quality sample/ })).toContainText("0 pending · 1 reviewed · 0 skipped");
  await page.getByLabel("Queue name").fill("Billing escalations");
  await page.getByLabel(/^Description/).fill("Did the agent resolve the billing question or hand off correctly?");
  await page.getByRole("button", { name: "Create queue" }).click();
  await expect(page.getByRole("form", { name: "New queue" }).getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Created queue Billing escalations.");
  const review = page.getByRole("region", { name: "Review", exact: true });
  await expect(review.getByRole("heading", { name: "Billing escalations" })).toBeVisible();
  await expect(review).toContainText("Nothing left to review.");

  const queued = page.getByRole("region", { name: "Queue items" });
  await expect(queued.getByLabel(/^Run IDs/)).toHaveJSProperty("tagName", "TEXTAREA");
  await queued.getByLabel(/^Run IDs/).fill("run-404");
  await queued.getByRole("button", { name: "Add to queue" }).click();
  await expect(queued.getByRole("alert")).toHaveText("API 404: Run not found: run-404");
  await queued.getByLabel(/^Run IDs/).fill("run-1, run-2 run-3\nrun-1");
  await queued.getByRole("button", { name: "Add to queue" }).click();
  await expect(queued.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Added 3 runs.");
  await queued.getByLabel(/^Run IDs/).fill("run-2");
  await queued.getByRole("button", { name: "Add to queue" }).click();
  await expect(queued.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Added 0 runs; 1 already queued.");
  expect(enqueued).toEqual([{ run_ids: ["run-404"] }, { run_ids: ["run-1", "run-2", "run-3"] }, { run_ids: ["run-2"] }]);
  await expect(page.getByRole("button", { name: /^Billing escalations/ })).toContainText("3 pending · 0 reviewed · 0 skipped");

  const current = review.getByRole("region", { name: "Run under review" });
  await expect(current).toContainText("How do I reset my password?");
  await expect(current).toContainText("3 runs pending");
  await current.getByLabel(/^Comment/).fill("Accurate and links the right page.");
  await current.getByRole("button", { name: "👍 Good (1)" }).click();
  await expect(current).toContainText("Tool billing_lookup timed out after 30s");
  await expect(current.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Scored 1.00.");
  await expect(current.getByLabel(/^Comment/)).toHaveValue("");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("annotations.png"), fullPage: true });
  await current.getByLabel("Custom score").fill("0.25");
  await current.getByRole("button", { name: "Submit score" }).click();
  await expect(current).toContainText("Do you ship to Canada?");
  await current.getByRole("button", { name: "Skip" }).click();
  await expect(review).toContainText("Nothing left to review.");
  await expect(review.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Skipped.");
  expect(reviews).toEqual([
    { item: "item-2", body: { score: 1, comment: "Accurate and links the right page." } },
    { item: "item-3", body: { score: 0.25 } },
    { item: "item-4", body: { skip: true } },
  ]);
  await expect(page.getByRole("button", { name: /^Billing escalations/ })).toContainText("0 pending · 2 reviewed · 1 skipped");
  const rows = queued.getByRole("row");
  await expect(rows).toHaveCount(4);
  await expect(rows.nth(1)).toContainText(/reset my password\?\s*run-1\s*reviewed\s*1\.00\s*Accurate/);
  await queued.getByRole("combobox", { name: "Show" }).selectOption("skipped");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(1)).toContainText(/Canada\?\s*run-3\s*skipped\s*—/);
  await fitsMobile(page);
  await page.setViewportSize({ width: 1280, height: 720 });

  await review.getByRole("button", { name: "Delete queue" }).click();
  await review.getByRole("button", { name: "Delete queue and its items" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Deleted queue" })).toHaveText("Deleted queue Billing escalations.");
  await expect(page.getByRole("button", { name: /^Billing escalations/ })).toHaveCount(0);
  await expect(review.getByRole("heading", { name: "Weekly quality sample" })).toBeVisible();
});

test("annotation review conflicts refresh the queue without retrying the stale review", async ({ page }) => {
  const items = ["run-1", "run-2"].map((id, index) => ({
    id: `item-${index + 1}`, run_id: id, status: "pending",
    run: { id, status: "completed", input: `Input ${id}`, output: "Output" },
  }));
  let next = 0;
  let nextReads = 0;
  let submissions = 0;
  await mock(page, (path, method, body) => {
    if (path === "/v1/annotation-queues") return [{ id: "queue-1", name: "Review queue", counts: { pending: 2 - next, done: next, skipped: 0 } }];
    if (path === "/v1/annotation-queues/queue-1/next") { nextReads++; return { item: items[next] ?? null, pending: 2 - next }; }
    if (path === "/v1/annotation-queues/queue-1/items" && method === "GET") return items.map((item, index) => ({ ...item, status: index < next ? "done" : "pending" }));
    if (method === "POST" && path.startsWith("/v1/annotation-queues/queue-1/items/")) {
      submissions++;
      if (submissions === 1) return new Reply(500, { detail: "Temporary failure" });
      expect(path).toBe(`/v1/annotation-queues/queue-1/items/item-${next + 1}`);
      expect(body).toEqual(next === 0 ? { score: 1, comment: "Draft" } : { skip: true });
      next++;
      return new Reply(409, { detail: "Item was already reviewed" });
    }
  });
  await connect(page); await go(page, "Annotations");
  const review = page.getByRole("region", { name: "Review", exact: true });
  const current = review.getByRole("region", { name: "Run under review" });
  await expect(current).toContainText("Input run-1");
  await current.getByLabel(/^Comment/).fill("Draft");
  await current.getByRole("button", { name: "👍 Good (1)" }).click();
  await expect(review.getByRole("alert")).toContainText("API 500: Temporary failure");
  expect(nextReads).toBe(1);
  await expect(current.getByLabel(/^Comment/)).toHaveValue("Draft");
  await current.getByRole("button", { name: "👍 Good (1)" }).click();
  await expect(current).toContainText("Input run-2");
  await expect(current.getByLabel(/^Comment/)).toHaveValue("");
  await expect(review.getByRole("alert")).toContainText("API 409: Item was already reviewed");
  await expect(page.getByRole("button", { name: /^Review queue/ })).toContainText("1 pending · 1 reviewed");
  await current.getByRole("button", { name: "Skip" }).click();
  await expect(review).toContainText("Nothing left to review.");
  await expect(review.getByRole("alert")).toContainText("API 409: Item was already reviewed");
  await expect(page.getByRole("button", { name: /^Review queue/ })).toContainText("0 pending · 2 reviewed");
  expect(submissions).toBe(3);
  expect(nextReads).toBe(3);
});

test("finished runs can be sent to an annotation queue from Agents", async ({ page }) => {
  const agent = { id: "agent-1", name: "Support bot", system_prompt: "Help", model: "local-model", tools: [], collection_ids: [], max_steps: 8 };
  const run = { id: "run-1", agent_id: "agent-1", input: "How do I reset my password?", output: "Open Settings, then choose Reset password.", status: "completed", events: [], created_at: "2025-01-02T10:00:00" };
  const posted: { path: string; body: Body }[] = [];
  await mock(page, (path, method, body) => {
    if (path === "/v1/agents") return { data: [agent] };
    if (path === "/v1/runs") return { data: [run] };
    if (path === "/v1/runs/run-1") return run;
    if (path === "/v1/runs/run-1/feedback") return [{ id: "fb-1", run_id: "run-1", score: 1, comment: "Clear", source: "annotation", created_at: "2025-01-02T10:05:00" }];
    if (path === "/v1/annotation-queues") return [{ id: "queue-1", name: "Weekly quality sample", counts: { pending: 2, done: 7, skipped: 0 } }, { id: "queue-2", name: "Billing escalations", counts: { pending: 0, done: 0, skipped: 0 } }];
    if (path.endsWith("/items") && method === "POST") { posted.push({ path, body }); return new Reply(201, { added: posted.length === 1 ? 1 : 0, skipped: posted.length === 1 ? 0 : 1 }); }
  });
  await connect(page); await go(page, "Agents");
  await page.getByRole("button", { name: /^Support bot/ }).click();
  await page.getByRole("region", { name: "Recent runs" }).getByRole("button", { name: /reset my password/ }).click();
  const rating = page.getByRole("region", { name: "Run feedback" });
  await expect(rating.getByRole("listitem")).toContainText(/Good\s*Annotation\s*Clear/);
  await rating.getByRole("combobox", { name: "Annotation queue" }).selectOption("queue-2");
  await rating.getByRole("button", { name: "Add to queue" }).click();
  await expect(rating.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Queued for review in Billing escalations.");
  await rating.getByRole("button", { name: "Add to queue" }).click();
  await expect(rating.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Already in Billing escalations.");
  expect(posted).toEqual([{ path: "/v1/annotation-queues/queue-2/items", body: { run_ids: ["run-1"] } }, { path: "/v1/annotation-queues/queue-2/items", body: { run_ids: ["run-1"] } }]);
});

test("online evaluation rules score live runs and can be paused", async ({ page }, testInfo) => {
  let rules: Record<string, unknown>[] = [
    { id: "oe-1", agent_id: "agent-1", name: "Mentions the settings page", scorer: "contains", expected: "Settings", model: null, sample_rate: 0.5, enabled: true, created_at: "2025-01-01T09:00:00", scored: 42, average_score: 0.8571 },
  ];
  const created: Body[] = [];
  const patched: Body[] = [];
  const queries: string[] = [];
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/agents") return { data: [{ id: "agent-1", name: "Support bot" }, { id: "agent-2", name: "Researcher" }] };
    if (path === "/v1/online-evals" && method === "POST") {
      created.push(body);
      const rule = { id: "oe-2", ...body, created_at: "2025-01-02T11:00:00", scored: 0, average_score: null };
      rules = [...rules, rule];
      return new Reply(201, rule);
    }
    if (path === "/v1/online-evals") { queries.push(query.toString()); return rules.filter(rule => !query.get("agent_id") || rule.agent_id === query.get("agent_id")); }
    if (path === "/v1/online-evals/oe-1" && method === "PATCH") { patched.push(body); rules = rules.map(rule => rule.id === "oe-1" ? { ...rule, ...body } : rule); return rules[0]; }
    if (path === "/v1/online-evals/oe-2" && method === "DELETE") { rules = rules.filter(rule => rule.id !== "oe-2"); return new Reply(204); }
    if (path === "/v1/online-evals/oe-1/results") return [
      { id: "fb-9", run_id: "run-17", score: 1, comment: null, source: "online:oe-1", created_at: "2025-01-02T10:40:00" },
      { id: "fb-8", run_id: "run-16", score: 0, comment: "Output did not contain “Settings”.", source: "online:oe-1", created_at: "2025-01-02T10:31:00" },
    ];
  });
  await connect(page); await go(page, "Evals");
  const online = page.getByRole("region", { name: "Online evaluation" });
  const rows = online.getByRole("row");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(1)).toContainText(/Mentions the settings page\s*oe-1\s*Support bot\s*Contains\s*50%\s*42\s*0\.86\s*Active/);
  await online.getByRole("combobox", { name: "Agent to monitor" }).selectOption("agent-2");
  await online.getByLabel("Rule name").fill("Polite and on topic");
  await online.getByRole("combobox", { name: "Scoring method" }).selectOption("llm_judge");
  await expect(online.getByLabel(/^Grading criteria/)).not.toHaveAttribute("required", "");
  await online.getByLabel(/^Grading criteria/).fill("Answers the question politely without inventing policy.");
  await expect(online.getByRole("combobox", { name: "Judge model" })).toHaveValue("local-model");
  await online.getByLabel(/^Sample rate/).fill("0.25");
  await online.getByRole("button", { name: "Create rule" }).click();
  await expect(online.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Created rule Polite and on topic.");
  expect(created).toEqual([{ agent_id: "agent-2", name: "Polite and on topic", scorer: "llm_judge", expected: "Answers the question politely without inventing policy.", model: "local-model", sample_rate: 0.25, enabled: true }]);
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(2)).toContainText(/Polite and on topic\s*oe-2\s*Researcher\s*LLM judge\s*25%\s*0\s*—\s*Active/);

  await online.getByRole("button", { name: "Pause Mentions the settings page" }).click();
  await expect(online.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Paused Mentions the settings page.");
  await expect(rows.nth(1)).toContainText("Paused");
  expect(patched).toEqual([{ enabled: false }]);
  await online.getByRole("button", { name: "Show results for Mentions the settings page" }).click();
  const results = online.getByRole("region", { name: "Results for Mentions the settings page" });
  await expect(results.getByRole("listitem")).toHaveCount(2);
  await expect(results.getByRole("listitem").nth(1)).toContainText("0.00run-16 Output did not contain “Settings”.");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("online-evals.png"), fullPage: true });
  await fitsMobile(page);
  await page.setViewportSize({ width: 1280, height: 720 });

  await online.getByRole("combobox", { name: "Filter rules by agent" }).selectOption("agent-2");
  await expect(rows).toHaveCount(2);
  await online.getByRole("button", { name: "Delete rule Polite and on topic" }).click();
  await online.getByRole("button", { name: "Delete rule", exact: true }).click();
  await expect(online.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Deleted rule Polite and on topic.");
  await expect(online).toContainText("No online evaluation rules for this agent yet.");
  expect(queries.at(-1)).toBe("agent_id=agent-2");
  expect(queries.filter(query => query === "agent_id=agent-2")).toHaveLength(2);
});

test("evaluations can pin an older dataset version, and datasets can be restored", async ({ page }, testInfo) => {
  let dataset: Record<string, unknown> = { id: "ds-1", name: "Support answers", description: "Known good answers", item_count: 5, version: 3 };
  let versions = [
    { dataset_id: "ds-1", version: 3, item_count: 5, created_at: "2025-01-03T09:00:00" },
    { dataset_id: "ds-1", version: 2, item_count: 4, created_at: "2025-01-02T09:00:00" },
    { dataset_id: "ds-1", version: 1, item_count: 2, created_at: "2025-01-01T09:00:00" },
  ];
  const evalBodies: Body[] = [];
  const restored: string[] = [];
  await mock(page, (path, method, body) => {
    if (path === "/v1/agents") return { data: [{ id: "agent-1", name: "Support bot" }] };
    if (path === "/v1/datasets") return [dataset];
    if (path === "/v1/datasets/ds-1/versions") return versions;
    if (path.startsWith("/v1/datasets/ds-1/versions/") && path.endsWith("/restore") && method === "POST") {
      restored.push(path);
      versions = [{ dataset_id: "ds-1", version: 4, item_count: 2, created_at: "2025-01-04T09:00:00" }, ...versions];
      dataset = { ...dataset, item_count: 2, version: 4 };
      return dataset;
    }
    if (path === "/v1/evals" && method === "POST") {
      evalBodies.push(body);
      const results = [true, true, true, false].map((passed, index) => ({ index, input: `Question ${index + 1}`, expected: `Answer ${index + 1}`, output: passed ? `Answer ${index + 1}` : "I don't know.", score: passed ? 1 : 0, passed }));
      return { id: "eval-1", status: "completed", score: 0.75, results, config: { scorer: "exact_match", agent_id: "agent-1", dataset_id: "ds-1", dataset_name: "Support answers", dataset_version: 2, cases: 4 }, created_at: "2025-01-04T10:00:00" };
    }
  });
  await connect(page); await go(page, "Evals");
  await page.getByRole("combobox", { name: "Dataset source" }).selectOption("ds-1");
  await expect(page.getByText("Known good answers · 5 cases · version 3.")).toBeVisible();
  const history = page.getByRole("region", { name: "Dataset versions" });
  const picker = history.getByRole("combobox", { name: /^Dataset version/ });
  await expect(picker.locator("option")).toHaveText(["Current (v3)", /^v2 · 4 cases · /, /^v1 · 2 cases · /]);
  await picker.selectOption("2");
  await page.getByRole("button", { name: "Run evaluation" }).click();
  await expect(page.getByRole("region", { name: "Latest result" })).toContainText("Exact match · Agent Support bot · Dataset Support answers v2 · 4 cases");
  expect(evalBodies).toEqual([{ dataset_id: "ds-1", dataset_version: 2, scorer: "exact_match", threshold: 1, agent_id: "agent-1" }]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("dataset-versions.png"), fullPage: true });

  await history.getByRole("button", { name: "Restore version 1" }).click();
  await expect(page.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Restored Support answers to version 1 as a new version.");
  expect(restored).toEqual(["/v1/datasets/ds-1/versions/1/restore"]);
  await expect(picker).toHaveValue("");
  await expect(picker.locator("option")).toHaveText(["Current (v4)", /^v3 · 5 cases/, /^v2 · 4 cases/, /^v1 · 2 cases/]);
  await expect(page.getByText("Known good answers · 2 cases · version 4.")).toBeVisible();
  await page.getByRole("button", { name: "Run evaluation" }).click();
  await expect.poll(() => evalBodies.length).toBe(2);
  expect(evalBodies[1]).toEqual({ dataset_id: "ds-1", scorer: "exact_match", threshold: 1, agent_id: "agent-1" });
  await fitsMobile(page);
});

test("prompt experiments split traffic between versions and compare outcomes", async ({ page }, testInfo) => {
  let experiments: Record<string, unknown>[] = [{
    id: "exp-1", name: "Warmer greeting", prompt_name: "greeting", status: "running", created_at: "2025-01-02T09:00:00",
    variants: [{ name: "control", ref: "production", weight: 1 }, { name: "warm", ref: "2", weight: 1 }],
  }];
  const created: Body[] = [];
  const patched: Body[] = [];
  let enough = false;
  let tiny = false;
  const deleted: string[] = [];
  await mock(page, (path, method, body) => {
    if (path === "/v1/prompts") return { data: [{ id: "p1", name: "greeting", version: 1, template: "Hi {input}", labels: ["production"] }, { id: "p2", name: "greeting", version: 2, template: "Hello there, {input}! Lovely to see you.", labels: [] }] };
    if (path === "/v1/experiments" && method === "POST") {
      created.push(body);
      const item = { id: "exp-2", ...body, status: "running", created_at: "2025-01-03T09:00:00" };
      experiments = [item, ...experiments];
      return new Reply(201, item);
    }
    if (path === "/v1/experiments") return experiments;
    if (path === "/v1/experiments/exp-1" && method === "PATCH") { patched.push(body); experiments = experiments.map(item => item.id === "exp-1" ? { ...item, ...body } : item); return experiments.find(item => item.id === "exp-1"); }
    if (path === "/v1/experiments/exp-1" && method === "DELETE") { deleted.push(path); experiments = experiments.filter(item => item.id !== "exp-1"); return new Reply(204); }
    if (path === "/v1/experiments/exp-1/results") return {
      experiment: experiments.find(item => item.id === "exp-1"),
      variants: [
        { name: "control", ref: "production", weight: 1, exposures: 120, scored: 99, scored_subjects: enough ? 96 : 12, average_score: tiny ? 0.712501 : 0.7125, confidence_interval: tiny ? [0.7125006, 0.7125014] : [0.7122, 0.7128] },
        { name: "warm", ref: "2", weight: 1, exposures: 118, scored: 90, scored_subjects: enough ? 90 : 11, average_score: tiny ? 0.7125 : 0.7155, confidence_interval: tiny ? [0.7124996, 0.7125004] : [0.7152, 0.7158] },
      ],
      significance: {
        method: "Welch's t-test (two-sided) with Bonferroni correction", confidence_level: 0.95, min_samples: 30, minimum_effect: 0.05, recommended_samples: 134,
        status: enough ? "significant" : "insufficient_data", winner: enough ? (tiny ? "control" : "warm") : null,
        comparisons: [tiny
          ? { baseline: "control", variant: "warm", difference: -0.000001, confidence_interval: [-0.0000012, -0.0000008], p_value: 0.00000004, significant: true }
          : { baseline: "control", variant: "warm", difference: 0.003, confidence_interval: [0.002, 0.004], p_value: 0.00000004, significant: enough }],
        caveats: enough ? ["Decide the sample size before starting."] : ["Not enough data to name a winner: every variant needs at least 30 scored subjects (control has 12, warm has 11)."],
      },
    };
  });
  await connect(page); await go(page, "Prompts");
  const panel = page.getByRole("region", { name: "Experiments" });
  const rows = panel.getByRole("row");
  await expect(rows.nth(1)).toContainText(/Warmer greeting\s*exp-1\s*greeting\s*control → production · warm → v2\s*running/);
  await panel.getByRole("button", { name: "Show results for Warmer greeting" }).click();
  const results = panel.getByRole("region", { name: "Results for Warmer greeting" });
  await expect(results.getByRole("row")).toHaveCount(5);
  // The better average is not called a winner before there is enough data.
  await expect(results.getByRole("row").nth(1)).toContainText(/control\s*production\s*1\s*120\s*12\s*0\.7125\s*0\.7122 to 0\.7128/);
  await expect(results.getByRole("row").nth(2)).toContainText(/warm\s*v2\s*1\s*118\s*11\s*0\.7155/);
  await expect(results.getByText("Winner", { exact: true })).toHaveCount(0);
  await expect(results).toContainText("Not enough data to name a winner.");
  await expect(results).toContainText("control has 12, warm has 11");
  await results.screenshot({ path: testInfo.outputPath("experiment-insufficient-data.png") });
  enough = true;
  await panel.getByRole("button", { name: "Hide results for Warmer greeting" }).click();
  await panel.getByRole("button", { name: "Show results for Warmer greeting" }).click();
  await expect(results.getByRole("row").nth(2)).toContainText(/warm Winner\s*v2/);
  await expect(results.getByRole("row").nth(4)).toContainText(/warm vs control\s*\+0\.003\s*\+0\.002 to \+0\.004\s*< 0\.001\s*Yes/);
  await expect(results).toContainText("Welch's t-test (two-sided) with Bonferroni correction. Needs at least 30 scored subjects per variant; about 134 to detect a difference of 0.05.");
  await results.screenshot({ path: testInfo.outputPath("experiment-significance.png") });
  tiny = true;
  await panel.getByRole("button", { name: "Hide results for Warmer greeting" }).click();
  await panel.getByRole("button", { name: "Show results for Warmer greeting" }).click();
  await expect(results.getByRole("row").nth(1)).toContainText(/0\.712501\s*0\.7125006 to 0\.7125014/);
  await expect(results.getByRole("row").nth(2)).toContainText(/0\.7125\s*0\.7124996 to 0\.7125004/);
  await expect(results.getByRole("row").nth(4)).toContainText(/warm vs control\s*-0\.000001\s*-0\.0000012 to -8e-7\s*< 0\.001\s*Yes/);

  await panel.getByLabel("Experiment name").fill("Short vs long");
  await expect(panel.getByRole("combobox", { name: "Prompt to test" })).toHaveValue("greeting");
  await expect(panel).toContainText("available: v2, v1, production");
  const variant = (n: number) => panel.getByRole("group", { name: `Variant ${n}`, exact: true });
  await expect(variant(1).getByLabel("Reference")).toHaveValue("latest");
  await variant(2).getByLabel("Reference").fill("v1");
  await panel.getByRole("button", { name: "+ Add variant" }).click();
  await variant(3).getByLabel("Name").fill("candidate");
  await variant(3).getByLabel("Reference").fill("production");
  await variant(3).getByLabel("Weight").fill("2");
  await expect(panel).toContainText("Variant names must be unique.");
  await expect(panel.getByRole("button", { name: "Create experiment" })).toBeDisabled();
  await variant(3).getByLabel("Name").fill("concise");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("experiments.png"), fullPage: true });
  await panel.getByRole("button", { name: "Create experiment" }).click();
  await expect(panel.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Started experiment Short vs long.");
  expect(created).toEqual([{ name: "Short vs long", prompt_name: "greeting", variants: [{ name: "control", ref: "latest", weight: 1 }, { name: "candidate", ref: "1", weight: 1 }, { name: "concise", ref: "production", weight: 2 }] }]);
  await expect(variant(3)).toHaveCount(0);
  await expect(rows.filter({ hasText: "Short vs long" })).toContainText("control → latest · candidate → v1 · concise → production");

  await panel.getByRole("button", { name: "Stop Warmer greeting" }).click();
  await expect(panel.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Stopped Warmer greeting.");
  await expect(rows.filter({ hasText: "Warmer greeting" }).first()).toContainText("stopped");
  await panel.getByRole("button", { name: "Start Warmer greeting" }).click();
  await expect(panel.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Started Warmer greeting.");
  expect(patched).toEqual([{ status: "stopped" }, { status: "running" }]);
  await fitsMobile(page);
  await page.setViewportSize({ width: 1280, height: 720 });
  await panel.getByRole("button", { name: "Delete experiment Warmer greeting" }).click();
  await panel.getByRole("button", { name: "Delete experiment", exact: true }).click();
  await expect(panel.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Deleted experiment Warmer greeting.");
  expect(deleted).toEqual(["/v1/experiments/exp-1"]);
  await expect(rows.filter({ hasText: "Warmer greeting" })).toHaveCount(0);
});

test("admins manage signed webhooks, and anyone can manage alerts", async ({ page }, testInfo) => {
  let hooks: Record<string, unknown>[] = [{ id: "wh-1", url: "https://hooks.example.com/si", events: ["run.failed", "alert.triggered"], enabled: true, last_status: 200, last_error: null, last_delivery_at: "2025-01-02T10:00:00", created_at: "2025-01-01T09:00:00" }];
  let alerts: Record<string, unknown>[] = [{ id: "al-1", name: "Support bot failing", metric: "error_rate", agent_id: "agent-1", threshold: 0.2, window_minutes: 60, cooldown_minutes: 60, enabled: true, last_value: 0.05, last_checked_at: "2025-01-02T10:00:00", last_triggered_at: null, created_at: "2025-01-01T09:00:00" }];
  const calls: { path: string; method: string; body: Body }[] = [];
  await mock(page, (path, method, body) => {
    if (method !== "GET") calls.push({ path, method, body });
    if (path === "/v1/me") return { id: "key-admin", name: "Local admin", role: "admin", project_id: "project-1", project_name: "Default project" };
    if (path === "/v1/usage") return USAGE;
    if (path === "/v1/agents") return { data: [{ id: "agent-1", name: "Support bot" }] };
    if (path === "/v1/webhooks" && method === "POST") {
      const hook = { id: "wh-2", url: body?.url, events: body?.events, enabled: true, last_status: null, last_error: null, last_delivery_at: null, created_at: "2025-01-03T09:00:00" };
      hooks = [hook, ...hooks];
      return new Reply(201, { ...hook, secret: "whsec_example_only_shown_once" });
    }
    if (path === "/v1/webhooks") return hooks;
    if (path === "/v1/webhooks/wh-2/test") {
      hooks = hooks.map(hook => hook.id === "wh-2" ? { ...hook, last_status: 500, last_error: "Internal Server Error", last_delivery_at: "2025-01-03T09:01:00" } : hook);
      return { delivered: false, status: 500, error: "Internal Server Error" };
    }
    if (path === "/v1/webhooks/wh-1/test") return { delivered: true, status: 200, error: null };
    if (path === "/v1/webhooks/wh-1" && method === "PATCH") { hooks = hooks.map(hook => hook.id === "wh-1" ? { ...hook, ...body } : hook); return hooks.find(hook => hook.id === "wh-1"); }
    if (path === "/v1/webhooks/wh-2" && method === "DELETE") { hooks = hooks.filter(hook => hook.id !== "wh-2"); return new Reply(204); }
    if (path === "/v1/alerts" && method === "POST") {
      const alert = { id: "al-2", agent_id: null, ...body, last_value: null, last_checked_at: null, last_triggered_at: null, created_at: "2025-01-03T09:00:00" };
      alerts = [...alerts, alert];
      return new Reply(201, alert);
    }
    if (path === "/v1/alerts") return alerts;
    if (path === "/v1/alerts/al-1/check") {
      alerts = alerts.map(alert => alert.id === "al-1" ? { ...alert, last_value: 0.35, last_checked_at: "2025-01-03T09:05:00", last_triggered_at: "2025-01-03T09:05:00" } : alert);
      return { value: 0.35, fired: true, alert: alerts[0] };
    }
    if (path === "/v1/alerts/al-1" && method === "PATCH") { alerts = alerts.map(alert => alert.id === "al-1" ? { ...alert, ...body } : alert); return alerts[0]; }
    if (path === "/v1/alerts/al-2" && method === "DELETE") { alerts = alerts.filter(alert => alert.id !== "al-2"); return new Reply(204); }
  });
  await connect(page); await go(page, "Settings");
  const webhooks = page.getByRole("region", { name: "Webhooks" });
  const hookRows = webhooks.getByRole("row");
  await expect(hookRows.nth(1)).toContainText(/https:\/\/hooks\.example\.com\/si\s*run\.failed, alert\.triggered\s*Active\s*HTTP 200/);
  await webhooks.getByLabel("Endpoint URL").fill("https://ops.example.com/si-events");
  await webhooks.getByRole("checkbox", { name: /^Run failed/ }).uncheck();
  await webhooks.getByRole("checkbox", { name: /^Evaluation completed/ }).check();
  await webhooks.getByRole("checkbox", { name: /^Alert triggered/ }).check();
  await webhooks.getByRole("button", { name: "Add webhook" }).click();
  const secret = webhooks.getByRole("region", { name: "New webhook secret" });
  await expect(secret.getByLabel("Copy this signing secret now. SI will not show it again.")).toHaveValue("whsec_example_only_shown_once");
  await expect(hookRows).toHaveCount(3);
  await expect(hookRows.nth(1)).toContainText(/ops\.example\.com\/si-events\s*eval\.completed, alert\.triggered\s*Active\s*Never/);
  await webhooks.getByRole("button", { name: "Send test to https://ops.example.com/si-events" }).click();
  await expect(webhooks.getByRole("alert")).toHaveText("Test delivery to https://ops.example.com/si-events failed with HTTP 500: Internal Server Error");
  await expect(hookRows.nth(1)).toContainText(/HTTP 500.*Internal Server Error/);
  await webhooks.getByRole("button", { name: "Send test to https://hooks.example.com/si" }).click();
  await expect(webhooks.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Test delivered to https://hooks.example.com/si (HTTP 200).");
  await webhooks.getByRole("button", { name: "Pause https://hooks.example.com/si" }).click();
  await expect(hookRows.nth(2)).toContainText("Paused");

  const alertPanel = page.getByRole("region", { name: "Alerts" });
  const alertRows = alertPanel.getByRole("row");
  await expect(alertRows.nth(1)).toContainText(/Support bot failing\s*Error rate over 20\.0% · Support bot · 60 min window\s*5\.0%\s*not fired\s*Active/);
  await alertPanel.getByRole("button", { name: "Check Support bot failing now" }).click();
  await expect(alertPanel.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Support bot failing fired: 35.0% is over 20.0%.");
  await expect(alertRows.nth(1)).toContainText(/35\.0%\s*fired/);
  await alertPanel.getByLabel("Alert name").fill("Daily model spend");
  await alertPanel.getByRole("combobox", { name: "Metric" }).selectOption("cost");
  await expect(alertPanel.getByRole("combobox", { name: "Agent" })).toBeDisabled();
  await alertPanel.getByLabel(/^Threshold/).fill("25");
  await alertPanel.getByLabel(/^Window/).fill("1440");
  await alertPanel.getByRole("button", { name: "Create alert" }).click();
  await expect(alertPanel.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Created alert Daily model spend.");
  await expect(alertRows.nth(2)).toContainText(/Daily model spend\s*Cost over \$25\.00 · whole project · 1440 min window\s*—\s*not checked/);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("webhooks-alerts.png"), fullPage: true });
  await fitsMobile(page);
  await page.setViewportSize({ width: 1280, height: 720 });

  await alertPanel.getByRole("button", { name: "Pause Support bot failing" }).click();
  await expect(alertRows.nth(1)).toContainText("Paused");
  await alertPanel.getByRole("button", { name: "Delete alert Daily model spend" }).click();
  await alertPanel.getByRole("button", { name: "Delete alert", exact: true }).click();
  await expect(alertRows).toHaveCount(2);
  await secret.getByRole("button", { name: "I’ve stored it" }).click();
  await expect(secret).toHaveCount(0);
  await webhooks.getByRole("button", { name: "Delete webhook https://ops.example.com/si-events" }).click();
  await webhooks.getByRole("button", { name: "Delete webhook", exact: true }).click();
  await expect(hookRows).toHaveCount(2);
  await expect(webhooks).not.toContainText("whsec_");
  expect(calls).toEqual([
    { path: "/v1/webhooks", method: "POST", body: { url: "https://ops.example.com/si-events", events: ["eval.completed", "alert.triggered"] } },
    { path: "/v1/webhooks/wh-2/test", method: "POST", body: null },
    { path: "/v1/webhooks/wh-1/test", method: "POST", body: null },
    { path: "/v1/webhooks/wh-1", method: "PATCH", body: { enabled: false } },
    { path: "/v1/alerts/al-1/check", method: "POST", body: null },
    { path: "/v1/alerts", method: "POST", body: { name: "Daily model spend", metric: "cost", threshold: 25, window_minutes: 1440, cooldown_minutes: 60, enabled: true } },
    { path: "/v1/alerts/al-1", method: "PATCH", body: { enabled: false } },
    { path: "/v1/alerts/al-2", method: "DELETE", body: null },
    { path: "/v1/webhooks/wh-2", method: "DELETE", body: null },
  ]);
});

test("webhook deliveries show retries and dead letters, and dead ones can be replayed", async ({ page }, testInfo) => {
  let deliveries: Record<string, unknown>[] = [
    { id: "d-3", webhook_id: "wh-1", event_id: "evt-3", event: "run.failed", run_id: "run-3", status: "pending", attempts: 2, max_attempts: 8, next_attempt_at: "2025-01-02T10:04:00", last_attempt_at: "2025-01-02T10:02:00", last_status: 503, last_error: "Receiver returned HTTP 503", created_at: "2025-01-02T10:01:00" },
    { id: "d-2", webhook_id: "wh-1", event_id: "evt-2", event: "alert.triggered", run_id: null, status: "dead", attempts: 8, max_attempts: 8, next_attempt_at: null, last_attempt_at: "2025-01-01T22:00:00", last_status: null, last_error: "Connection refused", created_at: "2025-01-01T09:00:00" },
    { id: "d-1", webhook_id: "wh-1", event_id: "evt-1", event: "run.completed", run_id: "run-1", status: "delivered", attempts: 1, max_attempts: 8, next_attempt_at: null, last_attempt_at: "2025-01-01T08:00:00", last_status: 200, last_error: null, created_at: "2025-01-01T08:00:00" },
  ];
  const replayed: string[] = [];
  await mock(page, (path, method, _body, query) => {
    if (path === "/v1/me") return { id: "key-admin", name: "Local admin", role: "admin", project_id: "project-1", project_name: "Default project" };
    if (path === "/v1/usage") return USAGE;
    if (path === "/v1/webhooks") return [{ id: "wh-1", url: "https://hooks.example.com/si", events: ["*"], enabled: true, last_status: 503, last_error: "Receiver returned HTTP 503", last_delivery_at: "2025-01-02T10:02:00", created_at: "2025-01-01T07:00:00" }];
    if (path === "/v1/webhook-deliveries") return deliveries.filter(item => !query.get("status") || item.status === query.get("status"));
    if (path === "/v1/webhook-deliveries/d-2/replay" && method === "POST") {
      replayed.push(path);
      deliveries = deliveries.map(item => item.id === "d-2" ? { ...item, status: "pending", attempts: 0, next_attempt_at: "2025-01-02T10:05:00" } : item);
      return deliveries[1];
    }
  });
  await connect(page); await go(page, "Settings");
  const panel = page.getByRole("region", { name: "Webhook deliveries" });
  const rows = panel.getByRole("row");
  await expect(rows).toHaveCount(4);
  await expect(rows.nth(1)).toContainText(/run\.failed\s*https:\/\/hooks\.example\.com\/si\s*evt-3\s*pending\s*next .*2 of 8\s*HTTP 503/);
  await expect(rows.nth(1).getByRole("button")).toHaveCount(0);
  await expect(rows.nth(3)).toContainText(/run\.completed.*delivered.*1 of 8\s*HTTP 200/);
  await panel.screenshot({ path: testInfo.outputPath("webhook-deliveries.png") });
  await panel.getByRole("combobox", { name: "Show" }).selectOption("dead");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(1)).toContainText(/alert\.triggered.*dead.*8 of 8\s*Connection refused/);
  await panel.getByRole("button", { name: "Replay alert.triggered evt-2" }).click();
  await expect(panel.getByRole("status").filter({ hasNotText: "Loading" })).toHaveText("Queued alert.triggered for another delivery.");
  expect(replayed).toEqual(["/v1/webhook-deliveries/d-2/replay"]);
  await expect(panel).toContainText("No deliveries.");
  await panel.getByRole("combobox", { name: "Show" }).selectOption("");
  await expect(rows.nth(2)).toContainText(/evt-2\s*pending/);
  await fitsMobile(page);
});

test("refreshing webhook deliveries discards an older pagination response", async ({ page }) => {
  const firstPage = Array.from({ length: 50 }, (_, index) => ({
    id: `fresh-${index}`, webhook_id: "wh-1", event_id: `evt-${index}`,
    event: "run.completed", run_id: null, status: "delivered", attempts: 1,
    max_attempts: 6, next_attempt_at: null, last_attempt_at: null,
    last_status: 200, last_error: null, created_at: "2025-01-01T08:00:00",
  }));
  let firstPageRequests = 0;
  let resolveFirstPage!: (items: Record<string, unknown>[]) => void;
  let markRefreshStarted!: () => void;
  const refreshStarted = new Promise<void>(resolve => { markRefreshStarted = resolve; });
  let resolveOlder!: (items: Record<string, unknown>[]) => void;
  let markOlderStarted!: () => void;
  const olderStarted = new Promise<void>(resolve => { markOlderStarted = resolve; });
  await mock(page, (_path, _method, _body, query) => {
    if (_path === "/v1/me") return { id: "key-admin", role: "admin", project_id: "p" };
    if (_path === "/v1/usage") return USAGE;
    if (_path === "/v1/webhooks") return [];
    if (_path === "/v1/webhook-deliveries") {
      if (query.has("before")) {
        markOlderStarted();
        return new Promise(resolve => { resolveOlder = resolve; });
      }
      firstPageRequests += 1;
      if (firstPageRequests === 1) return firstPage;
      markRefreshStarted();
      return new Promise(resolve => { resolveFirstPage = resolve; });
    }
  });
  await connect(page); await go(page, "Settings");
  const panel = page.getByRole("region", { name: "Webhook deliveries" });
  await panel.getByRole("button", { name: "Load older" }).click();
  await olderStarted;
  await panel.getByRole("button", { name: "Refresh ↻" }).click();
  await refreshStarted;
  await expect(panel.getByRole("button", { name: "Load older" })).toBeDisabled();
  resolveFirstPage([firstPage[0]]);
  await expect(panel.getByRole("row")).toHaveCount(2);
  resolveOlder([{
    ...firstPage[0], id: "stale-page", event_id: "stale-page",
  }]);
  await expect(panel.getByText("stale-page")).toHaveCount(0);
});

test("collections flag outdated embeddings and re-embed them in batches", async ({ page }, testInfo) => {
  let stale = 300;
  await mock(page, (path, method) => {
    if (path === "/v1/collections") return [{ id: "c1", name: "Handbook", chunks: 320, documents: 4, stale_chunks: stale }];
    if (path === "/v1/collections/c1/reembed" && method === "POST") { const done = Math.min(256, stale); stale -= done; return { reembedded: done, remaining: stale }; }
  });
  await connect(page); await go(page, "Knowledge");
  const notice = page.getByRole("group", { name: "Outdated embeddings" });
  await expect(notice).toContainText("300 chunks outdated");
  await page.screenshot({ path: testInfo.outputPath("knowledge-outdated-embeddings.png"), fullPage: true });
  await notice.getByRole("button", { name: "Re-embed" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Re-embedded" })).toHaveText("Re-embedded 300 chunks.");
  await expect(notice).toHaveCount(0);
});

test("single sign-on link appears only when the API enables it", async ({ page }, testInfo) => {
  await mock(page, path => {
    if (path === "/v1/auth/sso") return { enabled: true, login_url: "http://localhost:8000/v1/auth/sso/login" };
  });
  await page.goto("/");
  const link = page.getByRole("link", { name: "Sign in with SSO" });
  await expect(link).toHaveAttribute("href", "http://localhost:8000/v1/auth/sso/login");
  await page.screenshot({ path: testInfo.outputPath("sso.png"), fullPage: true });
  await fitsMobile(page);
});

test("single sign-on stays hidden when disabled or unreachable", async ({ page }) => {
  await mock(page, path => { if (path === "/v1/auth/sso") return { enabled: false, login_url: null }; });
  await page.goto("/");
  await expect(page.getByRole("button", { name: "Use local dev key" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Sign in with SSO" })).toHaveCount(0);
  await expect(page.getByRole("alert").filter({ hasText: "Single sign-on" })).toHaveCount(0);
});

test("a key returned by single sign-on is kept in memory and removed from the URL", async ({ page }) => {
  await mock(page, path => {
    if (path === "/v1/auth/sso") return { enabled: true, login_url: "http://localhost:8000/v1/auth/sso/login" };
  });
  await page.goto("/#si_key=si-local-development");
  await expect(page.getByRole("button", { name: "Disconnect" })).toBeVisible();
  await expect(page.getByLabel("API key", { exact: true })).toHaveValue("si-local-development");
  // Loading models proves the key authenticates requests; mock() rejects any other Authorization header.
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("local-model");
  expect(await page.evaluate(() => window.location.hash)).toBe("#playground");
  expect(page.url()).not.toContain("si_key");
  expect(await page.evaluate(() => ({ local: Object.keys(localStorage), session: Object.keys(sessionStorage) }))).toEqual({ local: [], session: [] });
  await go(page, "Settings");
  expect(await page.evaluate(() => window.location.hash)).toBe("#settings");
  await page.goBack();
  expect(page.url()).not.toContain("si_key");
  await expect(page.getByRole("heading", { name: "Playground", level: 1 })).toBeVisible();
});

test("a single sign-on error is shown and removed from the URL", async ({ page }) => {
  await mock(page);
  await page.goto("/#si_error=Your%20account%20is%20not%20in%20an%20allowed%20group.");
  await expect(page.getByRole("alert").filter({ hasText: "Single sign-on" })).toHaveText("Single sign-on failed: Your account is not in an allowed group.");
  expect(page.url()).not.toContain("si_error");
  await expect(page.getByRole("button", { name: "Connect", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Use local dev key" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "Single sign-on" })).toHaveCount(0);
});

test("traces export as OpenTelemetry OTLP JSON", async ({ page }, testInfo) => {
  const otlp = { resourceSpans: [{ resource: { attributes: [{ key: "service.name", value: { stringValue: "si" } }] }, scopeSpans: [{ scope: { name: "si" }, spans: [{ traceId: "5b8efff798038103d269b633813fc60c", spanId: "eee19b7ec3c1b174", name: "chat local-model", kind: 3, startTimeUnixNano: "1735812000000000000", endTimeUnixNano: "1735812000420000000", attributes: [{ key: "si.run_id", value: { stringValue: "run-1" } }] }] }] }] };
  const queries: string[] = [];
  await mock(page, (path, _method, _body, query) => {
    if (path === "/v1/otel/traces") { queries.push(query.toString()); return otlp; }
    if (path === "/v1/traces") return [{ id: "span-1", kind: "model", name: "chat local-model", run_id: "run-1", latency_ms: 420, tokens: 96, cost: 0.0004, created_at: "2025-01-02T10:00:00", inputs: {}, outputs: {} }];
  });
  await connect(page); await go(page, "Traces");
  await page.getByLabel("Run ID").fill("run-1");
  await page.getByRole("button", { name: "Apply filter" }).click();
  await page.screenshot({ path: testInfo.outputPath("otlp-export.png"), fullPage: true });
  const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: /^Export OTLP/ }).click()]);
  expect(download.suggestedFilename()).toBe("si-traces-run-1.json");
  const file = testInfo.outputPath("si-traces-run-1.json");
  await download.saveAs(file);
  const { readFile } = await import("node:fs/promises");
  expect(JSON.parse(await readFile(file, "utf8"))).toEqual(otlp);
  expect(queries).toEqual(["run_id=run-1&limit=1000"]);
});

/** A stand-in browser screenshot: a 1280x800 page with a search box and a button. */
function pageShot(heading: string, typed = "") {
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="800"><rect width="1280" height="800" fill="#f6f7f8"/><rect width="1280" height="64" fill="#1f3b57"/><text x="40" y="41" font-family="sans-serif" font-size="22" fill="#fff">Example Docs</text><text x="40" y="170" font-family="sans-serif" font-size="44" fill="#1b1f23">${heading}</text><rect x="40" y="230" width="760" height="56" rx="6" fill="#fff" stroke="#9aa4ad"/><text x="60" y="266" font-family="sans-serif" font-size="22" fill="#1b1f23">${typed}</text><rect x="820" y="230" width="160" height="56" rx="6" fill="#2f6fde"/><text x="862" y="266" font-family="sans-serif" font-size="22" fill="#fff">Search</text></svg>`;
  return `data:image/svg+xml;base64,${Buffer.from(svg).toString("base64")}`;
}

test("watch and drive a shared browser session", async ({ page }, testInfo) => {
  const actions: unknown[] = [];
  let state: Record<string, unknown> = { id: "b-docs", url: "https://docs.example.com/", title: "Example Docs", viewport: { width: 1280, height: 800 }, screenshot: pageShot("Welcome"), error: null, busy: false, created_at: 1735812000, last_used_at: 1735812060 };
  let open = true;
  await mock(page, (path, method, body, query) => {
    if (path === "/v1/browser-sessions" && method === "GET") return { data: open ? [{ ...state, screenshot: null }] : [], configured: true };
    if (path === "/v1/browser-sessions" && method === "POST") { expect(body).toEqual({ url: "https://docs.example.com/" }); open = true; return new Reply(201, state); }
    if (path === "/v1/browser-sessions/b-docs" && method === "GET") { expect(query.get("screenshot")).toBe(null); return open ? state : new Reply(404, { detail: "Browser session not found" }); }
    if (path === "/v1/browser-sessions/b-docs" && method === "DELETE") { open = false; return new Reply(204); }
    if (path === "/v1/browser-sessions/b-docs/actions") {
      const batch = (body as { actions: Record<string, unknown>[] }).actions;
      actions.push(...batch);
      const action = batch[0];
      if (action.type === "navigate" && String(action.url).startsWith("http://10.")) return { ...state, error: "Action 1 (navigate) failed: blocked by the browser network policy" };
      if (action.type === "type") state = { ...state, screenshot: pageShot("Welcome", String(action.text)) };
      if (action.type === "keypress") state = { ...state, url: "https://docs.example.com/search?q=approvals", title: "Search · Example Docs", screenshot: pageShot("Results for approvals") };
      return state;
    }
  });
  open = false;
  await connect(page); await go(page, "Browser");
  await expect(page).toHaveURL(/#browser$/);
  await expect(page.getByText("No open browsers.")).toBeVisible();
  await page.getByLabel("Start page").fill("https://docs.example.com/");
  await page.getByRole("button", { name: "Open browser" }).click();
  await expect(page.getByText("Browser session opened.")).toBeVisible();
  const view = page.getByRole("region", { name: "Browser session" });
  const screen = view.getByRole("img", { name: "Screenshot of Example Docs" });
  await expect(screen).toBeVisible();

  // Clicks on the screenshot are scaled to the browser's 1280x800 viewport.
  const box = (await screen.boundingBox())!;
  await screen.click({ position: { x: box.width * 0.3, y: box.height * 0.32 } });
  await expect.poll(() => actions.length).toBe(1);
  const click = actions[0] as { type: string; x: number; y: number };
  expect(click.type).toBe("click");
  expect(Math.abs(click.x - 384)).toBeLessThanOrEqual(2);
  expect(Math.abs(click.y - 256)).toBeLessThanOrEqual(2);
  await view.getByLabel("Text to type").fill("approvals");
  await view.getByRole("button", { name: "Type", exact: true }).click();
  await view.getByRole("button", { name: "Enter", exact: true }).click();
  await expect(view.getByRole("heading", { name: "Search · Example Docs" })).toBeVisible();
  expect(actions.slice(1)).toEqual([{ type: "type", text: "approvals" }, { type: "keypress", keys: ["Enter"] }]);
  await page.mouse.move(0, 0);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("browser-session.png"), fullPage: true });

  await view.getByLabel("Address").fill("http://10.0.0.1/admin");
  await view.getByRole("button", { name: "Go" }).click();
  await expect(view.getByRole("alert")).toContainText("blocked by the browser network policy");
  await fitsMobile(page);
  await page.setViewportSize({ width: 1280, height: 900 });

  await view.getByRole("button", { name: "Close browser" }).click();
  await view.getByRole("button", { name: "Yes, close it" }).click();
  await expect(page.getByText("No open browsers.")).toBeVisible();
});

test("the browser tab explains how to enable the browser service", async ({ page }, testInfo) => {
  await mock(page, path => path === "/v1/browser-sessions" ? { data: [], configured: false } : undefined);
  await connect(page); await go(page, "Browser");
  await expect(page.getByRole("heading", { name: "Browser not configured" })).toBeVisible();
  await expect(page.getByText("SI_BROWSER_URL")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("browser-not-configured.png"), fullPage: true });
});

test("approving a computer call shows the agent's browser and starts runs in a chosen session", async ({ page }, testInfo) => {
  const call = { id: "call-1", name: "computer", arguments: { actions: [{ type: "click", x: 900, y: 258 }] } };
  let started: Body = null;
  let textStarted: Body = null;
  await mock(page, (path, method, body) => {
    if (path === "/v1/agents") return { data: [
      { id: "agent-web", name: "Web researcher", model: "local-model", tools: ["computer"], collection_ids: [], max_steps: 8 },
      { id: "agent-text", name: "Text researcher", model: "local-model", tools: ["http_fetch"], collection_ids: [], max_steps: 8 },
    ] };
    if (path === "/v1/tools") return { data: [{ name: "computer", description: "Operate a shared web browser.", sensitive: true, available: true }] };
    if (path === "/v1/agents/agent-text/runs" && method === "POST") {
      textStarted = body;
      return new Reply(201, { id: "run-text", input: "Summarize the report", status: "completed", output: "Done", events: [] });
    }
    if (path === "/v1/agents/agent-web/runs" && method === "POST") {
      started = body;
      return new Reply(201, { id: "run-web", input: "Find the approvals guide", status: "waiting_approval", browser_session_id: "b-docs", pending_tool: { ...call, approved: null, remaining: [] }, events: [{ type: "approval_required", data: call }] });
    }
    if (path === "/v1/runs/run-web") return { id: "run-web", input: "Find the approvals guide", status: "waiting_approval", browser_session_id: "b-docs", pending_tool: { ...call, approved: null, remaining: [] }, events: [{ type: "approval_required", data: call }] };
    if (path === "/v1/browser-sessions/b-docs") return { id: "b-docs", url: "https://docs.example.com/", title: "Example Docs", viewport: { width: 1280, height: 800 }, screenshot: pageShot("Welcome", "approvals"), error: null, busy: false };
  });
  await connect(page); await go(page, "Agents");
  await page.getByRole("button", { name: /Web researcher/ }).click();
  await page.getByLabel("Task input").fill("Find the approvals guide");
  await page.getByLabel("Browser session").fill("b-docs");
  await page.getByRole("button", { name: "Start run →" }).click();
  const approval = page.locator(".approval");
  await expect(approval).toContainText("Approval required: computer");
  await expect(approval.getByRole("img", { name: "Screenshot of Example Docs" })).toBeVisible();
  await expect(approval.getByRole("button", { name: "Close browser" })).toHaveCount(0);
  await expect(approval.locator(".target")).toHaveAttribute("title", "click at 900, 258");
  expect(await approval.locator(".target").evaluate(el => [el.style.left, el.style.top])).toEqual(["70.3125%", "32.25%"]);
  expect(started).toEqual({ input: "Find the approvals guide", background: true, browser_session_id: "b-docs" });
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: testInfo.outputPath("browser-approval.png"), fullPage: true });

  await page.getByRole("button", { name: /Text researcher/ }).click();
  await expect(page.getByLabel("Browser session")).toHaveCount(0);
  await page.getByLabel("Task input").fill("Summarize the report");
  await page.getByRole("button", { name: "Start run →" }).click();
  await expect.poll(() => textStarted).toEqual({ input: "Summarize the report", background: true });
});

test("switching approval runs clears the previous browser preview", async ({ page }) => {
  let releaseSecond!: () => void;
  const secondReady = new Promise<void>(resolve => { releaseSecond = resolve; });
  let secondRequested = false;
  const runs = ["one", "two"].map((name, index) => ({
    id: `run-${name}`, input: `Task ${name}`, status: "waiting_approval",
    browser_session_id: `b-${name}`,
    pending_tool: { name: "computer", arguments: { actions: [{ type: "click", x: 100 + index * 100, y: 200 }] } },
    events: [],
  }));
  await mock(page, async path => {
    if (path === "/v1/agents") return { data: [{ id: "agent-web", name: "Web researcher", model: "local-model", tools: ["computer"], collection_ids: [], max_steps: 8 }] };
    if (path === "/v1/runs") return { data: runs };
    if (path === "/v1/runs/run-one") return runs[0];
    if (path === "/v1/runs/run-two") return runs[1];
    if (path === "/v1/browser-sessions/b-one") return { title: "First page", screenshot: pageShot("First page") };
    if (path === "/v1/browser-sessions/b-two") {
      secondRequested = true;
      await secondReady;
      return { title: "Second page", screenshot: pageShot("Second page") };
    }
  });
  await connect(page); await go(page, "Agents");
  await page.getByRole("button", { name: /Web researcher/ }).click();
  const history = page.getByRole("region", { name: "Recent runs" });
  await history.getByRole("button", { name: /Task one/ }).click();
  const preview = page.getByRole("region", { name: "Browser session" });
  await expect(preview.getByRole("img", { name: "Screenshot of First page" })).toBeVisible();
  await history.getByRole("button", { name: /Task two/ }).click();
  await expect.poll(() => secondRequested).toBe(true);
  await expect(preview.getByRole("img")).toHaveCount(0);
  await expect(preview.getByText("Loading screenshot…")).toBeVisible();
  releaseSecond();
  await expect(preview.getByRole("img", { name: "Screenshot of Second page" })).toBeVisible();
  await expect(preview.locator(".target")).toHaveAttribute("title", "click at 200, 200");
});

for (const staleStatus of [200, 404, 500]) {
  test(`browser ignores stale poll ${staleStatus} after an action and serializes polls`, async ({ page }) => {
    await page.clock.install();
    let releasePoll!: () => void;
    const pollReady = new Promise<void>(resolve => { releasePoll = resolve; });
    let polls = 0;
    const before = { id: "b-docs", title: "Before action", screenshot: pageShot("Before action") };
    const after = { id: "b-docs", title: "After action", screenshot: pageShot("After action") };
    let current = before;
    await mock(page, async (path, method) => {
      if (path === "/v1/browser-sessions") return { data: [{ id: "b-docs", title: "Docs" }], configured: true };
      if (path === "/v1/browser-sessions/b-docs" && method === "GET") {
        polls += 1;
        if (polls === 2) {
          await pollReady;
          return staleStatus === 200 ? before : new Reply(staleStatus, { detail: "Stale poll error" });
        }
        return current;
      }
      if (path === "/v1/browser-sessions/b-docs/actions") { current = after; return after; }
    });
    await connect(page); await go(page, "Browser");
    const view = page.getByRole("region", { name: "Browser session" });
    await expect(view.getByRole("img", { name: "Screenshot of Before action" })).toBeVisible();
    await page.clock.runFor(2100);
    await expect.poll(() => polls).toBe(2);
    await page.clock.runFor(6100);
    expect(polls).toBe(2);
    await view.getByRole("button", { name: "Back", exact: true }).click();
    await expect(view.getByRole("img", { name: "Screenshot of After action" })).toBeVisible();
    const staleResponse = page.waitForResponse(response => response.url().endsWith("/v1/browser-sessions/b-docs") && response.request().method() === "GET");
    releasePoll();
    await staleResponse;
    await page.waitForTimeout(100);
    await expect(view.getByRole("img", { name: "Screenshot of After action" })).toBeVisible();
    await expect(view.getByRole("alert")).toHaveCount(0);
    await page.clock.runFor(2100);
    await expect.poll(() => polls).toBe(3);
    await expect(view.getByRole("img", { name: "Screenshot of After action" })).toBeVisible();
  });
}
