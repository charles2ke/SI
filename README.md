# Super Intelligence (SI)

[![Sponsor](https://img.shields.io/badge/Sponsor-charles2ke-ea4aaa?logo=githubsponsors)](https://github.com/sponsors/charles2ke)

A local-first MVP for building AI applications: a model gateway, project-scoped
knowledge bases, tool-using agents, prompt versions, evaluations, and traces.
Python 3.12+ / FastAPI / PostgreSQL 16 + pgvector / Redis 8 / Next.js 16.
Licensed under the existing **AGPL-3.0** [LICENSE](LICENSE).
See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) for
contribution checks and private vulnerability reporting.

## Quickstart — no model keys required

Requires Docker with Compose v2. Ports 8000 and 3000 must be free.

```sh
cp .env.example .env
docker compose up --build
```

Open **http://localhost:3000** for the console and
**http://localhost:8000/docs** for interactive OpenAPI documentation (served in
development; see [Production deployment](#production-deployment)).
Use the local demo API key `si-local-development` (or your `SI_BOOTSTRAP_KEY`).
The deterministic `mock` provider needs no network access or provider account.
It demonstrates tool calls and echoes/combines observations; it is **not an LLM**.

In the console:

1. In **Knowledge**, create a collection, upload `examples/knowledge.txt`, and
   search it to see scored passages. Each upload is listed as a document you can
   remove; collections can be renamed.
2. In **Agents**, create an agent using `mock`, check the `rag_search` and
   `calculator` tools, and select that collection.
3. Run `What is SI? Also calculate 2 + 3.`; follow the run timeline, then choose
   **View traces** to see that run's spans.
4. In **Evals**, run `examples/eval.json` against the agent with the `contains` scorer.
5. In **Prompts**, save a template such as `Answer this: {input}` and render it.
6. Try streaming chat in the **Playground**; **Options** sets a system prompt,
   temperature and max tokens.
7. In **Memory**, browse what agent sessions remember and forget entries. In
   **Settings**, see your key and usage against budgets; admin keys also manage
   API keys and read the audit log.

Runs that call a sensitive tool pause with **Approve** and **Reject** buttons.
With the optional browser service, agents can also [use a web browser](#computer-use).
Active runs can be cancelled; runs interrupted by a worker failure can be resumed.

Each tab has its own address, such as `http://localhost:3000/#traces`, so links and
the browser's Back button work. In the Playground, Enter sends and Shift+Enter starts
a new line. The console holds your key in memory only; **Disconnect** forgets it.
Server errors show the request ID to quote when reporting a problem.

Data survives restarts. `docker compose down -v` **deletes** the databases.
Only the API and console ports are published, bound to localhost by default.

### Python SDK and CLI

Install [uv](https://docs.astral.sh/uv/), then:

```sh
uv sync --project sdk/python
export SI_API_KEY=si-local-development
uv run --project sdk/python si chat "Hello SI" --stream
```

An end-to-end example (run from the repository root):

```python
from si_sdk import Client

with Client() as si:  # SI_API_KEY; SI_API_URL defaults to http://localhost:8000
    collection = si.create_collection("Getting started")
    si.ingest(collection["id"], "examples/knowledge.txt")
    agent = si.create_agent(
        name="Knowledge assistant", model="mock",
        system_prompt="Search the knowledge base and use calculator for arithmetic.",
        tools=["rag_search", "calculator"], collection_ids=[collection["id"]],
        max_steps=6,
    )
    run = si.run_agent(agent["id"], "What is SI? Also calculate 2 + 3.")
    print(run["output"])
    print(si.traces(run_id=run["id"]))
    print(si.evaluate(
        [{"input": "What is 2 + 3?", "expected": "5"}],
        scorer="contains", agent_id=agent["id"],
    ))
```

Run that example with `uv run --project sdk/python python your_example.py`, or:

```sh
uv run --project sdk/python si ingest examples/knowledge.txt --collection COLLECTION_ID
uv run --project sdk/python si agent run AGENT_ID "What is 6 * 7?"
uv run --project sdk/python si eval run examples/eval.json \
  --agent AGENT_ID --scorer contains --threshold 1
```

`si eval run` exits **0** at/above threshold, **1** below it, and **2** on errors.
`si agent run` and `si run approve|reject|resume` print the run and exit **2** when
it is waiting for approval or ended `failed`, `interrupted` or `cancelled`.

```sh
uv run --project sdk/python si tools                # built-in tools and MCP servers
uv run --project sdk/python si run list --status waiting_approval
uv run --project sdk/python si run approve RUN_ID   # or reject, cancel, resume, events
uv run --project sdk/python si traces --run RUN_ID --kind tool
uv run --project sdk/python si traces --limit 50 --before SPAN_ID  # 50 spans older than SPAN_ID
uv run --project sdk/python si collection ingest-url COLLECTION_ID URL  # host must be in HTTP_ALLOWED_HOSTS
uv run --project sdk/python si collection documents COLLECTION_ID      # or rename, delete-document
uv run --project sdk/python si memory sessions      # or list, add, delete, clear
uv run --project sdk/python si browser open --url https://example.com  # or list, get, act, close
uv run --project sdk/python si browser get BROWSER_ID --screenshot page.jpg
uv run --project sdk/python si browser act BROWSER_ID '[{"type": "click", "x": 640, "y": 400}]'
uv run --project sdk/python si agent run AGENT_ID "Find the pricing page" --browser BROWSER_ID
uv run --project sdk/python si whoami               # this key's name, role and project
uv run --project sdk/python si usage                # budgets and per-minute limits
uv run --project sdk/python si key create "CI" --role viewer --expires-in-days 90  # admin; printed once
uv run --project sdk/python si audit --action api_key.        # admin; newest first
uv run --project sdk/python si run feedback RUN_ID --score 1 --comment "Correct"  # 0 (bad) to 1 (good)
uv run --project sdk/python si feedback list --agent AGENT_ID  # or --run RUN_ID; delete
uv run --project sdk/python si analytics --days 7     # calls, tokens, cost, latency by model and day
uv run --project sdk/python si prompt label greeting production 3  # pin a version; or labels, unlabel
uv run --project sdk/python si prompt render greeting production --var name=Ada  # by label or latest
uv run --project sdk/python si dataset create "Regression" --file examples/eval.json  # or list, get, add, delete
uv run --project sdk/python si eval run --dataset-id DATASET_ID --prompt greeting --label production
uv run --project sdk/python si eval templates          # ready-made evaluators for `eval run --template`
uv run --project sdk/python si eval compare NEW_EVAL_ID BASELINE_EVAL_ID  # exit 1 if a case regressed
uv run --project sdk/python si agent release AGENT_ID --notes "Shorter answers"
uv run --project sdk/python si agent label AGENT_ID production 2  # an earlier version rolls back
uv run --project sdk/python si agent run AGENT_ID "Hello" --release production
uv run --project sdk/python si automation create "Failures" --trigger run_failed --queue QUEUE_ID
uv run --project sdk/python si experiment results EXPERIMENT_ID  # averages and significance
uv run --project sdk/python si webhook deliveries --status dead  # then: si webhook replay DELIVERY_ID
uv run --project sdk/python si collection reembed COLLECTION_ID  # after changing EMBEDDING_MODEL
uv run --project sdk/python si member add ada@example.com --role developer  # or list, role, remove
uv run --project sdk/python si project export bundle.json  # then, with another project's key: import
```

`si --help` and `si COMMAND --help` list every command, including `get`/`delete`
for collections and agents, `agent update` (changes only the given fields),
`agent create --file` (a JSON definition), `key list`/`revoke`, prompt
`create`/`render`, and `eval list`/`get`.

The agent run endpoint queues work in Redis; the separate worker executes it.
Run events are available as SSE at `/v1/runs/{id}/events`. Sensitive tools pause
for project-authorized approval via `/v1/runs/{id}/approve`. `GET /v1/runs` lists
runs (filter by `agent_id`, `status` or `session_id`); `POST /v1/runs/{id}/cancel`
stops a run and `POST /v1/runs/{id}/resume` requeues an interrupted one. See the
[run lifecycle](docs/architecture.md#run-lifecycle).

### TypeScript SDK

[`sdk/typescript`](sdk/typescript/README.md) is a client for Node.js and Next.js servers, typed from
the API's OpenAPI document. It isn't published to npm; build it and install it by path.

### Computer use

Agents with the `computer` tool operate a real web browser the way Meta's Muse models
do: the model looks at a screenshot, returns a short batch of mouse and keyboard
actions (`click`, `double_click`, `move`, `drag`, `scroll`, `type`, `keypress`, `wait`,
`screenshot`, `navigate`, `back`, `forward`, at most 10 per call), SI runs them in
headless Chromium, and the next screenshot goes back to the model. Coordinates are
pixels in a 1280x800 viewport.

```sh
# .env: SI_BROWSER_URL=http://browser-service:8100 and, for example, SI_BROWSER_ALLOWED_HOSTS=*.example.com
docker compose --profile browser up --build -d
```

The browser service requires a nonempty `SI_BROWSER_TOKEN` in every environment.
Compose supplies `si-local-browser-token` for local development; replace it with a
secret for deployments. In production, the token must be at least 16 characters and
must not be the Compose demo token.

Browsers live in a separate service (`si.browser.server`), so the API, the worker and
people share each session. The console's **Browser** tab shows open sessions live:
click the screenshot to click in the page, type, press keys, scroll, navigate, or
close the browser. `/v1/browser-sessions` offers the same over REST
(`GET`/`POST`, `GET`/`DELETE /{id}`, `POST /{id}/actions`), and the SDK has
`open_browser`, `get_browser`, `browser_act`, `browser_sessions` and `close_browser`.

`computer` is sensitive, so **every batch needs approval**. In the console the
approval shows the agent's current screen with its click targets numbered. Start a
run with `browser_session_id` to drive a browser you opened; otherwise the run opens
its own session, named after the run ID, at its first approved action, and closes it
when the run completes, fails or is cancelled. One batch runs at a time per browser; a
batch that would wait more than 2 seconds for another is refused with 409. Sessions are
per project, held in memory by the service (lost when it restarts), and closed after
`SI_BROWSER_IDLE_SECONDS` without use. The model must accept images: OpenAI,
Anthropic, Gemini and compatible vision models receive the screenshots; Ergo
receives text only. Each run keeps only its latest screenshot in its messages, and
traces leave screenshots out.

### Feedback, prompt labels, datasets and analytics

- **Run feedback.** `POST /v1/runs/{id}/feedback` records a 0–1 score and optional
  comment; `GET /v1/feedback?agent_id=` lists recent ratings with the run input. The
  console rates finished runs with 👍/👎 and can add a run's input and output to a
  saved dataset.
- **Prompt labels.** `POST /v1/prompts/{name}/labels` points a label such as
  `production` at a version (moving it if already set). Render with
  `POST /v1/prompts/{name}/{version|label|latest}/render`, so deploying a prompt
  version is a label move, not a code change. Labels start with a lowercase letter;
  `latest` is reserved.
- **Saved datasets.** `/v1/datasets` stores up to 1,000 `{input, expected}` cases.
  `POST /v1/evals` accepts `dataset_id` instead of an inline `dataset`, and
  `prompt_label` instead of `prompt_version`; the eval records which were used.
- **Usage analytics.** `GET /v1/analytics?days=30` (1–365) totals model calls,
  tokens, cost and latency by model and by UTC day, plus run outcomes and feedback.
  It counts `gateway` and `embedding` spans, so agent model calls (which go through
  the gateway) are counted once. Cost is SI's estimate; check it against provider billing.

### Review, online evaluation, experiments and notifications

- **Annotation queues.** `/v1/annotation-queues` collects runs for people to review.
  `POST /v1/annotation-queues/{id}/items` adds runs, `GET .../next` returns the oldest
  pending run, and `POST .../items/{item_id}` scores (0–1, with a comment) or skips it.
  Each score is also stored as run feedback with `source: "annotation"`. Any number of
  reviewers can work one queue; each item is reviewed once.
- **Online evaluation.** `/v1/online-evals` attaches a scorer (`exact_match`, `contains`,
  `regex`, `json_schema` or `llm_judge` with grading criteria) to an agent with a
  `sample_rate`. When a run completes, the worker scores a deterministic sample of runs
  and stores each score as feedback with `source: "online:<rule id>"`. LLM-judge rules
  call the gateway, so they count against project budgets. Each scoring attempt has a
  30-second timeout; failed attempts are not retried and produce no score. A follow-up
  job spends at most 180 seconds scoring before recovery resumes unfinished rules. Notifications and
  low-score automations wait for those rules and any active evaluation claims.
- **Prompt A/B experiments.** `/v1/experiments` splits traffic between prompt versions or
  labels by weight. `POST /v1/experiments/{id}/render {subject, variables}` assigns the
  subject (for example a user id) to a variant deterministically, renders that prompt and
  records an exposure; report outcomes with `POST .../exposures/{exposure_id}/outcome` and
  compare variants with `GET .../results`. The results give each average's confidence interval,
  and whether differences are statistically significant, with the method, sample sizes and
  caveats. No winner is named until every variant has at least `min_samples` scored outcomes
  (30 at the lowest). The results also suggest how many samples would detect a difference of
  `minimum_effect` (default 0.05). Decide the sample size before you start: checking repeatedly
  and stopping at the first significant result produces false winners.
- **Agent releases.** `POST /v1/agents/{id}/releases` freezes an agent's definition as a numbered
  version. Point a label such as `production` at it with `POST /v1/agents/{id}/labels`, and start
  runs with `release: "production"`. Move the label back to roll back. Runs without `release`
  use the current, editable definition. Releases keep collection references, not documents.
- **Automations.** `/v1/automations` sends runs that failed, or that scored below a threshold in
  user feedback or an online evaluation, to an annotation queue or a dataset. A rule routes each
  run once. Dataset cases get an empty `expected` for a person to fill in.
- **Evaluator templates.** `GET /v1/evaluator-templates` lists ready-made evaluators (RAG
  faithfulness and context relevance, answer relevance, correctness, toxicity, format) to use as
  `template` in an evaluation or online rule. Most need a real judge model: the mock model can't
  grade. The RAG context templates need an agent that searched a collection.
  `GET /v1/evals/{id}/compare/{baseline_id}` lists the cases that regressed, and
  `POST /v1/evals/{id}/pairwise` has a model pick the better answer per case, asking in both
  orders and calling it a tie if the answers disagree.
- **Dataset versioning.** Every change to a saved dataset's cases creates a new version.
  `GET /v1/datasets/{id}/versions` lists them, `POST .../versions/{v}/restore` makes an old
  one current again (as a new version), and `POST /v1/evals` accepts `dataset_version`
  to evaluate against a fixed snapshot.
- **Webhooks.** Admins register receivers with `/v1/webhooks` for `run.completed`,
  `run.failed`, `eval.completed`, `alert.triggered` or `*`. Deliveries come from the worker
  and are signed: `X-SI-Signature` is `sha256=` + hex HMAC-SHA256 of
  `"<X-SI-Timestamp>.<body>"` with the secret shown once at creation
  (`si_sdk.verify_webhook` checks it). Receiver hosts must be in `HTTP_ALLOWED_HOSTS`
  and resolve to public addresses. Failed deliveries are retried after about 30 seconds, 2, 8 and
  32 minutes and so on, up to 6 hours apart, until `SI_WEBHOOK_MAX_ATTEMPTS` (default 6); then
  they are dead. List them with `GET /v1/webhook-deliveries?status=dead` or in **Settings**, and
  send one again with `POST /v1/webhook-deliveries/{id}/replay`. Delivery is at least once and
  unordered: every attempt and replay carries the same `X-SI-Event-Id`, so receivers can ignore
  repeats. Disabling a webhook makes its waiting deliveries dead.
  `POST /v1/webhooks/{id}/test` sends a test event. Run payloads
  include input and output only when `SI_TRACE_CONTENT` is on.
- **Alerts.** `/v1/alerts` watches `error_rate` or `negative_feedback_rate` (score below
  0.5) for the project or one agent, or project-wide `cost` or `avg_latency_ms` of model
  calls, over a window. The worker checks rules every 5 minutes (`POST /v1/alerts/{id}/check`
  checks now) and sends `alert.triggered` webhooks, at most once per cooldown.
- **OpenTelemetry export.** `GET /v1/otel/traces?run_id=` returns spans as OTLP/HTTP JSON.
  Set `SI_OTLP_ENDPOINT` (and optionally `SI_OTLP_HEADERS`, `k=v,k2=v2`) for the worker to
  push new spans every minute to any OTLP collector (Jaeger, Tempo, Honeycomb, Datadog…).
  Export is at least once: a crash after collector acceptance can cause duplicates. The first
  push after upgrading replays retained spans. Permanently rejected batches are skipped; transient failures are retried.
  Spans of one run share a trace id; SI's own spans are flat, without parent links.
- **Tracing other frameworks.** `POST /v1/otel/traces` accepts OTLP/HTTP JSON (not protobuf), so
  LangChain, LangGraph, LlamaIndex and Vercel AI SDK applications can send their spans to
  **Traces**; see [`examples/tracing`](examples/tracing/README.md). Received spans keep their
  parent links and token counts, but have no cost and don't count against budgets.
- **Single sign-on.** Set the `SI_OIDC_*` variables to let people sign in to the console
  with any OpenID Connect provider (Okta, Entra ID, Google, Keycloak…). Sign-in uses the
  authorization code flow with PKCE and issues a short-lived API key named `SSO: <email>`
  with the configured role, recorded in the audit log. Only emails in
  `SI_OIDC_ADMIN_EMAILS` (admin) or `SI_OIDC_ALLOWED_DOMAINS` (`SI_OIDC_ROLE`) may sign in.
  The ID token comes straight from the provider's token endpoint over TLS, so SI validates
  its claims (issuer, audience, expiry, nonce) but not its signature, as OpenID Connect
  Core 1.0 §3.1.3.7 permits. SSO keys belong to `SI_OIDC_PROJECT`, or to the project in
  `/v1/auth/sso/login?project=ID` if the person is a member of it.
- **Users and memberships.** A person has one user account and a role in each project they belong
  to. Admins manage a project's people with `/v1/members`; members sign in through SSO, and admins
  can also issue keys for them (`user_id` on `POST /v1/api-keys`). Changing a role changes the
  person's keys too, and removing them revokes those keys. Service keys belong to no one.
  Member views do not expose global sign-in times.
  Create more projects on the server: `docker compose exec api python -m si.projects create NAME`.

### Workflow Builder integration

[`integrations/workflowbuilder`](integrations/workflowbuilder/README.md) adds SI nodes to the open-source [Workflow Builder](https://github.com/synergycodes/workflowbuilder): palette items for the editor and Temporal executors that call the SI API (agents, prompts, chat, search, evals and more). Build it with `pnpm install && pnpm build` in that directory. It has unit tests with a mocked API; it has not been run inside a real editor or Temporal worker.

### Compared with similar platforms

SI was compared with the feature areas that LLM-ops platforms such as Langfuse,
LangSmith, Helicone, Dify, PromptLayer and Braintrust commonly offer. This table
summarises SI's coverage. It is not a detailed per-product comparison.

| Capability | SI |
|---|---|
| Model gateway, routing, fallback, caching, budgets | Yes |
| Tracing with tokens, cost and latency | Yes |
| Usage analytics by model and day | Yes (`/v1/analytics`, Traces tab) |
| Prompt versioning | Yes |
| Prompt labels for deployment (`production`, `staging`) | Yes |
| Evaluations with deterministic and LLM-judge scorers | Yes |
| Saved evaluation datasets, built from production runs | Yes |
| User feedback on runs | Yes |
| Agents with tools, approvals, memory and RAG | Yes |
| Audit log, RBAC, expiring keys, retention | Yes |
| Annotation queues, multi-reviewer labelling | Yes (Annotations tab) |
| Online evaluation of live traffic | Yes (sampled, per agent) |
| Prompt A/B experiments and dataset versioning | Yes (with significance tests and minimum samples) |
| Webhooks and alerts | Yes (signed; retries, dead letters and replay) |
| OpenTelemetry | Yes (OTLP/HTTP JSON: pull, push and receive; no span tree view) |
| Python and TypeScript SDKs | Yes (TypeScript isn't on npm) |
| Agent releases with labels and rollback | Yes (API, SDKs) |
| Trace automation rules, evaluator templates, pairwise comparison | Yes (API, SDKs) |
| Project export and import | Yes (API, Python SDK) |
| SSO and per-user identity | OpenID Connect, with users and a role per project |
| Visual workflow builder | Through the open-source [Workflow Builder](https://github.com/synergycodes/workflowbuilder); see [integrations/workflowbuilder](integrations/workflowbuilder/README.md). SI has no built-in editor |

## Layers

| Layer | Location | MVP implementation |
|---|---|---|
| Models | `api/si/models` | Mock, OpenAI, Anthropic, Gemini, Amazon Ergo, OpenAI-compatible REST adapters; policies, retries/fallback, tool calls, schemas, usage |
| Context | `api/si/rag` | txt/md/pdf/html ingestion tracked per document, overlapping chunks, embeddings of any configured model, vector + full-text RRF, URL connector, reranker seam |
| Agents | `api/si/agents` | Persisted definitions, tool catalog, bounded tool loop, session/long-term memory, approvals, cancel/resume, MCP client, ARQ jobs |
| Developer tools | `sdk/python`, `web` | SDK/CLI, streaming playground with options, agent editor and run controls with feedback, knowledge upload/URL import/search/document management, memory browser, settings (usage, expiring keys, audit log), prompt versions and labels, usage analytics, filtered and paged traces, evals with saved datasets |
| Observability | `api/si/tracing`, `api/si/evals` | Persisted spans/results, request IDs, JSON request logs, usage analytics, run feedback, exact/contains/regex/schema/LLM-judge scorers |
| Governance | `api/si/guardrails`, auth/quotas, `api/si/retention.py` | Regex PII and secret redaction, injection/block filters, HMAC-hashed expiring project keys/RBAC, queryable audit log, retention, Redis limits/budgets/cache, usage reporting |

See [architecture](docs/architecture.md) and
[getting started](docs/getting-started.md) for interfaces, limitations, and operations.

## Configuration

Copy `.env.example`; never commit `.env`. Secrets are supplied only via environment.
To change an initialized bootstrap key, use the API key management endpoints;
changing the env value does not revoke previously issued keys.

| Variable | Purpose |
|---|---|
| `SI_ENV` | `development` (default) or `production`, which refuses to start with unsafe settings |
| `SI_BOOTSTRAP_KEY` | Initial local project's admin key; replace before deployment |
| `SI_KEY_HASH_SECRET` | HMAC secret for stored key hashes, 16+ characters; required in production, otherwise defaults to `SI_BOOTSTRAP_KEY` |
| `POSTGRES_PASSWORD`, `REDIS_PASSWORD` | Compose database and Redis passwords; the demo defaults are not production credentials. Use URL-safe characters for Redis |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` | Optional hosted adapters |
| `ANTHROPIC_BASE_URL` | Anthropic Messages API base URL, including `/v1` (default `https://api.anthropic.com/v1`); see [AWS AI Factory](#aws-ai-factory-and-on-premises-deployments) for Bedrock |
| `OPENAI_COMPATIBLE_BASE_URL`, `OPENAI_COMPATIBLE_API_KEY` | Ollama/vLLM or another compatible service |
| `ERGO_API_KEY`, `ERGO_BASE_URL`, `ERGO_MODEL`, `ERGO_REASONING_EFFORT` | Optional [Amazon Ergo](#amazon-ergo) through Bedrock or a self-hosted server |
| `EMBEDDING_MODEL` | Embedding model for semantic search, for example `openai:text-embedding-3-small`; empty uses mock vectors |
| `EMBEDDING_DIMENSIONS` | Optional shorter vectors, for models that support it; empty uses the model's own size |
| `SI_WEBHOOK_MAX_ATTEMPTS` | Attempts per webhook delivery before it is dead (default 6) |
| `SI_ALLOWED_PROVIDERS` | Comma-separated providers SI may call (`openai`, `anthropic`, `gemini`, `ergo`, `compatible`); empty allows every configured one. Unknown names stop startup |
| `SI_RATE_LIMIT` | Requests/minute per project (default 120) |
| `SI_MONTHLY_TOKENS`, `SI_MONTHLY_COST` | Monthly project budgets (default 1,000,000 tokens / 100 USD) |
| `SI_CACHE_TTL` | Deterministic chat response cache lifetime (default 300 seconds) |
| `HTTP_ALLOWED_HOSTS` | Comma-separated explicit public-host allowlist for outbound tools/connectors |
| `SI_MCP_SERVERS` | JSON map of MCP server names to public Streamable HTTP endpoint URLs |
| `SI_ENABLE_PYTHON_TOOL` | Opt in to subprocess execution; default false |
| `SI_BROWSER_URL`, `SI_BROWSER_TOKEN` | [Computer use](#computer-use) browser service and its shared secret; empty URL disables the `computer` tool |
| `SI_BROWSER_ALLOWED_HOSTS` | Browser service: public hosts pages may load (`example.com`, `*.example.com`, or `*`); empty allows none |
| `SI_BROWSER_MAX_SESSIONS`, `SI_BROWSER_IDLE_SECONDS` | Browser service: open sessions (default 4) and idle timeout (default 900 seconds) |
| `NEXT_PUBLIC_API_URL`, `CORS_ORIGINS` | Browser API URL (build-time; also the console's CSP `connect-src`), permitted console origins |
| `SI_ENABLE_DOCS` | Serve `/docs`, `/redoc` and `/openapi.json`; on in development, off in production by default |
| `SI_MAX_REQUEST_BYTES` | Request body limit (default 8 MiB; `0` disables). Document uploads allow 11 MiB |
| `SI_TRACE_CONTENT` | `false` keeps prompts, responses, tool data and search queries out of trace spans (default `true`) |
| `SI_RETENTION_DAYS`, `SI_AUDIT_RETENTION_DAYS` | Days to keep traces, finished runs and short-term memories / audit entries (default `0` keeps them) |
| `SI_DB_POOL_SIZE`, `SI_DB_MAX_OVERFLOW` | Postgres connections per API or worker process (default 5, plus 10 overflow) |
| `SI_OTLP_ENDPOINT`, `SI_OTLP_HEADERS` | OTLP/HTTP collector the worker pushes spans to (`/v1/traces` is appended), and its headers as `k=v,k2=v2` |
| `SI_OIDC_ISSUER`, `SI_OIDC_CLIENT_ID`, `SI_OIDC_CLIENT_SECRET`, `SI_OIDC_REDIRECT_URI` | Enable [single sign-on](#review-online-evaluation-experiments-and-notifications); the redirect URI is `<API URL>/v1/auth/sso/callback` |
| `SI_OIDC_ALLOWED_DOMAINS`, `SI_OIDC_ADMIN_EMAILS`, `SI_OIDC_ROLE` | Who may sign in: emails in allowed domains get `SI_OIDC_ROLE` (default `viewer`); listed emails get `admin` |
| `SI_OIDC_PROJECT`, `SI_OIDC_SESSION_HOURS`, `SI_CONSOLE_URL` | Project for SSO keys (default `default`), their lifetime (default 12 hours), and the console URL to return to |

Embeddings default to deterministic 64-dimensional mock vectors, even if chat
provider keys are configured. They support the demo, not semantic search quality.
For semantic search, set `EMBEDDING_MODEL`. See [Changing the embedding model](#changing-the-embedding-model).
The public chat API buffers a completion before sending SSE chunks so post-generation
guardrails and accounting finish before emission; the gateway also exposes upstream
streaming for integrations that can safely apply incremental policies.
Model policy metadata and USD list prices (as of November 2026; Ergo's from its December
2026 launch) are estimates, not billing statements.
HTTP requests and model calls each have a project-scoped minute limit; token/cost
budgets are reserved for model work, not ordinary reads. Over a limit, the API
returns 429 with a `Retry-After` header (seconds until that window or budget
resets); `GET /v1/usage` and `si usage` report current consumption.
Provider credentials stay on the backend; the console uses only the project API key.

### Amazon Ergo

[Amazon Ergo 1.0](https://github.com/aws-samples/amazon-ai-samples/tree/main/Ergo) is an
open-weight reasoning model. To use it through Amazon Bedrock, set `ERGO_API_KEY` to a
Bedrock API key that may invoke the Ergo inference profiles, restart the API and worker,
and select `ergo:global.amazon.ergo-1.0`. Requests go to Bedrock's OpenAI-compatible Chat
Completions endpoint in `us-west-2`, and the Global profile may serve them from any
commercial Region. Set `ERGO_MODEL=us.amazon.ergo-1.0` to keep inference in US Regions;
that profile costs more than SI's estimate. Set `ERGO_BASE_URL` for another Region
(`https://bedrock-runtime.REGION.amazonaws.com/openai/v1`) or a self-hosted vLLM/SGLang
server. For a self-hosted server, `ERGO_API_KEY` is optional and `ERGO_MODEL` must be its
served model name; check that it accepts the request fields below.

Bedrock's endpoint is OpenAI-compatible, but the generic `compatible` provider doesn't
suit a model that always reasons, so Ergo has its own. It:

- omits `temperature`, which Bedrock's Converse API rejects for Ergo;
- sends `reasoning_effort` from `ERGO_REASONING_EFFORT`: `low` by default, or `medium`,
  `high`, `xhigh` or `max` (reasoning can't be turned off);
- sends `max_completion_tokens`, using 8,192 when a request sets no limit, as AWS
  recommends, because reasoning counts toward it. An explicit limit is sent unchanged, and
  a small one can end the reply before any answer;
- estimates cost at the Global profile's list price ($1 input, $3 output per 1M tokens).

Ergo takes text only, provides no embeddings, and its responses aren't cached. Bedrock
returns no reasoning text, so there is none to replay between tool-call turns. Guardrail
and budget pre-checks use the effective output limit; when routing or fallback can select
Ergo, the 8,192-token default applies to all candidates. Budgets are reconciled to actual
usage afterward. The gateway abandons a call after 30 seconds without data, then retries
it, so long answers at high efforts can fail. Tests mock Bedrock; live calls aren't part
of CI.

### AWS AI Factory and on-premises deployments

[AWS AI Factories](https://aws.amazon.com/about-aws/global-infrastructure/ai-factories/)
run Amazon Bedrock and other AWS services in a customer's own data center. To keep
prompts, retrieved chunks and embeddings on models inside the factory, run SI on factory
compute and configure it as follows.

**Nothing here has been tested against an AI Factory or live Bedrock.** The Bedrock
details below come from AWS's public Bedrock documentation for AWS Regions (December
2026). AWS doesn't publicly document endpoint hostnames, API paths, authentication or
model IDs inside a factory, so all of them are configurable; get them from AWS for your
factory. SI's tests use mocked HTTP transports only.

**Claude through Bedrock.** Bedrock documents an Anthropic Messages API at
`https://bedrock-runtime.REGION.amazonaws.com/anthropic/v1/messages` that accepts a
Bedrock API key in `x-api-key` and `anthropic-version: 2023-06-01`, which is what SI's
`anthropic` provider sends. Set:

```sh
ANTHROPIC_API_KEY=<Bedrock API key>
ANTHROPIC_BASE_URL=https://bedrock-runtime.REGION.amazonaws.com/anthropic/v1  # or the factory's endpoint
ANTHROPIC_MODEL=<Bedrock model ID, e.g. us.anthropic.claude-sonnet-5 in an AWS Region>
```

SI appends `/messages`, so include `/v1` (unlike the Anthropic SDK's variable of the same
name). With the default URL nothing changes. For Bedrock model IDs, SI sends neither
`temperature` nor the built-in model's `thinking` setting; cost estimates use the built-in
Claude price. Streaming sends `"stream": true` to the same path; whether Bedrock in a
factory streams that way is unverified.

**Other models.** For OpenAI models, AWS documents a Bedrock OpenAI-compatible endpoint
(`https://bedrock-runtime.REGION.amazonaws.com/openai/v1`) that the `compatible` provider
can use through `OPENAI_COMPATIBLE_BASE_URL` and `OPENAI_COMPATIBLE_API_KEY`; this hasn't
been tried. AWS doesn't list Amazon Ergo among AI Factory models ("Model availability
varies by geography"); unless that changes, self-host its open weights in the factory and
set `ERGO_BASE_URL` to that server.

**Keep requests in the factory.** Set `SI_ALLOWED_PROVIDERS` to the providers that point
inside the factory, for example `SI_ALLOWED_PROVIDERS=anthropic,compatible`. Then:

- explicit requests, `auto`/`cheapest`/`fastest`/`best` routing, `fallback_models`,
  streaming and embeddings never call another provider, even if its key is set. A
  disallowed model is skipped without a network call; if nothing allowed is left, the
  request fails;
- `/v1/models` lists only allowed providers that are configured;
- unknown names stop the API and worker at startup.

The in-process `mock` provider makes no network calls and stays available. As without
keys, automatic routing falls back to `mock` when no allowed provider is configured, so
check `/v1/models` after deploying. The allowlist checks provider names, not URLs: it
can't stop an allowed provider's base URL from pointing outside the factory. Remove unused
provider keys too, and enforce egress in the network (below).

**Embeddings.** The `anthropic` provider has no embeddings, and SI calls only an
OpenAI-compatible `/embeddings` API.
Bedrock's public documentation lists embedding models such as Titan Text Embeddings V2
(256, 512 or 1,024 dimensions) through Bedrock's own APIs, not its OpenAI-compatible
endpoint, so SI can't use them as is. Whether a factory's Bedrock offers embeddings at all
is undocumented. Instead, serve an embedding model on factory GPUs behind an
OpenAI-compatible API (for example vLLM), then set `OPENAI_COMPATIBLE_BASE_URL` to it, `EMBEDDING_MODEL=compatible:<served model name>`
and include `compatible` in `SI_ALLOWED_PROVIDERS`. This hasn't been tested with a real
model. The `compatible` provider has a single base URL, so chat through `compatible` would
go to the same server. Leaving `EMBEDDING_MODEL` empty keeps the local mock vectors, which
leave nothing but are not semantic.

#### Changing the embedding model

Vectors of any size are stored with the model that made them, so changing `EMBEDDING_MODEL` or
`EMBEDDING_DIMENSIONS` needs no migration. After restarting, embed the stored text again:

```sh
docker compose exec worker python -m si.reembed   # every project; --project ID for one
docker compose exec worker python -m si.reembed --force  # rebuild every chunk
```

You can also use **Knowledge**, or `si collection reembed`. Calls count against project budgets.
Re-embedding is serialized per collection. File-backed SQLite keeps lock files beside the
database; its directory must be writable and support file locking. Do not remove active lock files.
PostgreSQL re-embedding uses a separate connection for its advisory lock.
Use `python -m si.reembed --force` to rebuild every chunk explicitly. This is required after
replacing a compatible endpoint under the same model name and dimensions, or after a native
dimension change: these configurations cannot always be distinguished from stored configuration.
Run a forced rebuild as maintenance: restart API and workers with the new embedding settings,
drain other re-embedding jobs, and pause ingestion, retrieval and document writes until it
finishes. Once the initial invalidation commits, rerun without `--force` to resume stale
chunks in bounded batches. If interrupted before that commit, or unsure whether it committed,
rerun with `--force`; this safely restarts the rebuild but may repeat completed work.
Until a passage is re-embedded, only keyword search finds it. If you already used an
`EMBEDDING_MODEL` before migration `0014`, migration only records that the old vectors have
64 dimensions; it cannot know which model produced them, so `embedding_model` remains
unknown. Setting `EMBEDDING_DIMENSIONS=64` alone does not prove their origin or make them
eligible for semantic search. Re-embed every legacy passage with the configured model and
`EMBEDDING_DIMENSIONS=64` (for a 64-dimensional mock or provider) or with the provider's
effective/native dimensions. This is mandatory even if the new model name happens to match
a previous model: the migrated rows have no provenance that can safely establish that match.

**Credentials.** SI reads static keys from the environment, which is fixed when a
container starts. Bedrock also issues short-term API keys (up to 12 hours, e.g. from
`aws-bedrock-token-generator`), but SI doesn't generate or refresh them: you would have to
restart the API and worker with a new key before the old one expires. IAM credentials
aren't supported.

**Deployment.**

- Run the Compose stack (or the same images) on compute inside the factory. Build the
  images where a registry and package index are reachable, or mirror them, since the
  factory network may not reach them.
- Restrict egress from the API and worker to the factory's model endpoints, with host
  firewall rules, security groups or network policy. Compose doesn't limit egress. The
  console and browser need only the API.
- If factory endpoints use a private CA, mount a PEM bundle and set `SSL_CERT_FILE` for
  the API and worker, for example in `docker-compose.override.yml`. Model and embedding
  calls then trust only that bundle, which httpx2 loads in place of the system store, so
  include any public CAs still needed. A TLS connection to a private-CA server hasn't been
  tested.

  ```yaml
  services:
    api: &private-ca
      environment:
        SSL_CERT_FILE: /etc/si/ca-bundle.pem
      volumes:
        - ./ca-bundle.pem:/etc/si/ca-bundle.pem:ro
    worker: *private-ca
  ```

- Model and embedding endpoints may use private addresses. URL ingestion, the HTTP tool
  and MCP servers still accept only public addresses, even for hosts in
  `HTTP_ALLOWED_HOSTS`, so document sources and MCP servers inside the factory network
  can't be used; upload documents instead. Allowing specific private hosts would need its
  own explicit opt-in and review, and isn't part of SI yet.

## Production deployment

Upgrades from before run leases require draining old executors before migration or
recovery; follow the [upgrade procedure](docs/getting-started.md#upgrading-from-before-run-leases).
Upgrades from before durable follow-ups must also
[drain old follow-up jobs](docs/getting-started.md#upgrading-from-before-durable-follow-ups)
before migration `0017_durable_run_followups`.

Set `SI_ENV=production`. The API and worker then refuse to start unless
`SI_BOOTSTRAP_KEY` and `SI_KEY_HASH_SECRET` are different secrets of at least 16
characters (not the demo key), `SI_ENABLE_PYTHON_TOOL` is off, and, when
`SI_BROWSER_URL` is set, `SI_BROWSER_TOKEN` is a secret of at least 16 characters (the
browser service enforces the nonempty-token requirement in every environment and the
same production strength requirement when it runs in production). Production mode also
hides the OpenAPI pages (unless `SI_ENABLE_DOCS=true`) and adds HSTS to API responses.

```sh
openssl rand -hex 32  # run once each for SI_BOOTSTRAP_KEY, SI_KEY_HASH_SECRET, POSTGRES_PASSWORD and REDIS_PASSWORD
```

Stored API keys are HMAC-SHA256 hashes keyed by `SI_KEY_HASH_SECRET`, which falls back
to `SI_BOOTSTRAP_KEY`; changing it invalidates every issued key. To upgrade an existing
deployment without reissuing keys, set `SI_KEY_HASH_SECRET` to the current
`SI_BOOTSTRAP_KEY` value and `SI_BOOTSTRAP_KEY` to a new secret. Startup then adds a
**Bootstrap** admin key for the new value; revoke the old one.

- **Network.** Terminate TLS in front of the API and console; HSTS takes effect only
  over HTTPS. Set `CORS_ORIGINS` to the console's origin and build the console with
  `NEXT_PUBLIC_API_URL` set to the public API URL, the only API origin its CSP allows.
  Compose requires a Redis password and publishes only the API and console, on 127.0.0.1.
- **Keys.** Give keys an expiry: 1–3650 days through `expires_in_days`,
  `si key create NAME --expires-in-days 90`, or **Settings**. Expired keys get 401
  `API key expired`. Key listings show when each key was created, last used (updated
  at most every 5 minutes) and expires.
- **Privacy.** `SI_TRACE_CONTENT=false` keeps prompts, responses, tool arguments and
  results, and search queries out of trace spans, which still record names, timing,
  tokens and cost. Runs, memories, documents and evaluation results still hold content.
  `SI_RETENTION_DAYS` deletes spans, finished runs (with their spans and feedback) and short-term
  memories older than that many days; `SI_AUDIT_RETENTION_DAYS` deletes audit entries.
  The worker purges hourly in batches; `docker compose exec worker python -m si.retention`
  purges now. Agents, prompts, datasets, documents, evaluations and long-term memories are kept
  until deleted.
- **Limits.** Request bodies over `SI_MAX_REQUEST_BYTES` (8 MiB) get 413; document
  uploads allow 11 MiB. `/health` is liveness; `/health/ready` checks Postgres and
  Redis within 5 seconds.
- **Request IDs.** Every response carries `X-Request-ID`, reusing a valid incoming one.
  The ID is in the JSON request log line, the request's trace span and unhandled-error
  bodies (`{"detail": "Internal server error", "request_id": "..."}`).
- **Headers.** API responses send `nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`, `Cache-Control: no-store` and a deny-all CSP (except
  the OpenAPI pages), and no `Server` header. The console sends a CSP, frame and referrer
  denial, `Permissions-Policy`, COOP/CORP, `X-Robots-Tag: noindex` and HSTS, without
  `X-Powered-By`. Its CSP allows inline scripts because Next.js streams inline bootstrap
  scripts and nonces would make every page dynamic; it still blocks third-party
  scripts and connections, plugins and framing.
- **Containers.** The API, worker and console run as non-root users on read-only root
  filesystems with all Linux capabilities dropped, `no-new-privileges`, a process limit
  and rotated logs (3 × 10 MB). Postgres and Redis get `no-new-privileges` and log rotation.
- **Scaling.** Each API container runs one Uvicorn process. Replicas take turns at startup
  through a Postgres advisory lock, so one migrates and bootstraps while the rest wait;
  run as many as you need behind a load balancer. Run as many workers as you need too, for
  example `docker compose up -d --scale worker=3`: they claim work in Postgres, so each run,
  alert check and delivery has one owner (see the
  [run lifecycle](docs/architecture.md#run-lifecycle)). Keep the hosts' clocks in sync. Each process opens up to
  `SI_DB_POOL_SIZE` + `SI_DB_MAX_OVERFLOW` Postgres connections (15 by default), so size
  Postgres `max_connections` for every replica.
- **Still yours to run:** scheduling [backups](docs/backup.md), secret rotation, TLS, egress
  controls, and monitoring and alerting on the JSON logs.

## Extension points

- **Provider:** implement the gateway's `chat`, `stream`, and `embed` contract,
  register model metadata/routing, normalize tool calls and usage, and add mocked
  HTTP contract tests. Set credentials through env, not source.
- **Tool:** add a `BuiltinTool` entry to `BUILTIN_TOOLS` (which `GET /v1/tools` and
  agent validation use) and its handler in `build_tools` (`api/si/agents/tools.py`).
  Keep project scope explicit; mark side-effecting/network tools sensitive.
  Validate arguments, bound output/runtime, and test approval/resume.
- **Scorer:** register a scorer in `api/si/evals`; return a bounded score from
  input/expected/actual. Add deterministic tests before using it in CI.
- **Connector/reranker/guardrail:** use the context and guardrail interfaces rather
  than bypassing ingestion, ownership, or safety checks.

## Development and CI

Toolchain: [uv](https://docs.astral.sh/uv/), Python 3.12+ (CI tests 3.12 and 3.15;
Docker images use 3.15), Node.js 20.19+, 22.13+, or 24+ (CI and images use 26), and pnpm 12.
`web/package.json` pins pnpm through `packageManager`; recent pnpm releases switch to it.
The web project remains on TypeScript 6 because its Next.js ESLint tooling does not
yet support TypeScript 7.

```sh
cd api
uv sync --frozen
uv run ruff check si tests
uv run mypy si
uv run pytest -q
# Set SI_TEST_DATABASE_URL for real pgvector/Postgres tests (a disposable database).
# Set SI_TEST_REDIS_URL for the Redis integration test (a disposable Redis DB).

cd ../sdk/python
uv sync --frozen
uv run ruff check .
uv run mypy src
uv run pytest -q

cd ../typescript              # needs the api environment above
pnpm install --frozen-lockfile
pnpm generate                 # after changing the API; CI fails if src/openapi.ts is stale
pnpm typecheck && pnpm build && pnpm test

cd ../../web
pnpm install --frozen-lockfile
pnpm lint
pnpm typecheck
pnpm build
pnpm exec playwright install --with-deps chromium
pnpm test
```

GitHub Actions runs these checks with Postgres/Redis services, builds Docker images,
and uploads browser reports/screenshots. Health: `/health`; readiness:
`/health/ready` checks database and Redis.

The repository is an MVP, not a production-readiness certification. Before a
production rollout, operators still need to establish monitoring and alerting,
backups and recovery, secret management and rotation, an incident response process,
load testing, and a release and rollback process. CI and dependency/code scanning
results must be reviewed for each release; lockfiles do not pin container image
digests or guarantee a reproducible image. A separate staging environment must be
provisioned and configured by the operator.

## Demo site (GitHub Pages)

`.github/workflows/pages.yml` builds the console as a static export and publishes it to
https://charles2ke.github.io/SI/ on every push to `main` (pull requests only build it). Enable it
once under **Settings → Pages → Build and deployment → Source: GitHub Actions**.

Pages hosts only the console, not the API, so it needs an SI API it can reach. By default the
build targets `http://localhost:8000`. To use another API, set the `SI_PAGES_API_URL` repository
variable to that API's URL. Either way, add `https://charles2ke.github.io` to that API's
`CORS_ORIGINS`. Static hosting cannot send the console's security headers (CSP, frame
protection), so use your own deployment for production keys.

To preview the export locally, run this from `web/`:

```bash
SI_STATIC_EXPORT=true SI_BASE_PATH=/SI pnpm build
mkdir -p /tmp/site && rm -rf /tmp/site/SI && cp -r out /tmp/site/SI
python3 -m http.server 8080 -d /tmp/site   # open http://localhost:8080/SI/
```

## Security boundaries

Projects separate data by API key, but SI is **not a hostile multi-tenant security
boundary**: optional OIDC SSO issues short-lived project keys, and data at rest is
protected only as well as your Postgres and Redis. Use TLS, rotate demo keys,
protect Redis/Postgres, restrict ingress/egress, and set retention before deploying.
Traces, runs and memory can contain sensitive application data. Redaction of model responses and added
memories covers email addresses, phone numbers, payment card numbers (Luhn-checked),
US Social Security numbers and common credential formats (private keys, JWTs, AWS
access key IDs, and SI, OpenAI/Anthropic-style, GitHub, Slack and Google keys), but
regex filtering is deliberately incomplete. Injection heuristics are defense-in-depth,
not a guarantee.

Python execution uses a timed/resource-limited subprocess with a scrubbed
environment, disabled by default. **It is not production-grade isolation**:
an approved program can still access worker files and network resources.
Use a separate hardened container/VM service with explicit network/filesystem policy
for untrusted code. MCP servers and HTTP tools are also trusted integrations, require
approval, and use the public-host allowlist. Never expose this demo key publicly.

The computer-use browser loads only `SI_BROWSER_ALLOWED_HOSTS` and blocks private,
loopback and link-local addresses for every request and redirect hop, but it cannot
close every gap:
a host can change its DNS answer between SI's check and Chromium's connection, and
WebSocket traffic is not inspected. Page content can also try to instruct the
model. Keep the service on its own network, as `docker-compose.yml` does
(`browser-control` is internal; only the browser joins `browser-egress`), never sign
it into accounts you would not hand to the model, and review each batch before
approving it.
