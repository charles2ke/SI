# @si/workflowbuilder

SI nodes for the open-source [Workflow Builder](https://github.com/synergycodes/workflowbuilder)
(Apache 2.0): palette items for the React editor (`@workflowbuilder/sdk`) and node executors for
its Temporal execution plugin (`@workflowbuilder/temporal`). Drop them in and a workflow can chat
with a model, render a prompt or an A/B experiment, run an SI agent, search a collection, run an
eval, record feedback and queue runs for human review.

| Node type       | SI call                                                                 | Output (`{{nodes.<id>.<field>}}`)                               |
| --------------- | ----------------------------------------------------------------------- | --------------------------------------------------------------- |
| `si-chat`       | `POST /v1/chat/completions`                                             | `content`, `model`, `finishReason`, `usage`, `id`               |
| `si-prompt`     | `POST /v1/prompts/{name}/{version\|label\|latest}/render`               | `rendered`, `name`, `version`                                   |
| `si-experiment` | `POST /v1/experiments/{id}/render` `{subject, variables}`               | `rendered`, `variant`, `exposureId`, `ref`, `version`, `experimentId` |
| `si-agent`      | `POST /v1/agents/{id}/runs` (background) then polls `GET /v1/runs/{id}` | `output`, `runId`, `status`, `steps`, `sessionId`, `agentId`    |
| `si-search`     | `POST /v1/collections/{id}/search` `{query, limit}`                     | `results`, `context` (texts joined), `count`                    |
| `si-eval`       | `POST /v1/evals`                                                        | `passed`, `score`, `threshold`, `evalId`, `status`, `results`   |
| `si-feedback`   | `POST /v1/runs/{id}/feedback` `{score, comment}`                        | `feedbackId`, `runId`, `score`                                  |
| `si-annotate`   | `POST /v1/annotation-queues/{id}/items` `{run_ids}`                     | `added`, `skipped`, `queueId`, `runIds`                         |

Built against `@workflowbuilder/sdk` 4.0.0 and `@workflowbuilder/temporal` 0.4.0 (the current
npm releases, upstream `main`).

## Install

The package is private; build it and depend on it by path:

```sh
cd integrations/workflowbuilder
pnpm install && pnpm build          # emits dist/
cd /path/to/your-workflow-builder-app
pnpm add file:/path/to/SI/integrations/workflowbuilder @iconify-icons/ph
```

Entry points:

- `@si/workflowbuilder/palette`: editor side (`siPaletteGroup`, `siPaletteItems`, each item, `siIcons`).
- `@si/workflowbuilder/executors`: worker side (`createSiExecutors`, `toNodeError`).
- `@si/workflowbuilder`: dependency-free (`SiClient`, `SiApiError`, `SiNetworkError`,
  `siNodeTypes`, `isSiNodeType`, node/config types). Safe in both.

The palette and the executors are kept apart so the browser never bundles the Temporal SDK and
the worker never loads React.

## Editor: add the palette items

```tsx
import { WorkflowBuilder, defineIcons } from '@workflowbuilder/sdk';
import '@workflowbuilder/sdk/style.css';
import { siIcons, siPaletteGroup } from '@si/workflowbuilder/palette';

import { nodeTypes } from './nodes';

const icons = defineIcons({ ...myIcons, ...siIcons });

export function App() {
  return <WorkflowBuilder.Root nodeTypes={[...nodeTypes, siPaletteGroup]} icons={icons} />;
}
```

`siPaletteGroup` is a collapsible "SI" group. To place nodes individually, spread
`siPaletteItems` or pick `siChat`, `siAgent` and so on. SDK 4 shows only built-in or registered
icons, so pass `siIcons` (Phosphor glyphs from `@iconify-icons/ph`) through `icons` as above, or
call `registerIcons(siIcons)` from a plugin initializer. The package augments `PluginIconNames`,
so the names type-check once your app augments `Register`.

Every field uses the variable-aware text controls. You can type a literal or reference something
upstream: `{{trigger.question}}`, `{{nodes.<nodeId>.content}}` or `{{variables.x}}`. Numeric
fields (temperature, limit, threshold, score) are text, so they can hold references too; the
executor parses them. Each item declares an `outputSchema`, so downstream variable pickers offer
its output fields.

## Worker: merge the executors

The API key belongs to the worker only. Never pass it to the editor.

```sh
export SI_API_URL=http://localhost:8000
export SI_API_KEY=...        # an SI API key
```

```ts
// executors.ts
import type { NodeExecutorRegistry } from '@workflowbuilder/temporal';
import type { SiNode } from '@si/workflowbuilder';
import { createSiExecutors } from '@si/workflowbuilder/executors';

export const executors: NodeExecutorRegistry<SampleNode | SiNode> = {
  ...sampleExecutors,
  ...createSiExecutors({
    baseUrl: process.env.SI_API_URL ?? 'http://localhost:8000',
    apiKey: process.env.SI_API_KEY ?? '',
    // pollIntervalMs: 1000, timeoutMs: 30000 (per request), runTimeoutMs: 540000 (see below)
  }),
};
```

```ts
// nodes.ts: let the snapshot mapper accept SI node types
import { type SiNode, isSiNodeType } from '@si/workflowbuilder';

export type WorkerNode = SampleNode | SiNode;
export const isWorkerNodeType = (type: unknown) => isSampleNodeType(type) || isSiNodeType(type);
```

In the upstream sample, `to-definition.ts` already maps `data.properties` (minus `label`,
`errorPolicy` and `errors`) to `node.config`, which is the shape these executors read. Swap
`isSampleNodeType` for the combined guard there.

```ts
// worker.ts
const plugin = new WorkflowBuilderPlugin({
  executors,
  store,
  nodeActivityProfiles: {
    // Optional: let agent runs (and their human approvals) take longer than the 10-minute default.
    'si-agent': { startToCloseTimeout: '1h', retry: { maximumAttempts: 5 } },
  },
});
```

If you raise `startToCloseTimeout` for `si-agent`, pass a matching `runTimeoutMs` (a little below
it) to `createSiExecutors`.

## Behaviour

**Templates.** Every string property goes through `resolveTemplate` from
`@workflowbuilder/temporal`, so `?` and `| default:'x'` work, and an unresolved reference fails
the node permanently. For JSON `variables` fields (prompt and experiment), the JSON is parsed
first and the templates in its string values are resolved afterwards. That way a resolved value
containing quotes cannot break the JSON.

**Errors.**

| Failure                                       | Becomes                                           | Temporal effect       |
| --------------------------------------------- | ------------------------------------------------- | --------------------- |
| 408, 425, 429, 5xx                            | `TransientNodeExecutionError('si_http_<status>')` | retried               |
| Network error or request timeout              | `TransientNodeExecutionError('si_unreachable' \| 'si_timeout')` | retried |
| Other 4xx (bad id, validation, auth)          | `PermanentNodeExecutionError('si_http_<status>')` | no retry              |
| Invalid node config (missing field, bad JSON) | `PermanentNodeExecutionError('si_invalid_config')` | no retry             |
| Agent run `failed` / `cancelled` / `interrupted` | `PermanentNodeExecutionError('si_run_<status>')`, message includes SI's run error | no retry |

These are the plugin's own error classes. The permanent one still extends `Error`, and using it
stops Temporal from spending retries on requests that cannot succeed. Messages carry SI's
`detail` and never the API key. The node's "On error" policy (fail, continue, error route)
applies as for any other node.

**Agent runs and approvals (`si-agent`).** The executor starts the run with `background: true`
and polls it every `pollIntervalMs`, heartbeating `{ siRunId }`. It keeps waiting through
`queued`, `running`, `cancelling` and `waiting_approval`. `waiting_approval` means a person has to
approve or reject the tool call in SI, either in the console or with `POST /v1/runs/{id}/approve`.
If the run is still pending after `runTimeoutMs` (default 9 minutes, just under the default
10-minute `startToCloseTimeout`), the attempt throws a transient `si_run_waiting_approval` or
`si_run_pending` error. The next Temporal attempt reads the run id from the heartbeat details
and resumes waiting for the **same** run instead of starting a new one. How long an approval can
take is therefore about `maximumAttempts × runTimeoutMs`; raise both through
`nodeActivityProfiles` as shown above. If the workflow is cancelled while it waits, the executor
makes a best-effort call to `POST /v1/runs/{id}/cancel`.

**Branching on evals.** In Workflow Builder, an edge fires only for a port the node's template
exposes. Plain nodes have a single output, so `si-eval` does not route to `pass`/`fail` ports.
It returns `passed` (`score >= threshold`); connect a Decision node and branch on
`{{nodes.<evalNodeId>.passed}}`. Evals run synchronously in SI, so their request timeout is
`max(timeoutMs, runTimeoutMs)`.
For an agent eval using the LLM judge scorer, set the optional judge model; otherwise SI uses its
default model. For prompt evals, the model is used for both generating the response and judging it.

**Queuing runs for review.** Set `si-annotate`'s run ids to an earlier agent node's output, for
example `{{nodes.<agentNodeId>.runId}}`. The field accepts one id, a comma- or space-separated
list, or a JSON array.

**Retries and duplicates.** Requests that create something (chat, eval, starting a run,
feedback, an experiment exposure) can be sent twice if a response is lost and Temporal retries.
Agent runs are protected by the heartbeat resume once the first response arrives. The other
calls are not, which is the usual at-least-once activity trade-off. One SI-specific case: when
SI's worker queue (Redis) is down, `POST /v1/agents/{id}/runs` answers 503 but keeps the run
queued for recovery. The retry then starts a second run. Experiment exposures are deduplicated
per subject by SI, and re-queuing a run for annotation is reported as `skipped`.

**Rate limits.** SI limits requests per API key (`SI_RATE_LIMIT`, 120 per minute by default).
Each waiting `si-agent` node polls once per `pollIntervalMs`. A 429 while polling is tolerated,
and a 429 elsewhere is retried by Temporal. Still, many concurrent agent nodes should use a larger
interval or a key with a higher limit.

## Develop

```sh
pnpm install
pnpm typecheck   # tsc --noEmit over src and test
pnpm test        # node --experimental-strip-types --test (Node >= 22.6); fetch is mocked
pnpm build       # tsc -p tsconfig.build.json -> dist/
```

## Verified / not verified

Verified:

- The types against the real published packages: `@workflowbuilder/sdk` 4.0.0,
  `@workflowbuilder/temporal` 0.4.0 and `@temporalio/activity` 1.23.0.
  - The palette items type-check as `PaletteItem<Schema>`. `defaultPropertiesData` is
    `Required<NodeDataProperties<…>>`, and the 4.0 `outputSchema` shape is used.
  - A compile-time check keeps each palette schema in step with the executor's config type.
  - The executors type-check as `NodeExecutorRegistry<SiNode>`.
- Behaviour against the upstream sources:
  - the registry and executor result shape
  - port routing (the reason si-eval has no pass/fail ports)
  - the `to-definition.ts` properties→config mapping
  - `resolveTemplate`
  - the error classifications
  - `nodeActivityProfiles`
- The request and response shapes of the existing SI endpoints, read from `api/si/main.py` and
  `api/si/schemas.py`: chat, prompt render, agent runs and their statuses, collection search
  (which takes `limit`), evals and run feedback.
- A live smoke run against this repo's API. I ran `uvicorn si.main:app` on SQLite, with Redis and
  the `arq` worker, and called each executor directly (outside Temporal) against seeded resources:
  - chat, prompt render and experiment render (variant B, version 2)
  - an agent run, background → polled → completed, with the mock model
  - search on an empty collection and an eval with `passed: true`
  - feedback on that run, and annotate (`added: 1`, then `skipped: 1`)
  - an unknown agent → permanent `si_http_404`, and a wrong key → permanent `si_http_401`
- Unit tests with a mocked `fetch` cover:
  - chat request and output, including the auth header
  - 429 → transient, network error → transient, 422 → permanent
  - an agent polled to completion through `waiting_approval`
  - agent failure → permanent, carrying the run error
  - a transient poll error that is tolerated
  - the run timeout → transient
  - experiment render with JSON variables
  - eval `passed`, annotate run-id parsing, feedback validation

Not verified:

- That the nodes render and edit correctly in a running editor. Nothing was mounted in a
  browser, including the variable-aware controls, the `rule`-driven fields of `si-eval`, the
  icons and the output-variable pickers.
- A real Temporal worker run. Heartbeat-based resume and activity cancellation follow the
  `@temporalio/activity` API but were not exercised. Outside an activity the executors skip
  heartbeats.
- `waiting_approval` against a live server (an agent whose tool needs approval); it is covered
  only by the mocked tests.
