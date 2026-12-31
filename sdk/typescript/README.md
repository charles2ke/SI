# @si/sdk

A typed SI client for TypeScript and JavaScript: chat, streaming, knowledge, agents, runs,
prompts, evaluations, experiments and traces. It has no runtime dependencies and needs Node 22.6
or another runtime with `fetch` and Web Crypto. Types are generated from the API's OpenAPI
document, and the tests run the client against the real API.

**API keys belong on a server.** Call SI from a Next.js route handler or server action, never from
browser code.

## Install

The package is not published to npm. Build it and depend on it by path:

```sh
cd sdk/typescript
pnpm install && pnpm build
cd /path/to/your-app
pnpm add file:/path/to/SI/sdk/typescript
```

## Use

`SI_API_URL` (default `http://localhost:8000`) and `SI_API_KEY` configure the client; both can also
be passed as `baseUrl` and `apiKey`.

```ts
import { SiClient, SiError } from '@si/sdk';

const si = new SiClient();

const answer = await si.chat('Hello', { model: 'mock' });
console.log(answer.choices[0]?.message.content);

for await (const text of si.stream('Tell me more')) process.stdout.write(text);

const agent = await si.createAgent({ name: 'Support', system_prompt: 'Be brief.' });
const release = await si.releaseAgent(agent.id, 'First version');
await si.setAgentLabel(agent.id, 'production', release.version);

const run = await si.runAgent(agent.id, 'Where is my order?', { release: 'production' });
if (run.status === 'waiting_approval') await si.approveRun(run.id);

for await (const event of si.runEvents(run.id)) console.log(event.type);
```

`stream()` yields text only. Tool-enabled chat requests must use `chat()` and inspect the returned
`tool_calls`; the streaming helper rejects tool-enabled requests instead of silently dropping calls.

`runAgent` needs a running worker, and rejects unless the run completes or waits for approval.

Endpoints are reachable through `request`, with types generated from the OpenAPI document.
Some responses, including alerts, are not yet documented and are typed as `unknown`:

```ts
const alerts = await si.request('get', '/v1/alerts');
```

Failures reject with `SiError`, which carries the HTTP `status` and any `retryAfter` seconds. The
client does not retry by itself. Calls take `signal` and `timeoutMs` where they accept options.
Path parameters cannot be exactly `.` or `..`, because URL parsing would change the endpoint.

## Verify webhooks

```ts
import { verifyWebhook } from '@si/sdk';

export async function POST(request: Request) {
  const body = await request.text(); // The raw body, before parsing.
  const valid = await verifyWebhook(process.env.SI_WEBHOOK_SECRET!,
    request.headers.get('x-si-timestamp'), body, request.headers.get('x-si-signature'));
  if (!valid) return new Response('Bad signature', { status: 401 });
  // SI retries, so skip an X-SI-Event-Id you have already handled.
  return new Response(null, { status: 204 });
}
```

## Develop

```sh
pnpm generate    # after changing the API: rewrites src/openapi.ts (needs uv)
pnpm typecheck && pnpm build
pnpm test        # starts the API from ../../api with SQLite and the mock provider
```
