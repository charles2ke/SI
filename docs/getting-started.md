# Getting started

## Local deployment

1. Install Docker/Compose v2, copy `.env.example` to `.env`.
2. Run `docker compose up --build`. The API migrates Postgres and initializes the
   local project's hashed admin key before becoming ready.
3. Open `http://localhost:3000`; enter the bootstrap key.
4. Create a collection and upload `examples/knowledge.txt`.
5. Create an agent using mock + `rag_search` + `calculator`, with your collection.
6. Run a question plus arithmetic, follow its timeline, and choose **View traces**
   to see that run's spans.
7. Run an eval with `contains` and the pairs in `examples/eval.json`.
8. Open **Memory** to browse session memory, and **Settings** for usage, API keys
   and the audit log (the bootstrap key is an admin key).

`docker compose logs -f api worker` shows request logs and worker status.
If a run remains queued, check worker connectivity to Redis and readiness of the API.
If the worker stops mid-run, the run becomes `interrupted`; inspect its events, then
resume or cancel it from the console, with `si run resume RUN_ID`/`si run cancel
RUN_ID`, or through `POST /v1/runs/{id}/resume` and `/cancel`.
If the API stops while executing a run itself (`background: false` or an approval),
the run stays `running` or `cancelling` until the worker restarts and recovers it.
Use `docker compose down` to stop without deleting persisted data.

## Upgrading from before run leases

Before upgrading a deployment whose database has not applied migration `0012_run_leases`,
pause API traffic, including run submissions, approvals, resumes and evaluations. Stop old
workers from claiming queued work, and drain in-flight runs, evaluations and tool calls on
every old worker and API instance, including synchronous runs. Confirm those executors have
stopped before starting any new worker or running the migration. Queued runs can remain queued.

Start the new API to apply migrations, then start the new workers and resume traffic.
Do not run old API or worker executors alongside the new recovery workers: old executors
do not renew leases, and recovery can interrupt their runs while tools are still executing.
The migration's ten-minute grace applies only to runs already active when it runs; it
does not make a rolling upgrade safe.

## Upgrading from before durable follow-ups

Before applying migration `0017_durable_run_followups`, pause API traffic and drain
queued and in-flight run executions and evaluations on the old API and workers first,
so they cannot enqueue more follow-up work. Keep old workers
available until every queued, deferred, retrying and in-flight `process_run` job has
successfully finished its online evaluations, automation routing and webhook persistence.
Verify that none of those jobs remain before stopping the old workers and starting the
new API to migrate. Do not upgrade while a follow-up is unfinished or failing.

The migration marks existing terminal runs processed to avoid replaying historical
evaluations and notifications. It cannot determine which Redis jobs are still pending;
new workers skip jobs for those processed runs, and recovery cannot reconstruct them.
Draining run executions alone is therefore insufficient. Persisted webhook deliveries
can remain pending: the new delivery worker continues sending them after upgrade.

## REST example

```sh
export SI_API_KEY=si-local-development
curl -s http://localhost:8000/v1/chat/completions \
  -H "$(printf 'Authorization: %s %s' Bearer "$SI_API_KEY")" -H "Content-Type: application/json" \
  -d '{"model":"mock","messages":[{"role":"user","content":"Hello"}]}'
curl -N http://localhost:8000/v1/chat/completions \
  -H "$(printf 'Authorization: %s %s' Bearer "$SI_API_KEY")" -H "Content-Type: application/json" \
  -d '{"model":"mock","stream":true,"messages":[{"role":"user","content":"Hello"}]}'
```

Use the interactive `/docs` (served in development, or with `SI_ENABLE_DOCS=true`) for
collection uploads, agents, API keys, memory,
prompt versions, approvals and evaluation payloads. Models are listed at
`/v1/models`; names/policy availability depend on configured providers.

## Hosted or local models

Set a provider's key in `.env`, restart API/worker, then select its model identifier.
The built-in hosted IDs are `openai:gpt-6-luna`, `anthropic:claude-sonnet-5-5`,
`gemini:gemini-3.5-flash-lite` and `ergo:global.amazon.ergo-1.0` (Amazon Ergo on
Bedrock). Other `provider:model` IDs are passed through and
priced with that provider's built-in estimate. The gateway turns off up-front
reasoning only for the built-in OpenAI and Anthropic models. Ergo always reasons, so
it gets low effort and an 8,192-token default limit instead; see
[Amazon Ergo](../README.md#amazon-ergo). Other models keep their
provider's thinking defaults, which may spend part of `max_tokens`, and other OpenAI
reasoning models may reject `temperature`. Claude 4.7+, Gemini 3+ and Ergo models
always run at their default temperature.
Compatible endpoints use `OPENAI_COMPATIBLE_BASE_URL` (including `/v1` when required
by that server) and an optional key. For a host Ollama/vLLM service, or a self-hosted
Ergo server in `ERGO_BASE_URL`, use a container-reachable hostname instead of
`localhost`; containers' localhost refers to themselves. If Ergo requests fail, check
that the Bedrock key hasn't expired and allows `bedrock:InvokeModel` and
`bedrock:InvokeModelWithResponseStream` on the Ergo inference profiles; the gateway
doesn't relay provider error details. To keep requests on models inside your own
infrastructure, such as an AWS AI Factory, see
[AWS AI Factory](../README.md#aws-ai-factory-and-on-premises-deployments) for
`ANTHROPIC_BASE_URL` and `SI_ALLOWED_PROVIDERS`. Provider API adapters are covered by mocked
transport tests; live paid-provider behavior requires credentials and a separate
smoke test.

The default mock embedding is suitable only for this deterministic demo; set `EMBEDDING_MODEL`
for semantic search. After changing it, [re-embed](../README.md#changing-the-embedding-model) the
stored documents. Legacy vectors created before migration `0014` have an unknown model identity;
setting `EMBEDDING_DIMENSIONS=64` alone does not make them current or safe for semantic search.
You must re-embed those passages with the configured model.

## Knowledge documents

Uploading a file (`POST /v1/collections/{id}/documents`) or importing a page
(`POST /v1/collections/{id}/urls`) returns the stored `document`: its `name` (the
filename or URL), `source` (`upload` or `url`), `bytes` and `chunks`. List a
collection's documents, newest first, with `GET /v1/collections/{id}/documents`;
`DELETE /v1/collections/{id}/documents/{document_id}` removes one and its passages.
Collections report `documents` and `chunks` counts, and `PATCH /v1/collections/{id}`
with `{"name": "..."}` renames one. Search results include each passage's
`document_id` and `document_name`. Chunks ingested before migration `0004` belong to
no document: search returns them with null `document_id` and `document_name`, the
console counts them separately and labels them "Indexed before document tracking", and
they are deleted with their collection. The console's **Knowledge** tab and
`si collection documents|delete-document|rename` do the same.

## Prompt versions and evaluation

Create a prompt with `POST /v1/prompts` using `name` and `template` (for example,
`Answer this: {input}`). Creating the same name again adds a new version.
List `/v1/prompts/{name}/versions`; render via
`POST /v1/prompts/{name}/{version}/render` with `{"variables":{"input":"Hello"}}`.
The console's **Prompts** tab and `si prompt create|versions|render` do the same.

```sh
uv run --project sdk/python si eval run examples/eval.json \
  --agent AGENT_ID --scorer contains --threshold 1
```

Use `--prompt NAME --version NUMBER` instead to evaluate a specific prompt version
(omit `--version` for the latest). Prompt evaluations fill only the `{input}`
placeholder with each case's input, so a template with other placeholders fails
every case. Exact match, contains, regex, JSON-schema validation and model-judge
scorers have different expected-value formats:

| Scorer | Dataset `expected` |
|---|---|
| `exact_match` | The complete output string |
| `contains` | A substring that must occur in the output |
| `regex` | A regex pattern (bounded, isolated execution) |
| `json_schema` | A JSON-schema object; the output must parse as valid JSON |
| `llm_judge` | Desired answer/criteria, compared by a model returning score 0–1 |

Use `--model openai:gpt-6-luna` (with a configured key) for prompt evaluation or a
hosted judge. The default mock judge is deterministic but **does not measure quality**.
Schema references and regex keywords may be restricted to prevent remote fetching
or unbounded validation; use simple inline schemas.
The CLI exits nonzero below threshold or on execution errors. Each result records
its configuration and per-case `passed` flags; review past runs in the console's
**Evals** tab, with `si eval list`/`si eval get EVAL_ID`, or via `GET /v1/evals`.

## Memory

Agent runs with a `session_id` persist conversation turns. To add project-wide
long-term context, use `POST /v1/memory`:

```json
{"session_id":"preferences","content":"Prefer concise answers.","long_term":true}
```

`GET /v1/memory?session_id=SESSION` returns recent session turns plus that project's
long-term entries. Memory never crosses the authenticated project's boundary.
Writes apply guardrails and record an audit action; viewers cannot write.
Long-term memory is shared within a project, not private to an individual API key.

`GET /v1/memory/sessions` lists sessions that hold memory, most recently active
first, with their memory and long-term counts. `DELETE /v1/memory/{id}` forgets one
entry. `DELETE /v1/memory?session_id=SESSION` clears a session and returns the
number deleted; long-term entries created in that session survive unless you add
`include_long_term=true`. Deletions are audited and need a developer or admin key.
The console's **Memory** tab and `si memory sessions|list|add|delete|clear` do the
same.

## Keys, usage and audit

`GET /v1/me` (`si whoami`) shows the calling key's name, role, project and expiry.
`GET /v1/usage` (`si usage`) reports this month's tokens and cost against
`SI_MONTHLY_TOKENS` and `SI_MONTHLY_COST`, when they reset, and the per-minute
request and model-call windows (the report counts its own request). A request over
any limit gets 429 with `Retry-After` in seconds; the SDK raises `SIError` with
`status_code` and `retry_after`.

Admin keys manage keys through `/v1/api-keys` (`si key list|create|revoke`) and read
the audit log, newest first, at `GET /v1/audit` (`si audit`). Filter with `action`
(an exact action or a prefix such as `api_key.`), `key_id` or `resource_id`, and
pass the last entry's id as `before` for older entries (`limit` up to 500). Each
entry names the key that made it. The console's **Settings** tab shows all of this;
other roles see only their own identity and usage.

New keys never expire unless you set `expires_in_days` (1–3650), with
`si key create NAME --expires-in-days 90` or the **Expires** menu in **Settings**.
An expired key gets 401 `API key expired`; issue a replacement before then. Key
listings include `created_at`, `last_used_at` (updated at most every five minutes) and
`expires_at`; keys issued before migration `0005` have no creation time. The console
sorts active keys first and labels expired and revoked ones.

Migration `0016` revokes legacy SSO keys only when a matching `sso.login` audit entry
confirms their provenance. It leaves keys without that evidence unchanged, even if their
name starts with `SSO: `: service keys can use that name too. Before relying on member
removal or role changes, an operator must identify and revoke any remaining legacy SSO
keys without audit evidence using `/v1/api-keys` or `si key revoke`; those keys are not
linked to memberships and otherwise retain access until they expire. Inspect each key
before revoking it. An earlier upgrade may already have revoked keys based on their names;
replace any service key revoked in error rather than re-enabling it.

## Approvals and outbound tools

Only allow public hosts you trust with `HTTP_ALLOWED_HOSTS`. Sensitive HTTP, Python
and MCP tool calls stop in an approval state; inspect the pending tool arguments
before approving `/v1/runs/{id}/approve` (`{"approved": false}` rejects the call).
Python also needs `SI_ENABLE_PYTHON_TOOL=true`; leave it disabled for untrusted users.
`GET /v1/tools` (or `si tools`) reports which built-in tools this server can run.
The same allowlist governs importing a web page into a collection with
`POST /v1/collections/{id}/urls` and `{"url": "https://..."}`,
`si collection ingest-url`, or the console's **Import URL**.

The `computer` tool drives a shared headless browser and needs the browser service
(`docker compose --profile browser up`, then `SI_BROWSER_URL=http://browser-service:8100`).
Each batch of clicks and keystrokes stops for approval; the console shows the
agent's screen with its click targets numbered, and the **Browser** tab lets you
take over. Pages load only from `SI_BROWSER_ALLOWED_HOSTS`. See
[Computer use](../README.md#computer-use).

Do not treat approval as sandboxing. MCP tools can have external side effects.
Subprocess code shares the worker's filesystem/network boundary; use an isolated
execution service for production.

For MCP Streamable HTTP, set e.g.
`SI_MCP_SERVERS={"demo":"https://your-public-server.example/mcp"}` and allow that
hostname in `HTTP_ALLOWED_HOSTS`. Enable an advertised tool named `lookup` as
`mcp_demo_lookup` in the agent's `tools` list, through the console's
**Additional tools** field or the REST API.
The client initializes the server, lists schemas, then calls enabled tools with
approval. This MVP does not launch stdio servers or implement OAuth discovery.

## Operations

- `/health` is liveness; `/health/ready` checks Postgres and Redis.
- Use migrations (`cd api && uv run alembic upgrade head`) rather than editing
  deployment tables manually. Migration `0002` records each evaluation's
  configuration and creation time; evaluations from before it have no timestamp.
  Migration `0004` tracks documents; chunks ingested before it have no document.
  Migration `0005` adds key creation, last-use and expiry times, and indexes runs,
  spans and audit entries by project and time. API replicas that start together take
  turns migrating.
- Before exposing SI, follow [Production deployment](../README.md#production-deployment):
  `SI_ENV=production` refuses to start with demo or missing secrets.
- Quote the `X-Request-ID` response header (shown in console error messages) when
  reporting a failure; the API logs it with every request.
- Set `SI_RETENTION_DAYS` and `SI_AUDIT_RETENTION_DAYS` to purge old traces, finished
  runs, short-term memories and audit entries hourly, or run
  `docker compose exec worker python -m si.retention` to purge now.
- Project API keys are returned once; admins revoke them through the API, the
  console's **Settings** tab, or `si key revoke`.
- Redis quotas/cache/jobs and Postgres application records have separate persistent
  volumes. See [Backup and restore](backup.md).
- Changing Postgres credentials after initialization also requires rotating them
  inside Postgres. Environment changes alone do not change the existing DB user.
- CORS permits the configured console origin and exposes `Retry-After` and
  `X-Request-ID` to it; it is not an authentication boundary.
- `NEXT_PUBLIC_API_URL` is baked into the web build, including the console's CSP
  `connect-src`; rebuild when changing it.
- Configure budgets and outbound allowlists before exposing any public endpoint.
