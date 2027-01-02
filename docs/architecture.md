# Architecture

```mermaid
flowchart TD
    UI[Next.js console] --> API[FastAPI / OpenAI-compatible API]
    SDK[Python and TypeScript SDKs + si CLI] --> API
    API --> AUTH[Project keys + roles + audit]
    AUTH --> REDIS[Redis: quotas / budgets / cache / ARQ]
    API --> GUARD[Pre/post guardrails]
    GUARD --> GW[Model gateway: mock / OpenAI / Anthropic / Gemini / Ergo / compatible]
    API --> PG[(Postgres + pgvector)]
    REDIS --> WORKER[Background worker]
    WORKER --> AGENT[Bounded agent loop + approvals]
    AGENT --> GW
    AGENT --> TOOLS[RAG / calculator / HTTP / Python / MCP / computer]
    TOOLS --> BROWSER[Browser service: Playwright Chromium sessions]
    API --> BROWSER
    TOOLS --> RAG[Ingestion + hybrid retrieval + memory]
    RAG --> PG
    API --> EVAL[Prompt versions + evaluation scorers]
    EVAL --> AGENT
    EVAL --> GW
    GW --> TRACE[Spans: inputs / outputs / latency / tokens / cost]
    TOOLS --> TRACE
    TRACE --> PG
```

## Contracts and persistence

The gateway normalizes messages, tool calls, JSON-schema responses and usage into
Pydantic models. Adapters use async HTTP calls. Policies choose from configured
models and retry transient errors before fallback; mock is an explicit no-key demo,
not an assertion that a hosted model succeeded. Streaming cannot safely fall back
after content has already been emitted.
The public API deliberately buffers then emits SSE to enforce whole-response
guardrails and exact usage before exposing content; it is not token-time streaming.

Reasoning models return state that later tool-call turns must carry. The gateway
keeps the Anthropic thinking blocks that open an assistant turn and the Gemini thought
signatures on function calls; agent runs store both with their messages and replay
them unchanged. Newer Claude models (including Sonnet 5.5) reject a thinking block
whose conversation prefix changed, so thinking blocks that come later in a turn are
dropped, losing their reasoning without an error. Gemini 3 rejects a step whose first
call has no signature, so calls created elsewhere get Google's
`skip_thought_signature_validator` placeholder. `/v1/chat/completions` does not carry
this state. Amazon Ergo always reasons, but Bedrock's Chat Completions API returns only
reasoning token counts, so Ergo has no state to carry. Anthropic requests use API
version 2023-06-01, which still accepts `temperature` for older Claude models; OpenAI
and Ergo requests send `max_completion_tokens`. Ergo requests also send
`reasoning_effort` and never `temperature`.

The API derives project scope from a hashed API key, not a client-supplied project ID.
Keys are stored as HMAC-SHA256 hashes keyed by `SI_KEY_HASH_SECRET`, may expire, and
record their last use at five-minute resolution so steady traffic does not turn reads
into writes.
Project ownership is checked before accessing collections, agents, runs, prompts,
memory, traces and evaluations. Admins manage keys; developers mutate application
resources; viewers are read-only. `GET /v1/me` reports the calling key's identity,
role and expiry. Mutations record audit entries, which admins read newest first through
`GET /v1/audit`.

Alembic creates the schema and pgvector extension. Startup validates configuration
(`SI_ENV=production` refuses demo or missing secrets), then migrates and bootstraps
under a Postgres advisory lock, so replicas that start together take turns. Migration
`0005` indexes runs, spans and audit entries by project and creation time for the
newest-first listings and retention. Migration `0006` adds run feedback, prompt
labels and saved evaluation datasets. Each upload or URL import is a
document that owns its chunks, so removing a document removes its passages; chunks
ingested before migration `0004` have no document and are deleted with their
collection. Chunks store vectors of any size with the model that made them, and searches only compare
vectors of the current model; Postgres combines cosine similarity
and native full-text ranking through reciprocal-rank fusion. SQLite is a fast
unit-test/local-development fallback, not the deployment retrieval engine.
Collection and memory boundaries remain explicit.

Redis holds project limits, monthly reservations/accounting, deterministic response
cache entries, and ARQ jobs. Budget reservation occurs before model work; actual
usage is reconciled afterward. The API fails closed when governance storage is
unavailable. Cached responses remain project-scoped. Exceeding a limit returns 429
with `Retry-After`, which CORS exposes to the console; `GET /v1/usage` reads the
same counters.

The worker persists run transitions and observations. Sensitive tool calls pause
until an authenticated approver resumes them. Interrupted side-effecting work must
not be blindly replayed: inspect events before recovery. SSE reads persisted run
events, so reconnecting clients can observe state. The stream polls every 250 ms
while events arrive and backs off to once a second while a step is quiet.

## Request handling

Requests pass through pure ASGI middleware, outermost first:

1. **Request context** assigns the `X-Request-ID` (reusing a valid incoming one), adds
   security headers, and after the response is sent writes one JSON log line and, for
   authenticated calls, a `request` span in its own short transaction.
2. **CORS** permits `CORS_ORIGINS` and exposes `Retry-After` and `X-Request-ID`.
3. **Error envelope** turns unhandled exceptions into a JSON 500 carrying the request
   ID, inside CORS so the console can read it, and re-raises for the server log.
4. **Body limit** answers 413 for bodies over `SI_MAX_REQUEST_BYTES`, whether declared
   or streamed; document uploads allow 11 MiB.
5. **GZip** compresses responses of 1 KiB or more, except SSE.

Pure ASGI middleware keeps streaming responses unbuffered. Key lookup, the readiness
check and SSE polling run their database work in the thread pool; other async
endpoints still query the database directly. The run queue reuses one Redis connection
pool. `SI_TRACE_CONTENT=false` replaces span content
(messages, responses, tool data, search queries) with `{"redacted": true}`.
`si.retention` deletes expired spans, finished runs (and their feedback), short-term memories and audit
entries per project in batches of 5,000, hourly from the worker when a retention
window is set.

## Run lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: POST /v1/agents/{id}/runs
    queued --> running: executor claims the run
    running --> completed
    running --> failed
    running --> waiting_approval: sensitive tool call
    waiting_approval --> queued: approve or reject
    running --> cancelling: cancel
    cancelling --> cancelled: next checkpoint
    queued --> cancelled: cancel
    waiting_approval --> cancelled: cancel
    interrupted --> cancelled: cancel
    running --> interrupted: worker timeout or restart
    interrupted --> queued: resume
```

- **Cancel** (`POST /v1/runs/{id}/cancel`) stops queued, waiting and interrupted
  runs at once. A running run becomes `cancelling`; its executor checks the status
  before each model and tool call and records `cancelled`. Calls already in flight
  finish first, and their side effects are not undone. Repeating a cancel is
  harmless; cancelling a `completed` or `failed` run returns 409.
- **Interrupted** runs are never replayed automatically, because a tool may already
  have run. A cancelled or timed-out worker job marks its run `interrupted`; a
  worker that crashes leaves a lease that expires.
- **Leases.** An executor holds a 120-second lease on its run and renews it every 20 seconds. On
  starting and once a minute, each worker looks for expired leases: it marks those `running`
  runs `interrupted`, finishes `cancelling` ones as `cancelled`, and requeues stranded `queued`
  ones. Live runs are left alone, whether another worker or the API is executing them, so any
  number of workers can run. Hosts' clocks must agree to well within the lease.
- **Ownership.** Each claim stamps the run with a new token. An executor writes the
  run only while it holds the latest token and the run is `running`, or `cancelling`
  when recording the result of a call already in flight. It checks as it commits,
  holding the row lock on PostgreSQL. An executor whose run was interrupted, resumed
  or claimed again therefore stops at its next write without changing the run. A call
  it had already started still completes and appears in traces.
- **Resume** (`POST /v1/runs/{id}/resume`) requeues only `interrupted` runs, from
  their persisted messages. A pending sensitive tool call needs fresh approval, since
  it may have executed before the interruption; a pending non-sensitive call runs again.
- **Approve or reject** (`POST /v1/runs/{id}/approve`) applies only to
  `waiting_approval` runs, once per pending call; otherwise it returns 409.
- **Deleting** an agent also deletes its runs and their trace spans, and is refused
  with 409 while it has queued, running, waiting or cancelling runs or outstanding
  terminal run follow-ups. Pending webhook deliveries remain available for delivery
  after deletion. Deleting a
  collection deletes its documents and chunks, and is refused with 409 while an
  agent uses it.

`GET /v1/runs` lists runs newest first without transcripts or events; filter by
`agent_id`, `status` or `session_id`. `GET /v1/tools` describes the built-in tools,
whether each is available on this server and why not, and the configured MCP server
prefixes. Agent definitions that name unknown tools are rejected with 422.
`GET /v1/traces` accepts `run_id` and `kind` filters (`model`, `tool`, `gateway`,
`embedding`, `retrieval`, `ingestion`, `request`, `external`) and returns spans newest first, up to
`limit` (default and maximum 500); pass the last span's id as `before` for older ones.
Every authenticated API call records a `request` span with its request ID.

Prompts are append-only versions with plain variable substitution. Labels such as
`production` point at one version each and can be moved; rendering accepts a version
number, a label or `latest`. Evals store
per-case actual output and scores, plus the configuration they ran with (target,
scorer, threshold, model, case count, and any saved dataset or prompt label) and
their creation time; saved datasets are copied into the eval when it runs, so later
dataset edits do not change past results; list them with
`GET /v1/evals`. Each case passes when its score reaches the threshold; CI gating
on the overall score lives in the CLI, which sends its `--threshold` so both agree.
LLM-judge scores are model-dependent, so deterministic scorers are preferred for
regression gates. Traces are database records; `GET /v1/otel/traces` exports them as
OTLP/HTTP JSON, and with `SI_OTLP_ENDPOINT` set one worker at a time pushes new spans to a
collector every minute, marking them exported only after the collector accepts a batch.
`POST /v1/otel/traces` stores other applications' spans as kind `external`. Their IDs derive from
the project, trace and span IDs, so an exporter's retry adds nothing, and they are never pushed on.
Saved datasets keep every version of their cases (`dataset_versions`); evals can pin one.

## Follow-up work after a run

For a completed run, the API or worker queues a `process_run` job if the project has a
matching webhook or an enabled online evaluation rule for the agent. The job scores a
deterministic sample (`sha256(rule id, run id)` against the rule's `sample_rate`), stores
each score as feedback once, applies automations and queues `run.completed` webhooks.
An automation rule alone does not queue the job. For a failed or interrupted run, failure
webhooks and `run_failed` automations are persisted directly; interruption and recovery
settle them in the same transaction as the status change. Recovery revisits unprocessed
terminal-run follow-ups, including lost jobs.
An event is stored as one `webhook_deliveries` row per receiver,
with an ID derived from the event, so repeating the job adds nothing. Workers lease due rows, send
them, and either finish them, schedule the next attempt or, after the last one, mark them `dead`.
Deliveries use the same public-host allowlist and DNS checks as HTTP tools, and every attempt is
signed afresh with a per-webhook secret.
An `alert` cron checks alert rules every 5 minutes. Prompt experiments assign subjects
to variants with `sha256(experiment id, subject)`, so assignment is stable without
storing a lookup table; exposures and outcomes are stored per subject and variant.

Annotation queue reviews and online scores are both stored as `feedback` rows, marked by
`source` (`user`, `annotation` or `online:<rule id>`), so analytics and datasets treat
them alike.

Single sign-on uses the OpenID Connect authorization code flow with PKCE. The state,
nonce and code verifier are kept in Redis for 10 minutes and used once. A successful
sign-in creates an expiring API key and returns it to the console in the URL fragment,
which browsers do not send to servers.

## Deliberate limits

- No fine-tuning or hosted GPU provisioning. SI has no built-in visual workflow editor;
  it integrates with the open-source Workflow Builder instead (`integrations/workflowbuilder`).
- Users belong to projects, and SSO issues them project-scoped API keys; there is no SCIM or SAML.
  ID-token signatures are not verified (the token comes directly from the provider over TLS).
- Webhook delivery is at least once and unordered; exhausted delivery attempts are marked
  `dead` and require replay.
- SI's own spans have no parent links, and the console lists received spans without a tree.
- Releases, automations, evaluator templates, comparisons, members and bundles have no console pages.
- The gateway handles text and images as input; there is no audio or image generation.
- Mock vectors are repeatable but not meaningful semantic embeddings.
- Prices/token estimates require operator verification against provider billing.
- No distributed workflow exactly-once guarantee; persisted observations and
  interruption states prevent blind replay, not all crash windows.
- The subprocess Python tool is opt-in and **not a secure sandbox**.
- HTTP/MCP hosts are explicitly allowlisted; local/private targets are rejected.
- Browser sessions are held in the browser service's memory and lost when it
  restarts. Its host checks cannot stop DNS rebinding between check and connection,
  and WebSocket traffic is not inspected, so it runs on its own networks.
- Regex PII and injection heuristics are incomplete. Do not ingest secrets.
- Bootstrap provisions a local project and `python -m si.projects` adds more; tenant
  provisioning is a future control-plane extension. Operators still own scheduling backups, TLS termination, secret
  rotation, monitoring and, at large volumes, table partitioning.

Provider, tool, guardrail, connector, reranker, scorer and trace modules are separate
so these limits can be addressed without replacing the API/SDK contracts.
